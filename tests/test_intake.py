"""Which posts of a source are taken, and in what order (#88).

07.10 on production: every cycle re-read the freshest posts of every source.
A post dropped for a stop word, as a repeat or for its length was not
remembered and was checked again next hour - in Telegram after its photos were
uploaded to MAX and its videos downloaded. A post deleted by the cleanup (over
the 150 limit) came back as new and was deleted again.

Now: a post seen before (in the base, deleted within 30 days, rejected) is
skipped first; the text is checked before any media; a rejected post is
remembered; the 150 limit keeps the newest posts by publication time; the
summary line counts each post once by its outcome.

Telegram, VK and MAX are faked; parsers, jobs and the database are real.
"""
import asyncio
import logging
import sqlite3
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import POST_MEMORY_DAYS, db  # noqa: E402
from parsers.vk_parser import VKPost  # noqa: E402
from utils import vk_video  # noqa: E402
from utils.intake import Intake  # noqa: E402
from test_tg_cycle import Msg, _run_cycle, collect, identity, parser_with  # noqa: E402,F401 - identity is a fixture
from test_video_rule import VideoMsg  # noqa: E402
from test_video_rule import parser_with as video_parser  # noqa: E402

LONG_TEXT = "Новость про город и его жителей. " * 150          # > 4000 characters


def _sql(query, params=()):
    conn = sqlite3.connect(db.db_path)
    rows = conn.execute(query, params).fetchall()
    conn.commit()
    conn.close()
    return rows


def _rejected():
    return dict(_sql("SELECT source_key, reason FROM rejected_posts"))


# --- the database: memory of a post -------------------------------------------------------

def test_a_new_post_is_not_seen():
    assert db.post_seen("vk_-1_1", 1) is None


def test_stored_deleted_and_rejected_posts_are_seen():
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Новость", url="u", author="a", folder_id=1)
    db.add_post(post_id="vk_-1_2", source="vk", title="t", text="Другая", url="u", author="a", folder_id=1)
    db.delete_post(db.get_post_by_source_id("vk_-1_2")["id"], reason="replace")
    db.reject_post("vk_-1_3", 1, "stop_word:реклама")
    assert [db.post_seen(f"vk_-1_{i}", 1) for i in (1, 2, 3)] == ["stored", "deleted", "rejected"]


def test_a_failed_video_is_retried_once_a_day_later_then_never():
    db.reject_post("tg_c_1", 1, "video:timeout", final=False)
    assert db.post_seen("tg_c_1", 1) == "rejected"
    _sql("UPDATE rejected_posts SET rejected_at = datetime('now', '-25 hours')")
    assert db.post_seen("tg_c_1", 1) is None                     # the one retry
    db.reject_post("tg_c_1", 1, "video:timeout", final=False)  # failed again
    _sql("UPDATE rejected_posts SET rejected_at = datetime('now', '-25 hours')")
    assert db.post_seen("tg_c_1", 1) == "rejected"
    assert _sql("SELECT final, attempts FROM rejected_posts") == [(1, 2)]


def test_memory_lasts_30_days():
    db.reject_post("vk_-1_old", 1, "duplicate")
    db.reject_post("vk_-1_new", 1, "duplicate")
    _sql("UPDATE rejected_posts SET rejected_at = datetime('now', ?) WHERE source_key = 'vk_-1_old'",
         (f"-{POST_MEMORY_DAYS + 1} days",))
    _sql("UPDATE rejected_posts SET rejected_at = datetime('now', ?) WHERE source_key = 'vk_-1_new'",
         (f"-{POST_MEMORY_DAYS - 1} days",))
    _sql("INSERT INTO post_fingerprints (folder_id, fingerprint, posted_at) VALUES "
         "(1, 'old', datetime('now', '-31 days')), (1, 'new', datetime('now', '-29 days'))")
    db.cleanup_old_posts(days=3)
    assert list(_rejected()) == ["vk_-1_new"]
    assert _sql("SELECT fingerprint FROM post_fingerprints") == [("new",)]   # was 14 days


