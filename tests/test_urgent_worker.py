"""Urgent posts, version 1 (#81, the owner's decisions of 04.11).

The path of an urgent post:
  - a cycle saves a post with an urgent word (at the start of a word) in a
    city where urgent posts are on and the AI filter works: it is queued
    (check), the cycle does not wait for the model;
  - urgent_worker takes the newest queued post of every city in turn, the
    city the model checked longest ago first: a busy city does not take all
    the model's time; no hourly limit per city any more;
  - the model rejects ads and other regions; a verdict of the pool refill is
    reused; no answer is no decision (the post waits, the pass stops, the city
    stays first);
  - approved without media - on the screen (ready); with media - all of it is
    uploaded to MAX first; not uploaded - a retry in 5 minutes, after 3 tries
    no_media, the admins never see it;
  - news older than 3 hours is not urgent: expired, wherever it waits;
  - once an hour an admin with notices on gets one short message if new
    urgent posts came; the old one is deleted; an empty queue removes it.

The model, MAX and the media upload are faked; the database and the code are real.
"""
import asyncio
import json
import sqlite3
import sys
import types
from datetime import datetime, timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import URGENT_MAX_AGE_HOURS, Database, db  # noqa: E402
from fakes import ADMIN, FakeBot  # noqa: E402
from scheduler import urgent  # noqa: E402
from utils import ai_filter as af  # noqa: E402
from utils import clock, media_preload  # noqa: E402
from test_vk_video import _vk_source, parse_job  # noqa: E402,F401  (fixture, taken by name below)

KAZAN, CHEL, YAR, NO_FILTER = 8, 4, 26, 2          # 2 has no AI filter
PHOTO = "https://vk.example/photo.jpg"


@pytest.fixture
def now(monkeypatch):
    """The bot's clock, moved by the test: now.at(minutes from the start)."""
    class Clock:
        start = clock.utc_now().replace(microsecond=0)
        value = start

        def at(self, minutes):
            self.value = self.start + timedelta(minutes=minutes)

    c = Clock()
    monkeypatch.setattr(clock, "utc_now", lambda: c.value)
    return c


@pytest.fixture
def world(monkeypatch, now):
    """The model passes everything but "реклама"; "down" - no verdict. MAX
    uploads media unless a source is in "broken". Kazan, Chelyabinsk and
    Yaroslavl have urgent posts on."""
    state = {"calls": [], "down": False, "broken": set(), "uploads": []}

    async def fake_classify(text, *, settings, source="", post_id=None, background=False):
        state["calls"].append(post_id)
        assert source == "срочные" and not background
        if state["down"]:
            return {"passed": True, "reason": ""}                    # fail open: no "model"
        if "реклама" in text:
            return {"passed": False, "reason": "реклама: тест", "model": "m", "says": ("ad",)}
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}

    async def fake_upload_all(bot, media, keep_photo_tokens=True, session_factory=None):
        state["keep_photo_tokens"] = keep_photo_tokens
        state["uploads"].append(list(media))
        failures = [f"photo {m}: http 500" for m in media if m in state["broken"]]
        uploaded = [m if m in state["broken"] else {"type": "photo", "url": m, "token": "tok", "token_at": 1.0}
                    for m in media]
        return uploaded, failures

    bot = FakeBot()
    monkeypatch.setattr(af, "classify_post", fake_classify)
    monkeypatch.setattr(media_preload, "upload_all", fake_upload_all)
    monkeypatch.setattr(urgent, "get_bot", lambda: bot)
    monkeypatch.setattr(urgent, "ADMIN_IDS", [ADMIN])
    state["bot"] = bot
    db.add_urgent_word("дтп")
    db.add_urgent_word("задержан")
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT OR IGNORE INTO folders (id, name) VALUES (?, ?)",
                     [(KAZAN, "Казань"), (CHEL, "Челябинск"), (YAR, "Ярославль"), (NO_FILTER, "Без фильтра")])
    conn.commit()
    conn.close()
    db.set_urgent_mode([KAZAN, CHEL, YAR, NO_FILTER], "manual")
    return state


_seq = iter(range(1, 10_000))


