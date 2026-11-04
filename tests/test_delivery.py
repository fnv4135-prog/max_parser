"""Delivery of a slot: its life cycle in the database (#81, 22.10).

Before, the slot was marked done before sending. A restart in the middle of a
send, a timeout or a network error lost the post without a trace ("НЕ
ДОСТАВЛЕН" was not even logged on a restart), a manual publication had no
record at all, and the plan's own state lived in memory. Now:
- pending -> sending -> sent | failed, late -> missed, removed -> cancelled;
- the channels the post reached are written at once, a retry and a restart
  send only to the others;
- before a retry and after a restart the channel is checked: MAX may have
  created the message while the bot got an error instead of the answer;
- a temporary failure is retried MAX_TRIES times a minute apart;
- every slot of the plan occupies its time, whatever its state;
- "Опубликовать сейчас" and the urgent ones go through the same delivery.

The MAX network is faked (FakeBot, with get_messages); the database is real.
"""
import asyncio
import logging
import sqlite3
import sys
import types
from datetime import datetime, timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import scheduler.delivery as delivery  # noqa: E402
import scheduler.jobs as jobs  # noqa: E402
from database import db  # noqa: E402
from fakes import FakeBot  # noqa: E402
from max_api import MaxAPIError, MaxNetworkError  # noqa: E402
from utils import clock  # noqa: E402

CITY = 17                     # no AI filter
CHANNEL, OTHER = -501, -502
T0 = datetime(2026, 10, 22, 9, 0)
TEXT = "Новость про жизнь города — подробности о том, что произошло сегодня"


@pytest.fixture
def now(monkeypatch):
    """The clock, moved by the test: now.at(minutes after T0)."""
    class Clock:
        value = T0

        def at(self, minutes):
            self.value = T0 + timedelta(minutes=minutes)
            return self.value
    c = Clock()
    monkeypatch.setattr(clock, "utc_now", lambda: c.value)
    return c


@pytest.fixture(autouse=True)
def city():
    conn = sqlite3.connect(db.db_path)
    conn.execute("INSERT OR IGNORE INTO folders (id, name) VALUES (?, 'Город')", (CITY,))
    conn.commit()
    conn.close()


def post(key="p1", text=TEXT):
    db.add_post(post_id=key, source="vk", title="t", text=f"{text} {key}", url="u", author="a",
                folder_id=CITY, published_at=T0 - timedelta(hours=1))
    return db.get_post_by_source_id(key)["id"]


def slot(post_id, channels=(CHANNEL,), at=T0, **extra):
    return db.add_scheduled_post(post_id=post_id, channel_ids=[str(c) for c in channels], scheduled_at=at,
                                 text=db.get_post_by_id(post_id)["text"], folder_id=CITY, **extra)


def run(monkeypatch, bot):
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    asyncio.run(jobs.check_scheduled_posts())


def row(sid):
    s = db.get_scheduled_by_id(sid)
    return s["status"], s["attempts"], s["sent_channels"]


def sends(bot, chat=CHANNEL):
    return len(bot.sends_to(chat))


# --- temporary failures -----------------------------------------------------------------------

def test_network_error_is_retried_a_minute_later(monkeypatch, now):
    sid = slot(post())
    bot = FakeBot(faults={CHANNEL: [MaxNetworkError("Server disconnected")]})

    run(monkeypatch, bot)
    assert row(sid) == ("pending", 1, [])
    assert sends(bot) == 0

    now.at(0.5)
    run(monkeypatch, bot)                         # the pause is not over yet
    assert row(sid) == ("pending", 1, [])

    now.at(1)
    run(monkeypatch, bot)
    assert row(sid) == ("sent", 1, [str(CHANNEL)])
    assert sends(bot) == 1
    assert [c[0] for c in bot.calls if c[1] == CHANNEL] == ["refused", "list", "send"]   # checked first


def test_message_created_without_an_answer_is_not_sent_twice(monkeypatch, now):
    """MAX created the message, the bot got a timeout: the check finds it."""
    pid = post()
    sid = slot(pid)
    bot = FakeBot(faults={CHANNEL: [("accepted", TimeoutError())]})

    run(monkeypatch, bot)
    assert row(sid) == ("pending", 1, [])
    now.at(1)
    run(monkeypatch, bot)

    assert sends(bot) == 1
    assert row(sid) == ("sent", 1, [str(CHANNEL)])
    assert db.get_post_by_id(pid)["is_posted"]