def test_over_the_limit_the_oldest_published_posts_go_first():
    """Before: by parsed_at, so a post parsed again after being deleted looked
    newest and pushed out a really new one; the next cycle brought the deleted
    one back - churn every hour."""
    now = datetime(2026, 10, 7, 12, 0)
    for i in range(152):
        db.add_post(post_id=f"vk_-1_{i}", source="vk", title="t", text=f"Новость {i}", url="u", author="a",
                    folder_id=1, published_at=now - timedelta(hours=i))
    _sql("UPDATE posts SET parsed_at = datetime('now', '-1 hours')")
    _sql("UPDATE posts SET parsed_at = datetime('now') WHERE post_id IN ('vk_-1_150', 'vk_-1_151')")
    db.cleanup_old_posts(days=3)
    assert db.post_seen("vk_-1_150", 1) == "deleted" and db.post_seen("vk_-1_151", 1) == "deleted"
    assert db.post_seen("vk_-1_0", 1) == "stored"


def test_rejection_is_per_folder():
    """A repeat, a video and "nothing to show" are decided in the folder; one
    channel may stand in several folders."""
    db.reject_post("tg_c_1", 1, "duplicate")
    assert db.post_seen("tg_c_1", 1) == "rejected" and db.post_seen("tg_c_1", 2) is None


def test_the_same_post_rejected_twice_at_once_does_not_fail():
    """"Спарсить сейчас" can run beside the scheduled cycle."""
    import threading
    errors = []

    def reject():
        try:
            db.reject_post("vk_-1_1", 1, "duplicate")
        except Exception as e:                  # noqa: BLE001 - the test reports any
            errors.append(e)
    threads = [threading.Thread(target=reject) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and _sql("SELECT attempts FROM rejected_posts") == [(8,)]


def test_removing_a_stop_word_forgets_the_posts_rejected_for_it():
    db.add_stop_word("казино")
    db.add_stop_word("ставки")
    db.reject_post("vk_-1_1", 1, "stop_word:казино")
    db.reject_post("vk_-1_2", 1, "stop_word:ставки")
    db.reject_post("vk_-1_3", 1, "duplicate")
    db.remove_stop_word(" Казино ")
    assert sorted(_rejected()) == ["vk_-1_2", "vk_-1_3"]


# --- the summary line ----------------------------------------------------------------------

def test_summary_line_counts_each_outcome():
    intake = Intake("VK")
    for outcome in ("added", "added", "stored", "deleted", "rejected", "duplicate", "source_errors"):
        intake.note(outcome)
    assert intake.line() == ("VK готово. добавлено=2 уже_есть=1 удалены_раньше=1 отвергнуты_раньше=1 "
                             "повторы=1 ошибки_источников=1")


def test_summary_line_of_an_empty_cycle():
    assert Intake("Telegram").line() == "Telegram готово. добавлено=0"


# --- Telegram: text before media ------------------------------------------------------------

def test_stop_word_post_costs_no_photo_upload():
    db.add_stop_word("казино")
    parser, max_bot = parser_with([Msg(1, text="Открылось новое казино в центре"), Msg(2)])
    posts = collect(parser)
    assert [p.post_id for p in posts] == ["tg_chan_2"]
    assert max_bot.uploads == 1                                 # before: 2
    assert _rejected() == {"tg_chan_1": "stop_word:казино"}


def test_repeat_and_long_posts_cost_no_photo_upload():
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Открыли новый сквер на улице Ленина в центре",
                url="u", author="a", folder_id=1)
    parser, max_bot = parser_with([Msg(1, text="Открыли новый сквер на улице Ленина в центре"),
                                   Msg(2, text=LONG_TEXT)])
    parser.intake.folder_id = 1
    assert collect(parser) == []
    assert max_bot.uploads == 0
    assert _rejected() == {"tg_chan_1": "duplicate", "tg_chan_2": f"too_long:{len(LONG_TEXT.strip())}"}


def test_album_repeat_costs_no_photo_upload():
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Открыли новый сквер на улице Ленина в центре",
                url="u", author="a", folder_id=1)
    parser, max_bot = parser_with([Msg(1, grouped_id=5, text="Открыли новый сквер на улице Ленина в центре"),
                                   Msg(2, grouped_id=5, text="")])
    parser.intake.folder_id = 1
    assert collect(parser) == [] and max_bot.uploads == 0


def test_stop_word_post_with_a_video_downloads_nothing(tmp_path):
    db.add_stop_word("казино")
    parser = video_parser([VideoMsg(1, text="Казино открылось")], tmp_path=tmp_path)
    assert collect(parser) == []
    assert parser.client.downloads == []


def test_ad_is_remembered():
    parser, max_bot = parser_with([Msg(1, text="Реклама. erid: 2VtzqwXyZ")])
    collect(parser)
    assert _rejected() == {"tg_chan_1": "ad"}
    collect(parser)
    assert parser.intake.counts["rejected"] == 1