def queued(folder_id, text="ДТП на перекрёстке Ленина и Мира", minutes_ago=0, media=None):
    """A post the cycle has just saved and queued, as the cycle does. Its
    news time is minutes_ago before the bot's clock."""
    key = f"vk_-{folder_id}_{next(_seq)}"
    db.add_post(post_id=key, source="vk", title="t", text=f"{text} {key}", url="u", author="a",
                folder_id=folder_id, published_at=clock.utc_now() - timedelta(minutes=minutes_ago),
                media_urls=media)
    urgent.queue_urgent(key, f"{text} {key}")
    return db.get_post_by_source_id(key)["id"]


def status(post_id):
    row = db.get_urgent(post_id)
    return row["urgent_status"] if row else None


def walk():
    asyncio.run(urgent.urgent_pass())


def notices(bot):
    return [c for c in bot.calls if c[0] == "send_user"]


# --- the queue ---------------------------------------------------------------------------

def test_queueing_does_not_call_the_model(world):
    pid = queued(KAZAN)
    assert (status(pid), db.get_urgent(pid)["word"]) == ("check", "дтп")
    assert world["calls"] == [] and db.urgent_queue_counts() == {}


@pytest.mark.parametrize("text, word", [
    ("Задержан водитель", "задержан"),
    ("Водитель задержана полицией", "задержан"),          # the word with an ending
    ("ДТП: столкнулись два автобуса", "дтп"),
    ("Незадержанный рейс прибыл вовремя", None),          # not in the middle of another word
    ("Новый сквер у реки", None),
])
def test_an_urgent_word_starts_a_word(world, text, word):
    assert db.match_urgent_word(text) == word


def test_only_cities_that_are_on_and_have_the_ai_filter_are_queued(world):
    db.set_urgent_mode([CHEL], "off")
    assert status(queued(NO_FILTER)) is None                  # on, but no AI filter
    assert status(queued(CHEL)) is None                       # off
    assert status(queued(KAZAN, text="Открыли новый сквер")) is None
    assert status(queued(KAZAN)) == "check"


def test_an_unknown_mode_is_refused(world):
    with pytest.raises(ValueError):
        db.set_urgent_mode([KAZAN], "auto")                   # version 2 adds it deliberately


def test_vk_cycle_queues_without_waiting_for_the_model(request, monkeypatch):
    parse_job_module, _ = request.getfixturevalue("parse_job")

    async def no_model(*args, **kwargs):
        raise AssertionError("the cycle must not wait for the model")

    monkeypatch.setenv("VIDEO_FOLDERS", "")
    monkeypatch.setattr(af, "classify_post", no_model)
    db.add_urgent_word("пожар")
    db.set_urgent_mode([CHEL], "manual")
    _vk_source(CHEL)
    asyncio.run(parse_job_module.parse_vk_and_save())
    post = db.get_post_by_source_id("vk_-1_10")              # "Пожар на улице Ленина"
    assert (status(post["id"]), db.get_urgent(post["id"])["word"]) == ("check", "пожар")


# --- the model, city by city ---------------------------------------------------------------

def test_cities_take_turns_one_post_each(world):
    """A busy city does not take all the model's time (the owner, 04.11)."""
    kazan = [queued(KAZAN, minutes_ago=m) for m in (30, 20, 10)]
    chel = queued(CHEL, minutes_ago=15)
    yar = queued(YAR, minutes_ago=40)
    walk()
    assert world["calls"] == [chel, kazan[2], yar]           # never checked: by city number; newest first
    walk()
    assert world["calls"][3:] == [kazan[1]]
    walk()
    assert world["calls"][4:] == [kazan[0]]
    assert {status(p) for p in kazan + [chel, yar]} == {"ready"}


def test_the_city_checked_longest_ago_goes_first(world, now):
    queued(KAZAN)
    walk()                                                    # Kazan checked at 0
    now.at(5)
    queued(CHEL)
    walk()                                                    # Chelyabinsk checked at 5
    now.at(10)
    chel, kazan = queued(CHEL), queued(KAZAN)
    walk()
    assert world["calls"][2:] == [kazan, chel]


