"""A planned post whose photo MAX cannot download does not cost the slot (#112).

MAX answers "[400] proto.payload: Failed to upload image" when it cannot
download a photo by its link. The slot was already marked done, the post went
nowhere, and the plan lost the slot (#95: 3 / 1 / 3 slots a day). Now:
- the post is sent once more from its sources (a one-off download failure);
- if it still fails because of its photo in every channel of the slot, the
  slot gets the next post of the city - the one "Заменить" would give, only an
  approved one in a city with the AI filter; up to SCHED_REPLACE_TRIES posts;
- the posts that failed are deleted (reason broken_media) only when another
  post went through: when none did, MAX itself is likely down, and an outage
  must not wipe the pool;
- an ad, a partial delivery, a post without media, a channel failure and a
  text the admin edited are never a reason to change the post.

The MAX network is faked (FakeBot); the database and the scheduler job are real.
"""
import asyncio
import sqlite3
import sys
import types
from datetime import UTC, datetime, timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import scheduler.jobs as jobs  # noqa: E402
import scheduler.delivery as delivery  # noqa: E402
from database import db  # noqa: E402
from fakes import FakeBot  # noqa: E402
from max_api import MaxAPIError, MaxNetworkError  # noqa: E402
from utils import post_sender  # noqa: E402

KRASNOYARSK, NO_FILTER = 3, 17     # 17 has no AI filter
CHANNEL, OTHER_CHANNEL = -501, -502
BROKEN = 10 ** 6                      # MAX never downloads the photo


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def photo_url(key):
    return f"https://cdn.example/{key}.jpg"


def post(folder_id, key, hours_ago=1, *, approved=True, media=True):
    db.add_post(post_id=key, source="vk", title="t", text=f"Новость {key} про жизнь города — подробности о том, что произошло сегодня в городе",
                url="u", author="a", folder_id=folder_id,
                published_at=_now() - timedelta(hours=hours_ago),
                media_urls=[photo_url(key)] if media else None)
    row = db.get_post_by_source_id(key)
    if approved:
        db.set_ai_model(row["id"], "m")
    return row["id"]


def slot(post_id, folder_id=KRASNOYARSK, channels=(CHANNEL,)):
    p = db.get_post_by_id(post_id)
    return db.add_scheduled_post(post_id=post_id, channel_ids=[str(c) for c in channels],
                                 scheduled_at=_now() - timedelta(minutes=1), text=p["text"],
                                 folder_id=folder_id, media_list=p["media_urls"])


def run_due(monkeypatch, bot):
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    asyncio.run(jobs.check_scheduled_posts())


def sent_posts(bot, channel=CHANNEL):
    """Keys of the posts that reached the channel."""
    return [text.split()[1] for _, _, text, _, _ in bot.sends_to(channel)]


def exists(post_id):
    return db.get_post_by_id(post_id) is not None


def deletion_reason(post_id):
    conn = sqlite3.connect(db.db_path)
    row = conn.execute("SELECT reason FROM post_deletions WHERE post_id = ?", (post_id,)).fetchone()
    conn.close()
    return row[0] if row else None


def slot_post_id(slot_id):
    conn = sqlite3.connect(db.db_path)
    row = conn.execute("SELECT post_id, status FROM scheduled_posts WHERE id = ?", (slot_id,)).fetchone()
    conn.close()
    return row


@pytest.fixture(autouse=True)
def cities():
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT OR IGNORE INTO folders (id, name) VALUES (?, ?)",
                     [(KRASNOYARSK, "Красноярск"), (NO_FILTER, "Город без фильтра")])
    conn.commit()
    conn.close()


# --- what counts as a media failure -------------------------------------------------------

@pytest.mark.parametrize("error, media", [
    (MaxAPIError("proto.payload", "Failed to upload image", 400), True),
    (MaxAPIError("proto.payload", "Failed to upload image ", 400), True),
    (MaxAPIError("proto.payload", "Failed to upload image.", 400), True),     # as in test_post_preview
    # a video MAX processes slowly is not broken
    (MaxAPIError("attachment.not.ready", "Key: errors.process.attachment.file.not.processed", 400), False),
    (MaxAPIError("proto.payload", "Upload token is expired", 400), False),
    (MaxAPIError("proto.payload", "text: size must be between 0 and 4000", 400), False),
    (MaxAPIError("access.denied", "Insufficient permissions", 403), False),
    (MaxNetworkError("Server disconnected"), False),
    (RuntimeError("Failed to upload image"), False),
])
def test_media_error_is_a_refusal_of_the_attachment_only(error, media):
    assert post_sender.is_media_error(error) is media