@pytest.mark.parametrize("error", [
    MaxAPIError("internal", "boom", 502),
    MaxAPIError("too.many.requests", "slow down", 429),
    MaxAPIError("attachment.not.ready", "not processed", 400),
    TimeoutError(),
])
def test_temporary_errors_are_retried(monkeypatch, now, error):
    sid = slot(post())
    bot = FakeBot(faults={CHANNEL: [error]})
    run(monkeypatch, bot)
    assert row(sid)[0] == "pending"
    now.at(1)
    run(monkeypatch, bot)
    assert row(sid)[0] == "sent"


def test_after_three_tries_the_slot_fails_and_says_so(monkeypatch, now, caplog):
    sid = slot(post())
    bot = FakeBot(faults={CHANNEL: [MaxNetworkError("down")] * 5})
    for minute in range(4):
        now.at(minute)
        run(monkeypatch, bot)

    status = db.get_scheduled_by_id(sid)
    assert (status["status"], status["attempts"]) == ("failed", 2)
    assert "MaxNetworkError" in status["outcome"]
    assert len([c for c in bot.calls if c[0] == "refused"]) == delivery.MAX_TRIES
    assert any("НЕ ДОСТАВЛЕН" in r.getMessage() for r in caplog.records if r.levelno == logging.ERROR)


def test_permanent_error_is_not_retried(monkeypatch, now):
    sid = slot(post())
    bot = FakeBot(fail_channels={CHANNEL})
    run(monkeypatch, bot)
    s = db.get_scheduled_by_id(sid)
    assert (s["status"], s["attempts"]) == ("failed", 0)
    assert "channel is not available" in s["outcome"]


def test_retry_goes_only_to_the_channel_that_failed(monkeypatch, now):
    sid = slot(post(), channels=(CHANNEL, OTHER))
    bot = FakeBot(faults={OTHER: [MaxNetworkError("down")]})

    run(monkeypatch, bot)
    assert row(sid) == ("pending", 1, [str(CHANNEL)])
    now.at(1)
    run(monkeypatch, bot)

    assert (sends(bot, CHANNEL), sends(bot, OTHER)) == (1, 1)
    assert row(sid) == ("sent", 1, [str(CHANNEL), str(OTHER)])
    assert not [c for c in bot.calls if c[0] == "list" and c[1] == CHANNEL]   # nothing to check there


def test_partial_delivery_is_sent_with_the_reason(monkeypatch, now, caplog):
    sid = slot(post(), channels=(CHANNEL, OTHER))
    bot = FakeBot(fail_channels={OTHER})
    run(monkeypatch, bot)
    s = db.get_scheduled_by_id(sid)
    assert s["status"] == "sent" and s["outcome"].startswith("partial:")
    assert any("доставлен частично" in r.getMessage() for r in caplog.records)


def test_channel_that_cannot_be_checked_is_not_sent_to(monkeypatch, now):
    sid = slot(post())
    bot = FakeBot(faults={CHANNEL: [("accepted", TimeoutError())]}, list_faults=1)
    run(monkeypatch, bot)
    now.at(1)
    run(monkeypatch, bot)                         # the check fails: no blind send
    assert sends(bot) == 1 and row(sid) == ("pending", 2, [])
    now.at(2)
    run(monkeypatch, bot)                         # the check works: the post is already there
    assert sends(bot) == 1 and row(sid) == ("sent", 2, [str(CHANNEL)])


# --- restart in the middle of a send ---------------------------------------------------------

def _left_sending(sid, at=T0):
    assert db.claim_slot(sid, at)


def test_restart_after_the_message_went_out_does_not_send_it_again(monkeypatch, now, caplog):
    pid = post()
    sid = slot(pid)
    _left_sending(sid)
    bot = FakeBot()                               # the message went out at T0, the answer was lost
    bot.channel_messages.append((CHANNEL, db.get_post_by_id(pid)["text"] + "\n\nПодпись",
                                 int((T0 - datetime(1970, 1, 1)).total_seconds() * 1000)))

    now.at(2)
    run(monkeypatch, bot)

    assert sends(bot) == 0
    assert row(sid) == ("sent", 0, [str(CHANNEL)])
    assert db.get_post_by_id(pid)["is_posted"]
    assert any("[SCHED_RESUME]" in r.getMessage() for r in caplog.records)