def test_rejected_by_the_model_is_never_shown(world):
    ad = queued(KAZAN, text="ДТП? Нет, реклама автосервиса")
    walk()
    assert status(ad) == "rejected" and db.get_post_by_id(ad)["ai_reject_reason"] == "реклама: тест"
    assert db.get_post_by_id(ad)["ai_model"] == "m"            # the pool gets the verdict too
    walk()
    assert world["calls"] == [ad] and db.urgent_queue_counts() == {}


def test_a_verdict_of_the_pool_is_reused(world):
    ok, bad = queued(KAZAN, minutes_ago=5), queued(CHEL, minutes_ago=5)
    for pid, reason in ((ok, ""), (bad, "чужой регион: тест")):
        db.set_ai_model(pid, "m")
        db.set_ai_reject_reason(pid, reason)
    walk()
    assert world["calls"] == []
    assert (status(ok), status(bad)) == ("ready", "rejected")


def test_no_answer_is_no_decision_and_the_pass_stops(world, now):
    queued(CHEL)
    walk()                                                    # Chelyabinsk had its turn
    now.at(1)
    kazan, chel = queued(KAZAN), queued(CHEL)
    world["down"] = True
    walk()
    assert world["calls"][1:] == [kazan]                      # the pass stops at the first silence
    assert (status(kazan), status(chel)) == ("check", "check")
    world["down"] = False
    now.at(2)
    walk()
    assert world["calls"][2:] == [chel, kazan]                # the turn went on: Kazan waits behind
    assert (status(kazan), status(chel)) == ("ready", "ready")


def test_an_hours_long_model_outage_burns_nothing(world, now):
    """The model is down for an hour: nothing is decided, nothing is lost;
    when it is back, the queue is checked as if nothing happened."""
    posts = [queued(city, minutes_ago=m) for city in (KAZAN, CHEL, YAR) for m in (1, 2, 3)]
    world["down"] = True
    for second in range(0, 3600, 10):
        now.value = now.start + timedelta(seconds=second)
        if second % 600 == 0:
            free = queued(CHEL)                               # the pool's verdict: it proves nothing about the model
            db.set_ai_model(free, "m")
        walk()
    assert {status(p) for p in posts} == {"check"}
    assert {db.get_urgent(p)["check_tries"] for p in posts} == {0}
    world["down"] = False
    for minute in range(61, 80):
        now.at(minute)
        walk()
    assert {status(p) for p in posts} == {"ready"}


def test_a_post_the_model_never_answers_does_not_hold_the_others(world, monkeypatch, now, caplog):
    """The model always times out on one post (a huge text): the other cities
    are checked, and after URGENT_CHECK_TRIES silences the post is not shown."""
    real = af.classify_post
    poisoned = queued(KAZAN, text="ДТП " + "очень длинный текст " * 50)
    others = [queued(CHEL), queued(YAR)]

    async def silent_on_one(text, **kwargs):
        if kwargs["post_id"] == poisoned:
            world["calls"].append(poisoned)
            return {"passed": True, "reason": ""}
        return await real(text, **kwargs)
    monkeypatch.setattr(af, "classify_post", silent_on_one)
    for minute in range(1, 8):
        now.at(minute)
        walk()
        others.append(queued(CHEL))                           # the model keeps answering other posts
    walk()
    assert {status(p) for p in others} == {"ready"}
    assert status(poisoned) == "unchecked" and world["calls"].count(poisoned) == urgent.URGENT_CHECK_TRIES
    assert "не ответила 3 раза - срочная не показана" in caplog.text


def test_a_post_decided_while_the_model_thinks_stays_decided(world, monkeypatch):
    """The plan published it, or it was dismissed, during the model call."""
    real = af.classify_post
    pid = queued(KAZAN, media=[PHOTO])

    async def plan_publishes_meanwhile(text, **kwargs):
        db.mark_as_posted(pid)
        return await real(text, **kwargs)
    monkeypatch.setattr(af, "classify_post", plan_publishes_meanwhile)
    walk()
    assert status(pid) == "published" and world["uploads"] == []          # no upload, no "retry" in the log
    assert urgent.urgent_line().startswith("[URGENT] queued=1 checked=1 model=1 rejected=0 ready=0 media_retry=0")