# --- one more try from the sources ---------------------------------------------------------

def test_one_off_download_failure_is_retried_and_the_post_stays(monkeypatch, caplog):
    first = post(KRASNOYARSK, "first")
    spare = post(KRASNOYARSK, "spare")
    sid = slot(first)
    bot = FakeBot(broken_photos={photo_url("first"): 1})

    run_due(monkeypatch, bot)

    assert sent_posts(bot) == ["first"]
    assert db.get_post_by_id(first)["is_posted"] == 1
    assert slot_post_id(sid) == (first, "sent")
    assert not db.get_post_by_id(spare)["is_posted"]
    assert any("[MEDIA_RETRY]" in r.getMessage() for r in caplog.records)


def test_retry_is_not_spent_on_a_channel_failure(monkeypatch):
    post(KRASNOYARSK, "first")
    slot(db.get_post_by_source_id("first")["id"])
    bot = FakeBot(fail_channels={CHANNEL})
    tries = []
    real = post_sender.upload_all_timed

    async def counting(*a, **k):
        tries.append(k.get("use_tokens", True))
        return await real(*a, **k)

    monkeypatch.setattr(post_sender, "upload_all_timed", counting)
    run_due(monkeypatch, bot)
    assert tries == [True]


# --- the slot gets another post -----------------------------------------------------------

def test_post_with_a_broken_photo_is_replaced_by_the_next_post_of_the_city(monkeypatch, caplog):
    broken = post(KRASNOYARSK, "broken")
    older = post(KRASNOYARSK, "older", hours_ago=5)
    newest = post(KRASNOYARSK, "newest", hours_ago=2)
    sid = slot(broken)
    bot = FakeBot(broken_photos={photo_url("broken"): BROKEN})

    run_due(monkeypatch, bot)

    assert sent_posts(bot) == ["newest"]                    # the one "Заменить" would give
    assert slot_post_id(sid) == (newest, "sent")
    assert db.get_post_by_id(newest)["is_posted"] == 1
    assert not exists(broken) and deletion_reason(broken) == "broken_media"
    assert not db.get_post_by_id(older)["is_posted"]
    conn = sqlite3.connect(db.db_path)
    history = conn.execute("SELECT post_id, channel_id FROM post_history WHERE post_id IN (?, ?)",
                           (broken, newest)).fetchall()
    conn.close()
    assert history == [(newest, str(CHANNEL))]
    messages = [r.getMessage() for r in caplog.records]
    assert any("[SCHED_REPLACE]" in m and f"заменён на {newest}" in m for m in messages)
    assert not any("слот в плане потерян" in m for m in messages)


def test_replacement_goes_to_every_channel_of_the_slot(monkeypatch):
    broken = post(KRASNOYARSK, "broken")
    spare = post(KRASNOYARSK, "spare")
    slot(broken, channels=(CHANNEL, OTHER_CHANNEL))
    bot = FakeBot(broken_photos={photo_url("broken"): BROKEN})

    run_due(monkeypatch, bot)

    assert sent_posts(bot, CHANNEL) == ["spare"]
    assert sent_posts(bot, OTHER_CHANNEL) == ["spare"]
    assert db.get_post_by_id(spare)["is_posted"] == 1