def test_rejected_post_is_not_checked_again(monkeypatch):
    db.add_stop_word("казино")
    parser, _ = parser_with([Msg(1, text="Открылось новое казино в центре")])
    collect(parser)
    monkeypatch.setattr(db, "post_has_stop_words", lambda text: pytest.fail("checked again"))
    assert collect(parser) == [] and parser.stats.known == 1


def test_rejected_posts_never_use_up_the_limit():
    """As before #88 for the cycle that rejects them - and now also in later
    cycles, when they are remembered."""
    db.add_stop_word("казино")
    parser, _ = parser_with([Msg(1), Msg(2), Msg(3, text="Открылось новое казино")])
    assert [p.post_id for p in collect(parser, limit=2)] == ["tg_chan_2", "tg_chan_1"]
    _sql("DELETE FROM posts")                                # so the next cycle has something to take
    _sql("DELETE FROM post_deletions")
    assert [p.post_id for p in collect(parser, limit=2)] == ["tg_chan_2", "tg_chan_1"]


def test_photo_that_failed_to_upload_is_tried_next_cycle():
    """MAX down for a while must not lose a photo-only post for a month."""
    parser, max_bot = parser_with([Msg(1, text=""), Msg(2, grouped_id=5, text=""), Msg(3, grouped_id=5, text="")])

    async def max_down(path):
        return None
    max_bot.upload_image_file = max_down
    assert collect(parser) == [] and _rejected() == {}
    max_bot.upload_image_file = FakeMaxUp().upload_image_file
    assert sorted(p.post_id for p in collect(parser)) == ["tg_chan_1", "tg_chan_2"]


class FakeMaxUp:
    async def upload_image_file(self, path):
        return {"photos": {"x": {"token": "tok"}}}


def test_post_with_nothing_to_show_is_remembered(tmp_path):
    parser = video_parser([VideoMsg(1, text="")], videos_on=False, tmp_path=tmp_path)   # only a video, and videos are off
    assert collect(parser) == []
    assert _rejected() == {"tg_chan_1": "empty"}


# --- VK: the job ------------------------------------------------------------------------------

class Wall:
    """The same VK wall every cycle, as the real one."""
    items = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get_wall_posts(self, value, count=20):
        return [VKPost(post_id=pid, title="t", text=text, url="u", author="a", author_url="au",
                       published_at=None, image_url=None, media_urls=[],
                       video=vk_video.video_ref({"owner_id": -1, "id": 5, "duration": 30}) if video else None)
                for pid, text, video in self.items], None


@pytest.fixture
def vk_job(monkeypatch):
    import scheduler.jobs as jobs

    async def no_sleep(*_):
        return None

    downloads = []

    async def download(ref, post_id, dest_dir):
        downloads.append(post_id)
        return f"/m/{post_id}.mp4", "ok"

    monkeypatch.setenv("VK_TOKEN", "token")
    monkeypatch.setenv("VIDEO_FOLDERS", "*")
    monkeypatch.setattr(jobs, "VKParser", Wall)
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(jobs.cb, "is_open", lambda name: False)
    monkeypatch.setattr(vk_video, "download", download)
    _sql("INSERT INTO sources (folder_id, type, value, name) VALUES (1, 'vk', 'club1', 'club1')")

    def cycle():
        asyncio.run(jobs.parse_vk_and_save())
    return cycle, downloads


def test_vk_deleted_post_does_not_come_back(vk_job):
    cycle, _ = vk_job
    Wall.items = [("vk_-1_1", "Новость про сквер на улице Ленина", False)]
    cycle()
    db.delete_post(db.get_post_by_source_id("vk_-1_1")["id"], reason="cleanup:over_limit_vk")
    cycle()
    assert db.get_post_by_source_id("vk_-1_1") is None


def test_vk_stop_word_post_downloads_no_video_and_is_remembered(vk_job, monkeypatch):
    cycle, downloads = vk_job
    db.add_stop_word("казино")
    Wall.items = [("vk_-1_1", "Открылось новое казино", True), ("vk_-1_2", "Новость про сквер", True)]
    cycle()
    assert downloads == ["vk_-1_2"]
    monkeypatch.setattr(db, "post_has_stop_words", lambda text: pytest.fail("checked again"))
    cycle()
    assert downloads == ["vk_-1_2"]