def test_the_pool_verdict_made_during_the_call_is_the_one_kept(world, monkeypatch):
    """The pool refill checked the same post at the same time and rejected it."""
    real = af.classify_post
    pid = queued(KAZAN)

    async def pool_rejects_meanwhile(text, **kwargs):
        db.set_ai_model(pid, "pool")
        db.set_ai_reject_reason(pid, "[фон] реклама: тест")
        return await real(text, **kwargs)
    monkeypatch.setattr(af, "classify_post", pool_rejects_meanwhile)
    walk()
    post = db.get_post_by_id(pid)
    assert status(pid) == "rejected" and (post["ai_model"], post["ai_reject_reason"]) == ("pool", "[фон] реклама: тест")


def test_a_post_published_elsewhere_is_left_alone(world):
    pid = queued(KAZAN)
    db.mark_as_posted(pid)                                    # the plan or /posts sent it
    walk()
    assert world["calls"] == [] and status(pid) == "published"


def test_a_city_turned_off_is_not_checked_nor_shown(world):
    shown = queued(CHEL)
    walk()
    waiting = queued(KAZAN)
    db.set_urgent_mode([KAZAN, CHEL], "off")
    assert status(queued(KAZAN)) is None                      # not queued: the city is off
    walk()
    assert world["calls"] == [shown] and status(waiting) == "check"        # the model is not asked
    assert db.urgent_queue_counts() == {} and db.next_urgent() is None
    db.set_urgent_mode([CHEL], "manual")
    assert db.urgent_queue_counts() == {CHEL: 1} and status(shown) == "ready"