def test_three_broken_replacements_and_nothing_is_deleted(monkeypatch, caplog):
    """No post went through: rather an outage of MAX than four broken photos."""
    keys = ["broken", "r1", "r2", "r3", "r4"]
    ids = {k: post(KRASNOYARSK, k, hours_ago=i + 1) for i, k in enumerate(keys)}
    sid = slot(ids["broken"])
    bot = FakeBot(broken_photos={photo_url(k): BROKEN for k in keys[:4]})

    run_due(monkeypatch, bot)

    assert sent_posts(bot) == []
    for k in keys:
        assert exists(ids[k]) and not db.get_post_by_id(ids[k])["is_posted"]
    refused = [c[2].split()[1] for c in bot.calls if c[0] == "refused"]
    assert refused == ["broken", "broken", "r1", "r1", "r2", "r2", "r3", "r3"]   # each retried once, r4 not tried
    assert slot_post_id(sid) == (ids["broken"], "failed")
    assert any("НЕ ДОСТАВЛЕН" in r.getMessage() for r in caplog.records)


def test_broken_posts_are_deleted_once_another_post_went_through(monkeypatch):
    broken = post(KRASNOYARSK, "broken", hours_ago=1)
    r1 = post(KRASNOYARSK, "r1", hours_ago=2)
    r2 = post(KRASNOYARSK, "r2", hours_ago=3)
    sid = slot(broken)
    bot = FakeBot(broken_photos={photo_url("broken"): BROKEN, photo_url("r1"): BROKEN})

    run_due(monkeypatch, bot)

    assert sent_posts(bot) == ["r2"]
    assert slot_post_id(sid) == (r2, "sent")
    assert deletion_reason(broken) == "broken_media"
    assert deletion_reason(r1) == "broken_media"


def test_ai_city_never_gets_an_unchecked_post(monkeypatch):
    broken = post(KRASNOYARSK, "broken")
    unchecked = post(KRASNOYARSK, "unchecked", approved=False)
    slot(broken)
    bot = FakeBot(broken_photos={photo_url("broken"): BROKEN})

    run_due(monkeypatch, bot)

    assert sent_posts(bot) == []
    assert not db.get_post_by_id(unchecked)["is_posted"]


def test_city_without_the_filter_gets_the_newest_post(monkeypatch):
    broken = post(NO_FILTER, "broken", approved=False)
    unchecked = post(NO_FILTER, "unchecked", approved=False)
    slot(broken, folder_id=NO_FILTER)
    bot = FakeBot(broken_photos={photo_url("broken"): BROKEN})

    run_due(monkeypatch, bot)

    assert sent_posts(bot) == ["unchecked"]
    assert db.get_post_by_id(unchecked)["is_posted"] == 1


def test_replacement_without_media_is_fine(monkeypatch):
    broken = post(KRASNOYARSK, "broken")
    text_only = post(KRASNOYARSK, "text", media=False)
    slot(broken)
    bot = FakeBot(broken_photos={photo_url("broken"): BROKEN})

    run_due(monkeypatch, bot)

    assert sent_posts(bot) == ["text"]
    assert db.get_post_by_id(text_only)["is_posted"] == 1
    assert exists(broken)          # a post without a photo proves nothing about photos


def test_replacement_that_fails_not_because_of_media_stops_the_search(monkeypatch):
    broken = post(KRASNOYARSK, "broken")
    stuck = post(KRASNOYARSK, "stuck", hours_ago=1)
    after = post(KRASNOYARSK, "after", hours_ago=2)
    slot(broken)

    class ChannelGoneForStuck(FakeBot):
        async def send_message(self, chat_id, text, attachments=None, disable_link_preview=False, notify=True):
            if "stuck" in str(text):
                raise MaxAPIError("access.denied", "Insufficient permissions", 403)
            return await super().send_message(chat_id, text, attachments, disable_link_preview, notify)

    bot = ChannelGoneForStuck(broken_photos={photo_url("broken"): BROKEN})
    run_due(monkeypatch, bot)

    assert sent_posts(bot) == []
    assert exists(stuck) and deletion_reason(stuck) is None       # its photo is fine
    assert not db.get_post_by_id(after)["is_posted"]


# --- never a reason to change the post ------------------------------------------------------

def test_channel_failure_keeps_the_post(monkeypatch):
    first = post(KRASNOYARSK, "first")
    spare = post(KRASNOYARSK, "spare")
    slot(first)
    bot = FakeBot(fail_channels={CHANNEL})

    run_due(monkeypatch, bot)

    assert exists(first) and deletion_reason(first) is None
    assert not db.get_post_by_id(spare)["is_posted"]