def test_restart_before_the_message_went_out_sends_it(monkeypatch, now):
    sid = slot(post())
    _left_sending(sid)
    bot = FakeBot()
    now.at(2)
    run(monkeypatch, bot)
    assert sends(bot) == 1 and row(sid)[0] == "sent"


def test_long_downtime_with_an_abandoned_slot_does_not_send_it(monkeypatch, now):
    sid = slot(post())
    _left_sending(sid)
    bot = FakeBot()
    now.at(delivery.LATE_MINUTES + 5)
    run(monkeypatch, bot)
    assert sends(bot) == 0
    assert db.get_scheduled_by_id(sid)["status"] == "missed"


def test_a_slot_this_process_is_sending_is_not_taken_as_abandoned(monkeypatch, now):
    sid = slot(post())
    _left_sending(sid)
    delivery._inflight.add(sid)
    try:
        bot = FakeBot()
        run(monkeypatch, bot)
        assert sends(bot) == 0 and row(sid)[0] == "sending"
    finally:
        delivery._inflight.discard(sid)


# --- late after downtime -----------------------------------------------------------------------

def test_late_news_is_missed_not_sent(monkeypatch, now, caplog):
    late = slot(post("late"), at=T0 - timedelta(minutes=delivery.LATE_MINUTES + 1))
    fresh = slot(post("fresh"), at=T0 - timedelta(minutes=2))
    bot = FakeBot()
    run(monkeypatch, bot)
    assert db.get_scheduled_by_id(late)["status"] == "missed"
    assert db.get_scheduled_by_id(fresh)["status"] == "sent"
    assert sends(bot) == 1
    assert any("[SCHED_MISSED]" in r.getMessage() for r in caplog.records)


def test_late_ad_still_goes_out(monkeypatch, now):
    sid = db.add_scheduled_post(post_id=None, channel_ids=[str(CHANNEL)], text="Реклама магазина",
                                scheduled_at=T0 - timedelta(hours=2), is_ad=1, folder_id=CITY)
    bot = FakeBot()
    run(monkeypatch, bot)
    assert sends(bot) == 1 and db.get_scheduled_by_id(sid)["status"] == "sent"


# --- removing a slot --------------------------------------------------------------------------

def test_cancel_only_a_waiting_slot(now):
    waiting, sending = slot(post("a")), slot(post("b"))
    _left_sending(sending)
    assert db.cancel_scheduled(waiting)
    assert not db.cancel_scheduled(sending)
    assert db.get_scheduled_by_id(waiting)["status"] == "cancelled"
    assert db.get_scheduled_by_id(sending)["status"] == "sending"


def test_every_plan_slot_of_the_day_occupies_its_time(now):
    """Before, only waiting slots counted: a plan rebuilt after a restart refilled
    sent slots and the ones the admin removed."""
    day = "2026-10-22"
    sent, removed, missed = (slot(post(k), at=T0 + timedelta(hours=h)) for k, h in (("s", 0), ("c", 1), ("m", 2)))
    _left_sending(sent)
    db.finish_slot(sent, "sent")
    db.cancel_scheduled(removed)
    db.miss_slot(missed, "late")
    slot(post("now"), at=T0 + timedelta(hours=3), origin="now")       # a manual publication: not the plan's

    assert db.get_scheduled_slots_today(CITY, target_date=day) == ["12:00", "13:00", "14:00"]
    assert len(db.get_scheduled_times_today(CITY, target_date=day)) == 3
    assert db.get_scheduled_by_folder(CITY) == []                     # nothing waits
    assert db.get_scheduled_count_by_folder() == {}


def test_rebuild_frees_the_future_times_the_admin_removed(now):
    past, future = slot(post("p"), at=T0 - timedelta(hours=1)), slot(post("f"), at=T0 + timedelta(hours=1))
    waiting = slot(post("w"), at=T0 + timedelta(hours=2))
    db.cancel_scheduled(past)
    db.cancel_scheduled(future)
    db.delete_pending_scheduled(CITY)
    assert db.get_scheduled_by_id(past)["status"] == "cancelled"          # the past stays as a record
    assert db.get_scheduled_by_id(future) is None
    assert db.get_scheduled_by_id(waiting) is None


def test_cleanup_keeps_a_slot_being_sent(now):
    sid = slot(post(), at=T0 - timedelta(days=30))
    _left_sending(sid)
    db.cleanup_old_posts(days=3)
    assert db.get_scheduled_by_id(sid) is not None