def test_a_city_that_lost_the_ai_filter_is_turned_off(world, monkeypatch, caplog):
    """NO_FILTER was turned on (as if the filter was removed from it later):
    it cannot be turned off on the screen, so the bot does it at start."""
    async def stop(seconds):
        raise asyncio.CancelledError

    async def nothing():
        return None
    monkeypatch.setattr(urgent, "urgent_pass", nothing)
    monkeypatch.setattr(urgent.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(urgent.urgent_worker())                  # the bot starts
    assert db.urgent_modes()[NO_FILTER] == "off" and db.urgent_modes()[KAZAN] == "manual"
    assert "срочные выключены в городах без ИИ-фильтра: [2]" in caplog.text


# --- media ------------------------------------------------------------------------------

def test_without_media_it_is_shown_at_once(world, now):
    pid = queued(KAZAN, minutes_ago=7)
    walk()
    row = db.get_urgent(pid)
    assert row["urgent_status"] == "ready" and world["uploads"] == []
    assert row["ready_at"] == clock.to_db(now.value)


def test_media_is_uploaded_before_the_post_is_shown(world, monkeypatch):
    monkeypatch.setenv("PHOTO_PRELOAD_FOLDERS", str(KAZAN))
    pid = queued(KAZAN, media=[PHOTO])
    walk()
    assert status(pid) == "ready" and world["uploads"] == [[PHOTO]] and world["keep_photo_tokens"]
    assert json.loads(db.get_post_by_id(pid)["media_urls"]) == [
        {"type": "photo", "url": PHOTO, "token": "tok", "token_at": 1.0}]


def test_photo_tokens_are_kept_only_where_the_switch_allows(world, monkeypatch):
    """#60: outside PHOTO_PRELOAD_FOLDERS photos are checked, not tokenised."""
    monkeypatch.setenv("PHOTO_PRELOAD_FOLDERS", str(CHEL))
    queued(KAZAN, media=[PHOTO])
    walk()
    assert world["keep_photo_tokens"] is False


def test_media_not_uploaded_is_retried_then_the_post_is_dropped(world, now, caplog):
    pid = queued(KAZAN, media=[PHOTO])
    world["broken"].add(PHOTO)
    walk()
    assert status(pid) == "media" and db.urgent_queue_counts() == {}
    now.at(urgent.URGENT_MEDIA_RETRY_MINUTES - 1)
    walk()
    assert len(world["uploads"]) == 1                          # not before the pause
    for attempt in (2, 3):
        now.at(urgent.URGENT_MEDIA_RETRY_MINUTES * (attempt - 1) + 1)
        walk()
        assert len(world["uploads"]) == attempt
    assert status(pid) == "no_media" and db.next_urgent() is None
    assert "попытка 3 из 3, срочная снята" in caplog.text and "http 500" in caplog.text
    now.at(60)
    walk()
    assert len(world["uploads"]) == 3                          # never again


def test_media_uploaded_on_a_retry_shows_the_post(world, now):
    pid = queued(KAZAN, media=[PHOTO])
    world["broken"].add(PHOTO)
    walk()
    world["broken"].clear()                                   # MAX was busy for a minute
    now.at(urgent.URGENT_MEDIA_RETRY_MINUTES)
    walk()
    assert status(pid) == "ready" and db.get_urgent(pid)["media_tries"] == 1


def test_media_changed_during_the_upload_is_uploaded_again(world, monkeypatch):
    pid = queued(KAZAN, media=[PHOTO])
    real = media_preload.upload_all

    async def admin_replaces_the_photo(bot, media, keep_photo_tokens=True, session_factory=None):
        db.update_post_media(pid, ["https://vk.example/other.jpg"])
        return await real(bot, media)
    monkeypatch.setattr(media_preload, "upload_all", admin_replaces_the_photo)
    walk()
    assert status(pid) == "media"
    monkeypatch.setattr(media_preload, "upload_all", real)
    walk()
    assert status(pid) == "ready"
    assert json.loads(db.get_post_by_id(pid)["media_urls"])[0]["url"] == "https://vk.example/other.jpg"


def test_an_upload_that_raises_counts_as_a_failure(world, monkeypatch):
    pid = queued(KAZAN, media=[PHOTO])

    async def no_network(bot, media, keep_photo_tokens=True, session_factory=None):
        raise OSError("network is unreachable")
    monkeypatch.setattr(media_preload, "upload_all", no_network)
    walk()
    assert status(pid) == "media" and db.get_urgent(pid)["media_tries"] == 1


def test_a_post_decided_during_a_failing_upload_is_not_retried(world, monkeypatch, caplog):
    pid = queued(KAZAN, media=[PHOTO])
    world["broken"].add(PHOTO)
    real = media_preload.upload_all

    async def plan_publishes_meanwhile(bot, media, keep_photo_tokens=True, session_factory=None):
        db.mark_as_posted(pid)
        return await real(bot, media)
    monkeypatch.setattr(media_preload, "upload_all", plan_publishes_meanwhile)
    walk()
    assert status(pid) == "published" and "медиа не загрузилось" not in caplog.text


def test_broken_media_data_is_a_failed_try_not_a_stuck_pass(world):
    """Media that is not a JSON list: a failed try, the rest of the pass goes on."""
    pid = queued(KAZAN, media=[PHOTO])
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET media_urls = '[broken' WHERE id = ?", (pid,))
    conn.commit()
    conn.close()
    other = queued(CHEL)
    walk()
    assert status(pid) == "media" and db.get_urgent(pid)["media_tries"] == 1 and status(other) == "ready"


def test_media_waits_while_the_bot_is_not_ready(world, monkeypatch):
    pid = queued(KAZAN, media=[PHOTO])
    monkeypatch.setattr(urgent, "get_bot", lambda: None)
    walk()
    assert status(pid) == "media" and world["uploads"] == []
    monkeypatch.setattr(urgent, "get_bot", lambda: world["bot"])
    walk()
    assert status(pid) == "ready"


# --- three hours --------------------------------------------------------------------------

def test_old_news_is_not_queued(world):
    assert status(queued(KAZAN, minutes_ago=URGENT_MAX_AGE_HOURS * 60 + 1)) is None   # a source posted it long ago


def test_old_news_expires_wherever_it_waits(world, now):
    limit = URGENT_MAX_AGE_HOURS * 60
    waiting = queued(KAZAN, minutes_ago=limit - 3)
    shown = queued(CHEL, minutes_ago=limit - 5)
    db.set_ai_model(shown, "m")                               # the pool has checked it: no model needed
    world["down"] = True
    walk()
    assert (status(waiting), status(shown)) == ("check", "ready")
    now.at(6)                                                 # the news is now older than 3 hours
    assert db.next_urgent() is None and db.urgent_queue_counts() == {}      # hidden even before the pass
    walk()
    assert (status(waiting), status(shown)) == ("expired", "expired")
    assert world["calls"] == [waiting]                        # the model is not asked again


def test_a_deleted_post_takes_its_urgent_row_with_it(world):
    pid = queued(KAZAN)
    conn = sqlite3.connect(db.db_path)
    conn.execute("DELETE FROM posts WHERE id = ?", (pid,))   # the cleanup of old posts
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM urgent_posts").fetchone()[0] == 0
    conn.close()


# --- the hourly notice ------------------------------------------------------------------

def test_notice_once_an_hour_with_the_new_ones_only(world, now):
    queued(KAZAN)
    queued(CHEL)
    queued(CHEL)
    for _ in range(2):
        walk()
    bot = world["bot"]
    now.at(1)
    asyncio.run(urgent.send_urgent_notices())
    [(_, user, text, attachments, mid, notify)] = notices(bot)
    assert (user, text, notify) == (ADMIN, "Новых срочных: 3 в 2 городах", True)
    assert attachments[0]["payload"]["buttons"] == [[{"type": "callback", "text": "Открыть срочные",
                                                      "payload": "urg_open"}]]
    now.at(60)
    asyncio.run(urgent.send_urgent_notices())
    assert len(notices(bot)) == 1                              # nothing new: no push
    queued(YAR)
    walk()                                                    # shown at 60
    now.at(120)
    asyncio.run(urgent.send_urgent_notices())
    assert notices(bot)[-1][2] == "Новых срочных: 1 в 1 городе"
    assert ("delete", mid) in bot.calls                        # one notice at a time


def test_an_admin_who_turned_notices_off_gets_none(world, now):
    queued(KAZAN)
    walk()
    now.at(1)
    db.set_urgent_notify(ADMIN, False)
    asyncio.run(urgent.send_urgent_notices())
    assert notices(world["bot"]) == []


def test_the_first_notice_counts_the_last_hour(world, now):
    queued(KAZAN)
    walk()                                                    # shown at 0
    now.at(61)
    queued(CHEL)
    walk()                                                    # shown at 61
    now.at(62)
    asyncio.run(urgent.send_urgent_notices())
    assert notices(world["bot"])[0][2] == "Новых срочных: 1 в 1 городе"


def test_an_empty_queue_removes_the_notice(world, now):
    pid = queued(KAZAN)
    walk()
    now.at(1)
    asyncio.run(urgent.send_urgent_notices())
    mid = notices(world["bot"])[0][4]
    walk()
    assert ("delete", mid) not in world["bot"].calls           # still something to look at
    assert db.skip_urgent(pid, ADMIN)
    walk()
    assert ("delete", mid) in world["bot"].calls
    assert db.get_bot_message(urgent.notice_key(ADMIN)) is None


def test_a_failing_notice_does_not_stop_the_others(world, now, monkeypatch, caplog):
    queued(KAZAN)
    walk()
    now.at(1)
    monkeypatch.setattr(urgent, "ADMIN_IDS", [7, ADMIN])
    real = world["bot"].send_message_to_user

    async def blocked_for_7(user_id, text, attachments=None, notify=True):
        if user_id == 7:
            raise RuntimeError("[403] chat.denied")
        return await real(user_id, text, attachments, notify)
    monkeypatch.setattr(world["bot"], "send_message_to_user", blocked_for_7)
    asyncio.run(urgent.send_urgent_notices())
    assert [c[1] for c in notices(world["bot"])] == [ADMIN]
    assert "уведомление админу 7 не ушло" in caplog.text
    assert db.urgent_admin(7)["last_notice_at"] is None       # tried again next hour


def test_a_post_shown_in_the_second_of_the_notice_comes_in_the_next_one(world, now):
    """Time in the database is to the second: the notice counts up to the
    second before it, so a post shown right after the count is not lost."""
    queued(KAZAN)
    walk()                                                    # shown at 0
    asyncio.run(urgent.send_urgent_notices())                 # in the same second
    assert notices(world["bot"]) == []
    now.at(60)
    asyncio.run(urgent.send_urgent_notices())
    queued(CHEL)
    walk()
    now.at(120)
    asyncio.run(urgent.send_urgent_notices())
    assert [n[2] for n in notices(world["bot"])] == ["Новых срочных: 1 в 1 городе"] * 2   # each one once


@pytest.mark.parametrize("cities, word", [(1, "городе"), (2, "городах"), (5, "городах"), (11, "городах"),
                                          (21, "городе"), (28, "городах")])
def test_notice_text(cities, word):
    assert urgent.notice_text(4, cities) == f"Новых срочных: 4 в {cities} {word}"


# --- the worker and its log line ----------------------------------------------------------

def test_worker_survives_errors_and_pauses_between_passes(monkeypatch):
    results = iter([RuntimeError("db locked"), None, None])
    sleeps = []

    async def fake_pass():
        result = next(results)
        if isinstance(result, Exception):
            raise result

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(urgent, "urgent_pass", fake_pass)
    monkeypatch.setattr(urgent.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(urgent.urgent_worker())
    assert sleeps == [urgent.URGENT_IDLE_SECONDS] * 3


def test_urgent_line(world, now):
    queued(KAZAN, minutes_ago=2)                              # ready, 120 s old when shown
    queued(CHEL, text="ДТП, реклама", minutes_ago=4)         # rejected
    queued(YAR, media=[PHOTO])                                # media retry
    world["broken"].add(PHOTO)
    stale = queued(KAZAN, minutes_ago=URGENT_MAX_AGE_HOURS * 60 - 1)
    walk()                                                    # Kazan's turn went to the newer one
    now.at(2)
    walk()                                                    # the stale one expires
    queued(CHEL)                                              # waits for the model
    assert status(stale) == "expired"
    line = urgent.urgent_line()
    assert line == ("[URGENT] queued=5 checked=3 model=3 rejected=1 ready=1 media_retry=1 no_media=0 "
                    "media_conflict=0 expired=1 noverdict=0 unchecked=0 notices=0 now: check=1 media=1 ready=1 "
                    "cities=4 age=120s/120s")
    assert urgent.urgent_line().startswith("[URGENT] queued=0 checked=0")


# --- the database of 03.11 ------------------------------------------------------------------

def test_the_old_urgent_fields_move_to_their_own_table(tmp_path):
    """Before 04.11 the state lived in posts (is_urgent, urgent_status,
    urgent_word) and the hourly visits in urgent_city_rounds."""
    path = tmp_path / "news.db"
    Database(str(path))
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE urgent_posts")
    for column, default in (("is_urgent", "'0'"), ("urgent_status", "''"), ("urgent_word", "''")):
        conn.execute(f"ALTER TABLE posts ADD COLUMN {column} TEXT DEFAULT {default}")
    conn.execute("CREATE TABLE urgent_city_rounds (folder_id INTEGER PRIMARY KEY, last_round_at TIMESTAMP, "
                 "outcome TEXT, attempts INTEGER)")
    when = datetime(2026, 11, 3, 10, 0)
    rows = [("a", "pending", "0", None), ("b", "new", "1", None), ("c", "publishing", "1", None),
            ("d", "publishing", "1", 1), ("e", "skipped", "1", None), ("f", "limited", "0", None), ("g", "", "0", None)]
    for key, state, is_urgent, posted in rows:
        conn.execute("INSERT INTO posts (post_id, source, title, text, folder_id, parsed_at, published_at, "
                     "is_urgent, urgent_status, urgent_word, is_posted) "
                     "VALUES (?, 'vk', 't', ?, 1, ?, ?, ?, ?, 'пожар', ?)",
                     (key, f"Пожар {key}", when, when - timedelta(minutes=5), is_urgent, state, posted or 0))
    conn.commit()
    conn.close()

    Database._migrated_paths.discard(str(path.resolve()))
    again = Database(str(path))                               # the bot starts with the new code

    conn = sqlite3.connect(path)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
    assert not columns & {"is_urgent", "urgent_status", "urgent_word"}
    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'urgent_city_rounds'").fetchone() is None
    moved = dict(conn.execute("SELECT p.post_id, u.status FROM urgent_posts u JOIN posts p ON p.id = u.post_id"))
    assert moved == {"a": "check", "b": "ready", "c": "ready", "d": "published"}
    assert conn.execute("SELECT DISTINCT word, news_at FROM urgent_posts").fetchall() == [
        ("пожар", "2026-11-03 09:55:00")]
    conn.close()
    assert again.urgent_modes() == {}                         # every city starts off (the owner, 04.11)