def test_partial_delivery_keeps_the_post(monkeypatch):
    first = post(KRASNOYARSK, "first")
    spare = post(KRASNOYARSK, "spare")
    slot(first, channels=(CHANNEL, OTHER_CHANNEL))
    bot = FakeBot(fail_channels={OTHER_CHANNEL})

    run_due(monkeypatch, bot)

    assert sent_posts(bot) == ["first"]
    assert exists(first)
    assert not db.get_post_by_id(spare)["is_posted"]


def test_post_without_media_is_not_replaced(monkeypatch):
    first = post(KRASNOYARSK, "first", media=False)
    spare = post(KRASNOYARSK, "spare")
    slot(first)
    real = post_sender.try_send_post

    async def refuse_first(bot, channel_id, publish, signature=None):
        if publish["id"] == first:                       # cannot be about media
            return MaxAPIError("proto.payload", "Failed to upload image", 400)
        return await real(bot, channel_id, publish, signature)

    monkeypatch.setattr(post_sender, "try_send_post", refuse_first)
    run_due(monkeypatch, FakeBot())

    assert exists(first)
    assert not db.get_post_by_id(spare)["is_posted"]


def test_ad_is_never_replaced(monkeypatch):
    spare = post(KRASNOYARSK, "spare")
    sid = db.add_scheduled_post(post_id=None, channel_ids=[str(CHANNEL)],
                                scheduled_at=_now() - timedelta(minutes=1), text="Реклама",
                                is_ad=1, folder_id=KRASNOYARSK)

    async def refuse(*a, **k):
        raise MaxAPIError("proto.payload", "Failed to upload image", 400)

    monkeypatch.setattr(delivery, "_send_scheduled_ad", refuse)
    bot = FakeBot()
    run_due(monkeypatch, bot)

    assert bot.sends_to(CHANNEL) == []
    assert not db.get_post_by_id(spare)["is_posted"]
    assert slot_post_id(sid) == (None, "failed")


def test_slot_keeps_the_formatting_of_the_replacement(monkeypatch):
    broken = post(KRASNOYARSK, "broken")
    spare = post(KRASNOYARSK, "spare")
    markup = '[{"type": "strong", "from": 0, "length": 7}]'
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET text_markup = ? WHERE id = ?", (markup, spare))
    conn.commit()
    sid = slot(broken)
    run_due(monkeypatch, FakeBot(broken_photos={photo_url("broken"): BROKEN}))

    row = conn.execute("SELECT post_id, text, text_markup FROM scheduled_posts WHERE id = ?", (sid,)).fetchone()
    conn.close()
    assert row == (spare, db.get_post_by_id(spare)["text"], markup)


def test_post_that_reached_one_channel_is_kept(monkeypatch):
    """The photo failed in the first channel (twice) and went to the second:
    a partial delivery, the post stays."""
    first = post(KRASNOYARSK, "first")
    spare = post(KRASNOYARSK, "spare")
    slot(first, channels=(CHANNEL, OTHER_CHANNEL))
    bot = FakeBot(broken_photos={photo_url("first"): 2})

    run_due(monkeypatch, bot)

    assert sent_posts(bot, CHANNEL) == []
    assert sent_posts(bot, OTHER_CHANNEL) == ["first"]
    assert exists(first)
    assert not db.get_post_by_id(spare)["is_posted"]


def test_media_failure_in_one_channel_and_channel_failure_in_another_keep_the_post(monkeypatch):
    first = post(KRASNOYARSK, "first")
    spare = post(KRASNOYARSK, "spare")
    slot(first, channels=(CHANNEL, OTHER_CHANNEL))
    bot = FakeBot(fail_channels={OTHER_CHANNEL}, broken_photos={photo_url("first"): BROKEN})

    run_due(monkeypatch, bot)

    assert exists(first)
    assert not db.get_post_by_id(spare)["is_posted"]


def test_media_with_nothing_to_load_again_is_not_retried():
    """A permanent token (an uploaded photo without its link) cannot be loaded
    again: the refusal goes straight to the caller."""
    calls = []

    async def send(attachments):
        calls.append(attachments)
        raise MaxAPIError("proto.payload", "Failed to upload image", 400)

    with pytest.raises(MaxAPIError):
        asyncio.run(post_sender.send_with_media(FakeBot(), [{"token": "uploaded"}], send))
    assert len(calls) == 1