# --- manual publication ----------------------------------------------------------------------

def test_publish_now_goes_through_the_same_delivery(now):
    pid = post()
    bot = FakeBot(faults={OTHER: [MaxNetworkError("down")]})
    result = asyncio.run(delivery.publish_now(bot, db.get_post_by_id(pid),
                                              [(CHANNEL, "Подпись А"), (OTHER, "Подпись Б")], folder_id=CITY))

    assert result == {"sent": [str(CHANNEL)], "failed": [], "retrying": [str(OTHER)], "already": False}
    conn = sqlite3.connect(db.db_path)
    rows = conn.execute("SELECT origin, status, signature FROM scheduled_posts ORDER BY id").fetchall()
    conn.close()
    assert rows == [("now", "sent", "Подпись А"), ("now", "pending", "Подпись Б")]   # one slot per signature
    assert db.get_post_by_id(pid)["is_posted"]
    assert db.get_scheduled_slots_today(CITY, target_date="2026-10-22") == []        # not the plan's time


def test_publish_now_keeps_the_edited_text(now):
    p = db.get_post_by_id(post())
    p["text"] = "Текст, который поправил админ"
    bot = FakeBot()
    asyncio.run(delivery.publish_now(bot, p, [(CHANNEL, None)], folder_id=CITY))
    assert "поправил админ" in bot.sends_to(CHANNEL)[0][2]


def test_publish_now_failing_everywhere_reports_it(now):
    bot = FakeBot(fail_channels={CHANNEL})
    result = asyncio.run(delivery.publish_now(bot, db.get_post_by_id(post()), [(CHANNEL, None)], folder_id=CITY))
    assert result == {"sent": [], "failed": [str(CHANNEL)], "retrying": [], "already": False}


# --- the plan's state survives a restart ------------------------------------------------------

def test_plan_state_is_kept_in_the_database():
    assert db.get_plan_state(CITY) == {"attempted_date": None, "retry_at": None, "short": None,
                                       "ai_down_told": None}
    db.set_plan_state(CITY, attempted_date="2026-10-22", short=0)
    db.set_plan_state(CITY, ai_down_told="2026-10-22")
    assert db.get_plan_state(CITY) == {"attempted_date": "2026-10-22", "retry_at": None, "short": 0,
                                       "ai_down_told": "2026-10-22"}
    with pytest.raises(ValueError):
        db.set_plan_state(CITY, nonsense=1)


def test_fingerprint_ignores_spaces_punctuation_emoji_and_the_signature():
    fp = delivery._fingerprint("🔥 Новость  про — город!")
    assert delivery._fingerprint("Новость про город\n\nПодпись канала").startswith(fp)
    assert not delivery._fingerprint("Другая новость про город").startswith(fp)
    assert delivery._fingerprint("🔥 — !") == ""                       # nothing to compare: not checked


def test_plan_is_not_rebuilt_after_a_restart_the_same_day(monkeypatch):
    """Before, the day's mark lived in memory: a restart after plan_time built
    the plan again and refilled the slot the admin had removed."""
    from fakes import set_msk_now
    from scheduler import autopilot_jobs as aj
    from test_clock import _autopilot_city
    _autopilot_city()
    monkeypatch.setattr(aj, "get_bot", lambda: FakeBot())
    set_msk_now(monkeypatch, datetime(2026, 10, 3, 10, 30))
    asyncio.run(aj.run_autopilot_planner())
    first = [s["id"] for s in db.get_scheduled_by_folder(1)]
    assert db.cancel_scheduled(first[0])                    # "Удалить слот"

    aj._plan_short.clear()                                   # the restart: memory is gone
    set_msk_now(monkeypatch, datetime(2026, 10, 3, 14, 0))
    asyncio.run(aj.run_autopilot_planner())

    assert [s["id"] for s in db.get_scheduled_by_folder(1)] == first[1:]
    assert db.get_plan_state(1)["attempted_date"] == "2026-10-03"


# --- a slot waiting for a retry is already being sent ----------------------------------------

def test_slot_waiting_for_a_retry_cannot_be_changed(monkeypatch, now):
    """It may have reached part of its channels: replacing, removing or moving
    it would leave a channel with the other post or break the channel check."""
    pid = post()
    sid = slot(pid, channels=(CHANNEL, OTHER))
    run(monkeypatch, FakeBot(faults={OTHER: [MaxNetworkError("down")]}))
    assert row(sid) == ("pending", 1, [str(CHANNEL)])

    assert not db.cancel_scheduled(sid)
    assert not db.update_scheduled_time(sid, T0 + timedelta(hours=5))
    assert db.replace_scheduled_by_post(pid) == 0
    from handlers.autopilot import _slot_waiting
    assert not _slot_waiting(sid)
    assert db.get_scheduled_by_id(sid)["post_id"] == pid