def test_vk_summary_line(vk_job, caplog):
    cycle, _ = vk_job
    db.add_stop_word("казино")
    Wall.items = [("vk_-1_1", "Открылось новое казино", False), ("vk_-1_2", "Новость про новый сквер", False),
                  ("vk_-1_3", LONG_TEXT, False)]
    with caplog.at_level(logging.INFO):
        cycle()
        cycle()
    summaries = [r.getMessage() for r in caplog.records if r.getMessage().startswith("VK готово.")]
    assert summaries == ["VK готово. добавлено=1 стоп-слова=1 длинные=1",
                         "VK готово. добавлено=0 уже_есть=1 отвергнуты_раньше=2"]
    assert "[STOP_WORDS] VK: казино=1" in caplog.text


def test_vk_post_the_database_did_not_take_is_not_counted_nor_queued(vk_job, monkeypatch, caplog):
    import scheduler.jobs as jobs
    cycle, _ = vk_job
    queued = []
    monkeypatch.setattr(jobs.db, "add_post", lambda **kwargs: False)
    monkeypatch.setattr(jobs, "queue_urgent", lambda *args: queued.append(args))
    Wall.items = [("vk_-1_1", "Новость про сквер", False)]
    with caplog.at_level(logging.INFO):
        cycle()
    assert queued == []
    assert "VK готово. добавлено=0 не_записаны=1" in caplog.text


def test_vk_repeat_is_checked_in_the_source_folder(vk_job):
    cycle, _ = vk_job
    db.add_post(post_id="tg_c_1", source="telegram", title="t", text="Открыли новый сквер на улице Ленина в центре",
                url="u", author="a", folder_id=1)
    Wall.items = [("vk_-1_1", "Открыли новый сквер на улице Ленина в центре", False)]
    cycle()
    assert _sql("SELECT folder_id, reason FROM rejected_posts") == [(1, "duplicate")]


# --- Telegram: the job --------------------------------------------------------------------------

@pytest.mark.usefixtures("identity")
def test_tg_cycle_checks_repeats_in_the_source_folder_and_sums_up(monkeypatch, caplog):
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Открыли новый сквер на улице Ленина в центре",
                url="u", author="a", folder_id=4)
    with caplog.at_level(logging.INFO):
        _run_cycle(monkeypatch, [Msg(1, text="Открыли новый сквер на улице Ленина в центре"), Msg(2)], folder_id=4)
    assert _sql("SELECT source_key, folder_id, reason FROM rejected_posts") == [("tg_chan_1", 4, "duplicate")]
    assert db.get_post_by_source_id("tg_chan_2")["folder_id"] == 4
    assert "Telegram готово. добавлено=1 повторы=1" in caplog.text


# --- old posts (#88 follow-up) ---------------------------------------------------------------

def test_a_post_older_than_the_memory_is_too_old():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    intake = Intake("VK")
    assert intake.too_old(now - timedelta(days=POST_MEMORY_DAYS + 1))
    assert not intake.too_old(now - timedelta(days=POST_MEMORY_DAYS - 1))
    assert not intake.too_old(None)                       # no date: the other checks decide
    assert intake.counts["too_old"] == 1


def test_tg_old_post_is_not_taken_nor_counted_in_the_limit():
    """A slow channel: the newest messages are months old."""
    old = Msg(1)
    old.date = datetime.now(timezone.utc) - timedelta(days=POST_MEMORY_DAYS + 5)
    parser, max_bot = parser_with([old, Msg(2), Msg(3)])
    assert [p.post_id for p in collect(parser, limit=2)] == ["tg_chan_3", "tg_chan_2"]
    parser, max_bot = parser_with([old])
    assert collect(parser) == [] and max_bot.uploads == 0
    assert _rejected() == {} and parser.intake.counts["too_old"] == 1   # the date decides, nothing stored


def test_vk_pinned_old_post_is_not_taken(vk_job, monkeypatch, caplog):
    cycle, _ = vk_job
    Wall.items = [("vk_-1_1", "Закреплённый пост группы с правилами", False)]
    year_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=365)
    original = Wall.get_wall_posts

    async def pinned(self, value, count=20):
        posts, err = await original(self, value, count)
        posts[0].published_at = year_ago
        return posts, err
    monkeypatch.setattr(Wall, "get_wall_posts", pinned)
    with caplog.at_level(logging.INFO):
        cycle()
    assert db.get_post_by_source_id("vk_-1_1") is None
    assert "VK готово. добавлено=0 старые=1" in caplog.text