def test_pool_city_is_refilled_after_the_replacement(monkeypatch):
    from scheduler import autopilot_jobs
    broken = post(KRASNOYARSK, "broken")
    post(KRASNOYARSK, "spare")
    slot(broken)
    run_due(monkeypatch, FakeBot(broken_photos={photo_url("broken"): BROKEN}))
    assert KRASNOYARSK in autopilot_jobs._hungry


def test_slot_without_a_city_keeps_the_post(monkeypatch):
    first = post(KRASNOYARSK, "first")
    spare = post(KRASNOYARSK, "spare")
    slot(first, folder_id=None)
    run_due(monkeypatch, FakeBot(broken_photos={photo_url("first"): BROKEN}))

    assert exists(first) and deletion_reason(first) is None
    assert not db.get_post_by_id(spare)["is_posted"]


def test_text_edited_by_the_admin_is_not_replaced(monkeypatch):
    first = post(KRASNOYARSK, "first")
    spare = post(KRASNOYARSK, "spare")
    sid = slot(first)
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE scheduled_posts SET text = 'first Текст админа' WHERE id = ?", (sid,))
    conn.commit()
    conn.close()
    run_due(monkeypatch, FakeBot(broken_photos={photo_url("first"): BROKEN}))

    assert exists(first)
    assert not db.get_post_by_id(spare)["is_posted"]


def test_slot_whose_post_is_already_gone_is_replaced(monkeypatch):
    """Manual slots are one per channel with the same post and no text of
    their own: the first one deleted the broken post, the next one still has
    its photo in the slot."""
    first = post(KRASNOYARSK, "first")
    spare = post(KRASNOYARSK, "spare")
    sid = slot(first)
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE scheduled_posts SET text = NULL WHERE id = ?", (sid,))
    conn.commit()
    conn.close()
    db.delete_post(first, reason="test")
    run_due(monkeypatch, FakeBot(broken_photos={photo_url("first"): BROKEN}))

    assert db.get_post_by_id(spare)["is_posted"] == 1


def test_edited_slot_whose_post_is_gone_is_not_replaced(monkeypatch):
    first = post(KRASNOYARSK, "first")
    spare = post(KRASNOYARSK, "spare")
    slot(first)
    db.delete_post(first, reason="test")
    run_due(monkeypatch, FakeBot(broken_photos={photo_url("first"): BROKEN}))

    assert not db.get_post_by_id(spare)["is_posted"]


def test_photo_from_another_storage_proves_nothing(monkeypatch):
    """VK's storage is down for MAX, a TG photo goes through: the VK posts are fine."""
    broken = post(KRASNOYARSK, "broken", hours_ago=1)
    r1 = post(KRASNOYARSK, "r1", hours_ago=2)
    other = post(KRASNOYARSK, "other", hours_ago=3)
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET media_urls = ? WHERE id = ?", ('["https://cdn4.telesco.pe/other.jpg"]', other))
    conn.commit()
    conn.close()
    slot(broken)
    run_due(monkeypatch, FakeBot(broken_photos={photo_url("broken"): BROKEN, photo_url("r1"): BROKEN}))

    assert db.get_post_by_id(other)["is_posted"] == 1
    assert exists(broken) and exists(r1)


def test_candidate_published_meanwhile_is_not_sent_again(monkeypatch):
    """While r1 is being tried, an admin publishes r2 from /posts."""
    broken = post(KRASNOYARSK, "broken", hours_ago=1)
    post(KRASNOYARSK, "r1", hours_ago=2)
    r2 = post(KRASNOYARSK, "r2", hours_ago=3)
    r3 = post(KRASNOYARSK, "r3", hours_ago=4)
    slot(broken)

    class AdminMeanwhile(FakeBot):
        async def send_message(self, chat_id, text, attachments=None, disable_link_preview=False, notify=True):
            if "r1" in str(text):
                db.mark_as_posted(r2)
            return await super().send_message(chat_id, text, attachments, disable_link_preview, notify)

    bot = AdminMeanwhile(broken_photos={photo_url("broken"): BROKEN, photo_url("r1"): BROKEN})
    run_due(monkeypatch, bot)

    assert sent_posts(bot) == ["r3"]
    assert db.get_post_by_id(r3)["is_posted"] == 1