def test_finished_slot_listed_as_sending_is_not_resumed(monkeypatch, now):
    """The minute job lists the sending slots, then works through them; one
    may be finished meanwhile by the one who sent it (publish_now)."""
    sid = slot(post())
    _left_sending(sid)
    listed = db.get_sending_slots()
    db.finish_slot(sid, "sent")
    monkeypatch.setattr(db, "get_sending_slots", lambda: listed)
    bot = FakeBot()
    run(monkeypatch, bot)
    assert bot.calls == []


# --- review 22.10: crash points, lateness, rebuild ------------------------------------------

class Killed(BaseException):
    """The process stops here: nothing after it runs (not an Exception the code could catch)."""


def restart():
    """A new process: nothing in memory."""
    delivery._inflight.clear()
    delivery._process_started = None


def test_restart_in_the_middle_of_a_photo_replacement_does_not_send_it_twice(monkeypatch, now):
    from test_send_failure import photo_url
    broken = db.add_post(post_id="broken", source="vk", title="t", text=f"{TEXT} broken", url="u", author="a",
                         folder_id=CITY, published_at=T0 - timedelta(hours=1), media_urls=[photo_url("broken")])
    broken = db.get_post_by_source_id("broken")["id"]
    spare = post("spare")
    sid = slot(broken, channels=(CHANNEL, OTHER), media_list=db.get_post_by_id(broken)["media_urls"])

    class DiesOnOther(FakeBot):
        async def send_message(self, chat_id, text, attachments=None, **kw):
            if chat_id == OTHER and "spare" in str(text):
                raise Killed()
            return await super().send_message(chat_id, text, attachments, **kw)

    bot = DiesOnOther(broken_photos={photo_url("broken"): 10 ** 6})
    with pytest.raises(Killed):
        run(monkeypatch, bot)
    assert db.get_scheduled_by_id(sid)["post_id"] == spare         # the candidate was written before sending
    assert row(sid) == ("sending", 0, [str(CHANNEL)])              # and the first channel at once

    restart()
    healthy = FakeBot()
    healthy.channel_messages = bot.channel_messages
    now.at(1)
    run(monkeypatch, healthy)

    assert sends(healthy, CHANNEL) == 0 and sends(healthy, OTHER) == 1
    assert row(sid) == ("sent", 0, [str(CHANNEL), str(OTHER)])
    assert db.get_post_by_id(spare)["is_posted"]


def test_timeout_after_accept_with_a_preloaded_token_is_not_resent_blindly():
    """send_with_media sent everything again from the sources on any error with
    old tokens; a timeout may mean MAX has the message."""
    import asyncio as aio

    from utils import post_sender
    calls = []

    async def send(attachments):
        calls.append(attachments)
        raise TimeoutError()

    uploaded = ([{"type": "image", "payload": {"token": "t"}}], {"token_ages": [3600.0]})
    with pytest.raises(TimeoutError):
        aio.run(post_sender.send_with_media(FakeBot(), ["https://cdn.example/a.jpg"], send, uploaded=uploaded))
    assert len(calls) == 1


def test_slot_waiting_for_a_retry_is_missed_after_downtime(monkeypatch, now):
    sid = slot(post())
    run(monkeypatch, FakeBot(faults={CHANNEL: [MaxNetworkError("down")]}))
    assert row(sid) == ("pending", 1, [])

    restart()                                         # the bot was down for three hours
    now.at(180)
    bot = FakeBot()
    run(monkeypatch, bot)
    assert sends(bot) == 0
    assert db.get_scheduled_by_id(sid)["status"] == "missed"
    assert [c[0] for c in bot.calls] == ["list"]      # the unknown channel was checked first


def test_partly_delivered_slot_after_downtime_is_closed_as_partial(monkeypatch, now):
    sid = slot(post(), channels=(CHANNEL, OTHER))
    run(monkeypatch, FakeBot(faults={OTHER: [MaxNetworkError("down")]}))
    restart()
    now.at(180)
    bot = FakeBot()
    run(monkeypatch, bot)
    s = db.get_scheduled_by_id(sid)
    assert sends(bot, OTHER) == 0 and s["status"] == "sent" and s["outcome"].startswith("partial")


