"""Scheduled ads reach the channel with all their media (issue #35).

The ad is scheduled through the real /ad flow and then sent by the real
scheduler job check_scheduled_posts. The promise checked here is the same as
for publish now: the channel receives exactly the attachments of the preview.
"""
import asyncio
import sqlite3
import sys
import types
from datetime import datetime

# parsers/tg_parser.py imports tg_identity from /root/bots/shared, a module that
# lives on the server outside this repository. Importing scheduler.jobs pulls
# the parsers in, so a stand-in is registered before the import.
sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import scheduler.jobs as jobs  # noqa: E402
from test_ad_flow import CHAT, Admin, FakeBot, clean_state_and_db, photo  # noqa: E402,F401
from utils import ad_media  # noqa: E402


def video(token):
    return {"type": "video", "payload": {"token": token}}


def run_scheduler(monkeypatch, bot):
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    asyncio.run(jobs.check_scheduled_posts())


def schedule_in_the_past(monkeypatch, admin, attachments):
    """Schedules an ad for 01.09.2026 15:30 MSK, so it is already due now."""
    import handlers.ad as ad
    monkeypatch.setattr(ad, "now_msk", lambda: datetime(2026, 9, 1, 12, 0))
    admin.say("/ad")
    admin.say("Реклама с видео")
    admin.say(attachments=attachments)
    admin.press("ad_media_done")
    admin.press("ad_city|1")
    admin.press("ad_toggle|-501")
    admin.press("ad_channels_done")
    admin.press("ad_preview")
    admin.press("ad_schedule")
    admin.press("ad_date|2026-09-01")
    admin.press("ad_hour|15")
    admin.press("ad_min|30")
    admin.press("ad_confirm")


def test_scheduled_ad_keeps_video_and_matches_preview(monkeypatch):
    bot = FakeBot()
    admin = Admin(bot)
    schedule_in_the_past(monkeypatch, admin, [photo("tok-photo"), video("tok-video")])
    preview = [c for c in bot.sends_to(CHAT) if c[3] and c[3][0]["type"] == "image"][-1]

    run_scheduler(monkeypatch, bot)

    [sent] = bot.sends_to(-501)
    assert sent[3] == [
        {"type": "image", "payload": {"token": "tok-photo"}},
        {"type": "video", "payload": {"token": "tok-video"}},
    ]
    assert sent[3] == preview[3]            # the channel gets what the preview showed
    assert sent[2] == preview[2]


def test_scheduled_ad_is_sent_once(monkeypatch):
    bot = FakeBot()
    admin = Admin(bot)
    schedule_in_the_past(monkeypatch, admin, [video("tok-video")])
    run_scheduler(monkeypatch, bot)
    run_scheduler(monkeypatch, bot)
    assert len(bot.sends_to(-501)) == 1
    conn = sqlite3.connect(jobs.db.db_path)
    assert conn.execute("SELECT status FROM scheduled_posts").fetchall() == [("done",)]
    conn.close()


def test_load_reads_records_written_before_the_fix():
    """Rows already in scheduled_posts keep working after the deploy."""
    stored = '[{"type": "image", "file_id": "a"}, {"type": "video", "id": "b"}, {"type": "image", "url": "https://x/y.jpg"}]'
    assert ad_media.to_attachments(ad_media.load(stored)) == [
        {"type": "image", "payload": {"token": "a"}},
        {"type": "video", "payload": {"token": "b"}},
        {"type": "image", "payload": {"url": "https://x/y.jpg"}},
    ]


def test_load_survives_broken_json():
    assert ad_media.load("not json") == []
    assert ad_media.load(None) == []


def test_dump_and_load_round_trip():
    media = [{"type": "image", "token": "a"}, {"type": "video", "token": "b"}]
    assert ad_media.load(ad_media.dump(media)) == media
    assert ad_media.dump([]) is None