def test_broken_post_is_gone_before_the_replacement_frees_other_slots(monkeypatch):
    """The replacement was fetched just before an admin put it into another
    slot. Publishing it refills that slot with the newest post of the city,
    and that must not be the broken post we are about to delete."""
    broken = post(KRASNOYARSK, "broken", hours_ago=1)
    spare = post(KRASNOYARSK, "spare", hours_ago=2)
    sid = slot(broken)
    later = db.add_scheduled_post(post_id=spare, channel_ids=[str(CHANNEL)],
                                  scheduled_at=_now() + timedelta(hours=3), text="x", folder_id=KRASNOYARSK)
    real = db.get_posts_for_replacement
    fetched = []

    def fetched_before_the_admin(folder_id, limit=100, checked_only=False):
        if not fetched:
            fetched.append(spare)
            return [db.get_post_by_id(spare)]
        return real(folder_id, limit, checked_only)

    monkeypatch.setattr(db, "get_posts_for_replacement", fetched_before_the_admin)
    run_due(monkeypatch, FakeBot(broken_photos={photo_url("broken"): BROKEN}))

    assert slot_post_id(sid) == (spare, "sent")
    assert deletion_reason(broken) == "broken_media"
    assert slot_post_id(later) is None or slot_post_id(later)[0] != broken


def test_formatting_added_by_the_admin_is_not_replaced(monkeypatch):
    first = post(KRASNOYARSK, "first")
    spare = post(KRASNOYARSK, "spare")
    sid = slot(first)
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE scheduled_posts SET text_markup = ? WHERE id = ?",
                 ('[{"type": "strong", "from": 0, "length": 7}]', sid))
    conn.commit()
    conn.close()
    run_due(monkeypatch, FakeBot(broken_photos={photo_url("first"): BROKEN}))

    assert exists(first)
    assert not db.get_post_by_id(spare)["is_posted"]


def test_manual_slot_without_its_own_text_is_replaced(monkeypatch):
    """/posts -> "Запланировать" without editing: the slot has no text of its own."""
    first = post(KRASNOYARSK, "first")
    spare = post(KRASNOYARSK, "spare")
    sid = slot(first)
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE scheduled_posts SET text = NULL WHERE id = ?", (sid,))
    conn.commit()
    conn.close()
    run_due(monkeypatch, FakeBot(broken_photos={photo_url("first"): BROKEN}))

    assert db.get_post_by_id(spare)["is_posted"] == 1
    assert deletion_reason(first) == "broken_media"


def test_one_storage_is_one_domain_whatever_the_server(monkeypatch):
    """VK spreads photos over sun9-1, sun9-2... userapi.com - one storage."""
    broken = post(KRASNOYARSK, "broken", hours_ago=1)
    spare = post(KRASNOYARSK, "spare", hours_ago=2)
    conn = sqlite3.connect(db.db_path)
    for pid, url in ((broken, "https://sun9-1.userapi.com/a.jpg"), (spare, "https://sun9-2.userapi.com/b.jpg")):
        conn.execute("UPDATE posts SET media_urls = ? WHERE id = ?", (f'["{url}"]', pid))
    conn.commit()
    conn.close()
    slot(broken)
    run_due(monkeypatch, FakeBot(broken_photos={"https://sun9-1.userapi.com/a.jpg": BROKEN}))

    assert db.get_post_by_id(spare)["is_posted"] == 1
    assert deletion_reason(broken) == "broken_media"


def test_replacement_is_recorded_even_if_the_cleanup_fails(monkeypatch):
    """The replacement is already in the channel: it must be marked published,
    or it would be published again."""
    broken = post(KRASNOYARSK, "broken")
    spare = post(KRASNOYARSK, "spare")
    slot(broken)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "delete_post", locked)
    run_due(monkeypatch, FakeBot(broken_photos={photo_url("broken"): BROKEN}))

    assert db.get_post_by_id(spare)["is_posted"] == 1