def test_slot_behind_a_slow_job_is_sent_not_missed(monkeypatch, now):
    """The bot runs; the job was busy for half an hour (MAX timeouts)."""
    delivery._process_started = T0 - timedelta(hours=1)
    sid = slot(post(), at=T0)
    now.at(30)
    bot = FakeBot()
    run(monkeypatch, bot)
    assert sends(bot) == 1 and row(sid)[0] == "sent"


def test_rebuild_keeps_a_slot_waiting_for_a_retry_and_the_admins_slots(monkeypatch, now):
    retrying = slot(post("r"), channels=(CHANNEL, OTHER), at=T0)
    run(monkeypatch, FakeBot(faults={OTHER: [MaxNetworkError("down")]}))
    ad = db.add_scheduled_post(post_id=-1, channel_ids=[str(CHANNEL)], text="Реклама", is_ad=1,
                               scheduled_at=T0 + timedelta(hours=3), folder_id=CITY, origin="admin")
    deferred = slot(post("d"), at=T0 + timedelta(hours=4), origin="admin")
    planned = slot(post("p"), at=T0 + timedelta(hours=5))

    db.delete_pending_scheduled(CITY)

    assert db.get_scheduled_by_id(retrying)["status"] == "pending"
    assert db.get_scheduled_by_id(ad) is not None and db.get_scheduled_by_id(deferred) is not None
    assert db.get_scheduled_by_id(planned) is None
    day = db.get_scheduled_slots_today(CITY, target_date="2026-10-22")
    assert day == ["12:00", "15:00", "16:00"]            # the admin's slots occupy their time


def test_deferred_post_with_a_broken_photo_is_not_replaced(monkeypatch, now):
    from test_send_failure import photo_url
    db.add_post(post_id="mine", source="vk", title="t", text=f"{TEXT} mine", url="u", author="a",
                folder_id=CITY, published_at=T0 - timedelta(hours=1), media_urls=[photo_url("mine")])
    mine = db.get_post_by_source_id("mine")["id"]
    post("spare")
    sid = slot(mine, origin="admin", media_list=db.get_post_by_id(mine)["media_urls"])
    bot = FakeBot(broken_photos={photo_url("mine"): 10 ** 6})
    run(monkeypatch, bot)
    assert db.get_scheduled_by_id(sid)["post_id"] == mine
    assert db.get_scheduled_by_id(sid)["status"] == "failed"


def test_first_channel_is_recorded_before_the_second_is_tried(monkeypatch, now):
    sid = slot(post(), channels=(CHANNEL, OTHER))

    class DiesOnOther(FakeBot):
        async def send_message(self, chat_id, text, attachments=None, **kw):
            if chat_id == OTHER:
                raise Killed()
            return await super().send_message(chat_id, text, attachments, **kw)

    with pytest.raises(Killed):
        run(monkeypatch, DiesOnOther())
    assert row(sid) == ("sending", 0, [str(CHANNEL)])


def test_post_is_marked_published_when_a_resumed_slot_had_everything_delivered(monkeypatch, now):
    pid = post()
    sid = slot(pid)
    _left_sending(sid)
    db.mark_slot_channel(sid, CHANNEL)                 # killed before "published" was written
    restart()
    run(monkeypatch, FakeBot())
    assert row(sid)[0] == "sent" and db.get_post_by_id(pid)["is_posted"]


def _textless_ad():
    return db.add_scheduled_post(post_id=-1, channel_ids=[str(CHANNEL)], text="", is_ad=1,
                                 scheduled_at=T0, folder_id=CITY, origin="admin")


def test_textless_post_refused_by_max_is_retried_without_a_check(monkeypatch, now):
    sid = _textless_ad()
    bot = FakeBot(faults={CHANNEL: [MaxAPIError("too.many.requests", "slow down", 429)]})
    run(monkeypatch, bot)
    now.at(1)
    run(monkeypatch, bot)
    assert row(sid)[0] == "sent" and sends(bot) == 1
    assert not [c for c in bot.calls if c[0] == "list"]     # a refusal: MAX has no message, nothing to check


def test_textless_post_with_an_unknown_outcome_is_not_resent(monkeypatch, now):
    sid = _textless_ad()
    bot = FakeBot(faults={CHANNEL: [("accepted", TimeoutError())]})
    run(monkeypatch, bot)
    now.at(1)
    run(monkeypatch, bot)
    assert sends(bot) == 1
    s = db.get_scheduled_by_id(sid)
    assert s["status"] == "failed" and "Unverifiable" in s["outcome"]


# --- review 22.10, second round -----------------------------------------------------------

def test_deferred_post_for_two_channels_is_not_swapped_after_the_first(monkeypatch, now):
    """The admin deferred one post to two channels (a slot per channel): the
    first send marks it published, which used to give the second slot another post."""
    pid = post("mine")
    post("other")
    a = slot(pid, channels=(CHANNEL,), origin="admin")
    b = slot(pid, channels=(OTHER,), origin="admin")
    bot = FakeBot()
    run(monkeypatch, bot)
    assert db.get_scheduled_by_id(b)["post_id"] == pid
    assert "mine" in bot.sends_to(OTHER)[0][2]
    assert row(a)[0] == row(b)[0] == "sent"


def test_failed_check_followed_by_a_refusal_still_checks_before_sending(monkeypatch, now):
    sid = slot(post())

    class ListRefuses(FakeBot):
        refusals = 1

        async def get_messages(self, chat_id, from_ms, to_ms=0, count=100):
            if self.refusals:
                self.refusals -= 1
                self.calls.append(("list", chat_id, from_ms, to_ms))
                raise MaxAPIError("too.many.requests", "slow down", 429)
            return await super().get_messages(chat_id, from_ms, to_ms, count)

    bot = ListRefuses(faults={CHANNEL: [("accepted", TimeoutError())]})
    for minute in range(3):
        now.at(minute)
        run(monkeypatch, bot)
    assert sends(bot) == 1 and row(sid)[0] == "sent"


def test_replacement_with_an_unknown_outcome_stays_in_the_slot(monkeypatch, now):
    from test_send_failure import photo_url
    db.add_post(post_id="broken", source="vk", title="t", text=f"{TEXT} broken", url="u", author="a",
                folder_id=CITY, published_at=T0 - timedelta(hours=1), media_urls=[photo_url("broken")])
    broken = db.get_post_by_source_id("broken")["id"]
    spare = post("spare")
    sid = slot(broken, media_list=db.get_post_by_id(broken)["media_urls"])
    bot = FakeBot(broken_photos={photo_url("broken"): 10 ** 6})
    # the original: refused twice (once more from its source); the spare: timed out after MAX took it
    bot.faults = {CHANNEL: [None, None, ("accepted", TimeoutError())]}
    run(monkeypatch, bot)
    s = db.get_scheduled_by_id(sid)
    assert (s["post_id"], s["status"], s["unknown_channels"]) == (spare, "pending", [str(CHANNEL)])
    now.at(1)
    run(monkeypatch, bot)
    assert sends(bot) == 1                                         # found by the check, not sent again
    assert row(sid)[0] == "sent" and db.get_post_by_id(spare)["is_posted"]


def test_unknown_outcome_at_the_last_try_keeps_the_post_out_of_the_plan(monkeypatch, now):
    pid = post()
    sid = slot(pid)
    bot = FakeBot(faults={CHANNEL: [MaxNetworkError("a"), MaxNetworkError("b"), ("accepted", TimeoutError())]})
    for minute in range(4):
        now.at(minute)
        run(monkeypatch, bot)
    s = db.get_scheduled_by_id(sid)
    assert s["status"] == "failed" and s["outcome"].startswith("unknown:")
    assert db.get_post_by_id(pid)["is_posted"]


def test_post_published_by_a_button_while_its_slot_waits_for_a_retry(monkeypatch, now):
    pid = post()
    sid = slot(pid)
    bot = FakeBot(faults={CHANNEL: [MaxAPIError("too.many.requests", "slow down", 429)]})
    run(monkeypatch, bot)
    asyncio.run(delivery.publish_now(bot, db.get_post_by_id(pid), [(CHANNEL, None)], folder_id=CITY))
    now.at(1)
    run(monkeypatch, bot)
    assert sends(bot) == 1
    assert row(sid)[0] == "cancelled"


def test_partly_delivered_replacement_is_retried_on_the_rest(monkeypatch, now):
    from test_send_failure import photo_url
    db.add_post(post_id="broken", source="vk", title="t", text=f"{TEXT} broken", url="u", author="a",
                folder_id=CITY, published_at=T0 - timedelta(hours=1), media_urls=[photo_url("broken")])
    broken = db.get_post_by_source_id("broken")["id"]
    spare = post("spare")
    sid = slot(broken, channels=(CHANNEL, OTHER), media_list=db.get_post_by_id(broken)["media_urls"])
    bot = FakeBot(broken_photos={photo_url("broken"): 10 ** 6},
                  faults={OTHER: [None, None, MaxAPIError("internal", "boom", 502)]})
    run(monkeypatch, bot)
    s = db.get_scheduled_by_id(sid)
    assert (s["post_id"], s["status"], s["sent_channels"]) == (spare, "pending", [str(CHANNEL)])
    now.at(1)
    run(monkeypatch, bot)
    assert (sends(bot, CHANNEL), sends(bot, OTHER)) == (1, 1)
    assert row(sid)[0] == "sent"


def test_publish_now_does_not_send_a_post_twice(now):
    """A second admin, an old screen or a late tap: the post is already out or on its way."""
    pid = post()
    bot = FakeBot(faults={CHANNEL: [MaxNetworkError("down")]})
    first = asyncio.run(delivery.publish_now(bot, db.get_post_by_id(pid), [(CHANNEL, None)], folder_id=CITY))
    assert first["retrying"] == [str(CHANNEL)]                      # on its way: a retry is pending
    again = asyncio.run(delivery.publish_now(bot, db.get_post_by_id(pid), [(CHANNEL, None)], folder_id=CITY))
    assert again["already"] and again["sent"] == []
    assert len([c for c in bot.calls if c[0] in ("send", "refused")]) == 1


def test_two_plan_builds_at_once_do_not_double_the_slots(monkeypatch):
    """"Пересобрать" on one screen while the planner (or another screen) builds
    the same city's plan: the model is slow, both pick the same free slots."""
    from fakes import set_msk_now
    from scheduler import autopilot_jobs as aj
    from test_clock import _autopilot_city
    from utils import ai_filter as af
    _autopilot_city()
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET ai_model = NULL")                  # unchecked: the model is asked
    conn.commit()
    conn.close()

    async def slow(text, *, settings, source="", post_id=None, background=False):
        await asyncio.sleep(0.02)
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}
    monkeypatch.setattr(af, "classify_post", slow)
    monkeypatch.setattr(aj, "classify_post", slow)
    bot = FakeBot()
    monkeypatch.setattr(aj, "get_bot", lambda: bot)
    set_msk_now(monkeypatch, datetime(2026, 10, 3, 10, 30))

    async def both():
        await asyncio.gather(aj.build_autopilot_plan(1), aj.build_autopilot_plan(1))
    asyncio.run(both())

    conn = sqlite3.connect(db.db_path)
    rows = conn.execute("SELECT scheduled_at, post_id FROM scheduled_posts WHERE status = 'pending'").fetchall()
    conn.close()
    times = [r[0] for r in rows]
    posts_ = [r[1] for r in rows]
    assert len(times) == len(set(times)) == 7 and len(posts_) == len(set(posts_))


def test_a_post_taken_meanwhile_by_another_slot_is_not_planned_twice(monkeypatch):
    """While the model checks, an admin put the same post into a deferred slot."""
    from fakes import set_msk_now
    from scheduler import autopilot_jobs as aj
    from test_clock import _autopilot_city
    from utils import ai_filter as af
    _autopilot_city(posts=2)
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET ai_model = NULL")
    conn.commit()
    conn.close()
    taken = []

    async def slow(text, *, settings, source="", post_id=None, background=False):
        if not taken:
            taken.append(post_id)
            db.add_scheduled_post(post_id, ["-501"], datetime(2026, 10, 9, 12, 0), text=text,
                                  folder_id=1, origin="admin")
        await asyncio.sleep(0.01)
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}
    monkeypatch.setattr(af, "classify_post", slow)
    monkeypatch.setattr(aj, "classify_post", slow)
    bot = FakeBot()
    monkeypatch.setattr(aj, "get_bot", lambda: bot)
    set_msk_now(monkeypatch, datetime(2026, 10, 3, 10, 30))
    asyncio.run(aj.build_autopilot_plan(1))

    conn = sqlite3.connect(db.db_path)
    held = [r[0] for r in conn.execute("SELECT post_id FROM scheduled_posts WHERE status = 'pending'")]
    conn.close()
    assert held.count(taken[0]) == 1
