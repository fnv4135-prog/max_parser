"""Urgent posts: a queue, checked city by city at most once an hour (#23).

05.10: every new post with an urgent word was checked by the AI filter inside
the VK and Telegram cycles, and the cycle waited for the answer (94 checks
waited 62 minutes, the Telegram cycle took 60 minutes). Since #78 a cycle only
queues the post. 06.10: the queue then took ~60 model checks an hour, almost
half the model's time, for a screen hardly used yet. Now urgent_worker walks
the cities, not the posts:
  - a city is visited at most once an hour, only if new urgent posts came
    after the last visit; the city waiting longest goes first;
  - a visit takes the newest post; rejected - the next one; at most
    URGENT_ATTEMPTS model checks; found - the city is done;
  - the other new posts of the city are dropped by the limit;
  - no answer from the model is no decision: the post stays queued, the visit
    does not count (the city goes first next time), the walk stops;
  - visits are stored in the database, a restart does not reset them;
  - only cities with the AI filter.

The model and MAX are faked; the database and the code are real.
"""
import asyncio
import sqlite3
import sys
import types
from datetime import timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import db  # noqa: E402
from scheduler import jobs  # noqa: E402
from utils import ai_filter as af  # noqa: E402
from utils import clock  # noqa: E402
from test_vk_video import _vk_source, parse_job  # noqa: E402,F401  (fixture, taken by name below)

KAZAN, CHEL, YAR, NO_FILTER = 8, 4, 26, 2          # 2 has no AI filter
ADMIN = 111


class NoticeBot:
    def __init__(self):
        self.sent = []

    async def send_message_to_user(self, user_id, text, notify=False):
        self.sent.append((user_id, text))
        return {"message": {"body": {"mid": f"m{len(self.sent)}"}}}

    async def edit_message(self, message_id, text):
        self.sent.append((message_id, text))


@pytest.fixture
def model(monkeypatch):
    """The model: rejects a text with "реклама", passes the rest; "down" -
    no verdict. Records each checked post id."""
    state = {"calls": [], "down": False}

    async def fake_classify(text, *, folder_id, city="", source="", post_id=None, background=False):
        state["calls"].append(post_id)
        assert source == "срочные" and not background
        if state["down"]:
            return {"passed": True, "reason": ""}                    # fail open: no "model"
        if "реклама" in text:
            return {"passed": False, "reason": "реклама: тест", "model": "m"}
        return {"passed": True, "reason": "ок", "model": "m"}

    bot = NoticeBot()
    monkeypatch.setattr(af, "classify_post", fake_classify)
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    monkeypatch.setattr(jobs, "ADMIN_IDS", [ADMIN])
    monkeypatch.setattr(jobs, "_urgent_hour", {})
    state["bot"] = bot
    db.add_urgent_word("дтп")
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT OR IGNORE INTO folders (id, name) VALUES (?, ?)",
                     [(KAZAN, "Казань"), (CHEL, "Челябинск"), (YAR, "Ярославль"), (NO_FILTER, "Без фильтра")])
    conn.commit()
    conn.close()
    return state


_seq = iter(range(1, 10_000))


def queued(folder_id, text="ДТП на перекрёстке Ленина и Мира", minutes_ago=0):
    """A post the cycle has just saved and queued, as the cycle does."""
    key = f"vk_-{folder_id}_{next(_seq)}"
    db.add_post(post_id=key, source="vk", title="t", text=text, url="u", author="a", folder_id=folder_id)
    post = db.get_post_by_source_id(key)
    set_parsed(post["id"], minutes_ago)
    jobs.queue_urgent(key, text)
    return post["id"]


def set_parsed(post_id, minutes_ago):
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET parsed_at=? WHERE id=?",
                 (clock.to_db(clock.utc_now() - timedelta(minutes=minutes_ago)), post_id))
    conn.commit()
    conn.close()


def visited(folder_id, minutes_ago, outcome="found"):
    """The city was visited that long ago."""
    db.save_urgent_round(folder_id, clock.to_db(clock.utc_now() - timedelta(minutes=minutes_ago)), outcome, 1)


def status(post_id):
    return db.get_post_by_id(post_id)["urgent_status"]


def last_round(folder_id):
    conn = sqlite3.connect(db.db_path)
    row = conn.execute("SELECT outcome, attempts FROM urgent_city_rounds WHERE folder_id=?", (folder_id,)).fetchone()
    conn.close()
    return row


def walk():
    asyncio.run(jobs.urgent_pass())


# --- the cycle only queues ---------------------------------------------------------------

def test_queueing_does_not_call_the_model(model):
    pid = queued(KAZAN)
    post = db.get_post_by_id(pid)
    assert (post["urgent_status"], int(post["is_urgent"]), post["urgent_word"]) == ("pending", 0, "дтп")
    assert model["calls"] == [] and db.get_urgent_count() == 0


def test_only_cities_with_the_ai_filter_are_queued(model):
    assert status(queued(NO_FILTER)) == ""
    assert status(queued(KAZAN, text="Открыли новый сквер")) == ""


def test_vk_cycle_queues_without_waiting_for_the_model(request, monkeypatch):
    parse_job_module, _ = request.getfixturevalue("parse_job")

    async def no_model(*args, **kwargs):
        raise AssertionError("the cycle must not wait for the model")

    monkeypatch.setenv("VK_VIDEO_FOLDERS", "")
    monkeypatch.setattr(af, "classify_post", no_model)
    db.add_urgent_word("пожар")
    _vk_source(CHEL)
    asyncio.run(parse_job_module.parse_vk_and_save())
    post = db.get_post_by_source_id("vk_-1_10")              # "Пожар на улице Ленина"
    assert (post["urgent_status"], post["urgent_word"]) == ("pending", "пожар")


# --- one visit ---------------------------------------------------------------------------

def test_newest_post_is_urgent_and_the_rest_are_limited(model):
    old = queued(KAZAN, minutes_ago=20)
    fresh = queued(KAZAN, minutes_ago=1)
    walk()
    assert model["calls"] == [fresh]
    assert (status(fresh), status(old)) == ("new", "limited")
    assert db.get_post_by_id(fresh)["ai_model"] == "m"              # the pool gets the verdict too
    assert model["bot"].sent == [(ADMIN, "Срочных новостей: <b>1</b>\n\nНажмите кнопку Срочные в меню")]
    assert last_round(KAZAN) == ("found", 1)


def test_rejected_then_the_next_one(model):
    ok = queued(KAZAN, minutes_ago=5)
    ad = queued(KAZAN, text="ДТП? Нет, реклама автосервиса", minutes_ago=1)
    walk()
    assert model["calls"] == [ad, ok]
    assert (status(ad), status(ok)) == ("rejected", "new")
    assert db.get_post_by_id(ad)["ai_reject_reason"] == "реклама: тест"
    assert last_round(KAZAN) == ("found", 2)


def test_two_rejections_end_the_visit(model):
    ok = queued(KAZAN, minutes_ago=10)
    ad2 = queued(KAZAN, text="ДТП, реклама", minutes_ago=5)
    ad1 = queued(KAZAN, text="ДТП, снова реклама", minutes_ago=1)
    walk()
    assert model["calls"] == [ad1, ad2]                             # never a third check
    assert status(ok) == "limited" and model["bot"].sent == []
    assert last_round(KAZAN) == ("exhausted", 2)


def test_pool_verdict_is_free_and_costs_no_attempt(model):
    ok = queued(KAZAN, minutes_ago=10)
    ad = queued(KAZAN, text="ДТП, реклама", minutes_ago=5)
    pool_rejected = queued(KAZAN, minutes_ago=1)
    db.set_ai_model(pool_rejected, "m")
    db.set_ai_reject_reason(pool_rejected, "чужой регион: тест")
    walk()
    assert model["calls"] == [ad, ok]                               # 2 model checks after a free one
    assert (status(pool_rejected), status(ok)) == ("rejected", "new")


def test_all_candidates_rejected_by_the_pool_is_an_empty_visit(model):
    pid = queued(KAZAN)
    db.set_ai_model(pid, "m")
    db.set_ai_reject_reason(pid, "реклама: тест")
    walk()
    assert model["calls"] == [] and last_round(KAZAN) == ("empty", 0)


def test_post_published_while_waiting_is_left_alone(model):
    pid = queued(KAZAN)
    db.mark_as_posted(pid)
    walk()
    assert model["calls"] == [] and last_round(KAZAN) is None


# --- once an hour, in order --------------------------------------------------------------

def test_city_waits_an_hour_after_a_visit(model):
    visited(KAZAN, minutes_ago=30)
    pid = queued(KAZAN)
    walk()
    assert model["calls"] == [] and status(pid) == "pending"
    assert jobs.urgent_line().endswith("pending=1 waiting=1 age=-")
    visited(KAZAN, minutes_ago=61)
    walk()
    assert model["calls"] == [pid] and status(pid) == "new"


def test_city_without_new_posts_is_not_visited(model):
    queued(KAZAN)
    walk()
    visited(KAZAN, minutes_ago=61)                                  # the hour has passed
    walk()                                                          # but nothing new came
    assert len(model["calls"]) == 1 and last_round(KAZAN) == ("found", 1)


def test_post_saved_during_a_visit_is_new(model):
    """Saved after the visit took its candidates, in the same second: not lost."""
    queued(KAZAN)
    walk()
    pid = queued(KAZAN)
    visited(KAZAN, minutes_ago=61)
    walk()
    assert status(pid) == "new"


def test_city_never_visited_is_checked_at_once(model):
    pid = queued(YAR)
    walk()
    assert model["calls"] == [pid]


def test_city_waiting_longest_goes_first(model):
    visited(CHEL, minutes_ago=70)
    visited(KAZAN, minutes_ago=200)
    chel = queued(CHEL)
    kazan = queued(KAZAN)
    yar = queued(YAR)
    walk()
    assert model["calls"] == [yar, kazan, chel]                     # never, 200 min, 70 min


def test_visits_survive_a_restart(model):
    queued(KAZAN)
    walk()
    jobs._urgent_hour.clear()                                       # the process is gone
    pid = queued(KAZAN)
    walk()
    assert status(pid) == "pending"                                 # the hour is still running


# --- the model does not answer -----------------------------------------------------------

def test_no_answer_is_no_decision_and_the_city_goes_first_next_time(model):
    visited(CHEL, minutes_ago=70)
    kazan = queued(KAZAN)                                           # never visited: first
    chel = queued(CHEL)
    model["down"] = True
    walk()
    assert model["calls"] == [kazan]                                # the walk stops
    assert (status(kazan), status(chel)) == ("pending", "pending")
    assert last_round(KAZAN) is None and int(db.get_post_by_id(kazan)["is_urgent"]) == 0
    model["down"] = False
    walk()
    assert model["calls"] == [kazan, kazan, chel]
    assert (status(kazan), status(chel)) == ("new", "new")


# --- safety net and the loop -------------------------------------------------------------

def test_old_post_expires_without_a_check(model):
    pid = queued(KAZAN, minutes_ago=jobs.URGENT_MAX_AGE_HOURS * 60 + 5)
    walk()
    assert status(pid) == "expired" and model["calls"] == []


def test_city_without_the_filter_queued_before_is_not_checked(model):
    pid = queued(KAZAN)
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET folder_id=? WHERE id=?", (NO_FILTER, pid))   # as queued by #78
    conn.commit()
    conn.close()
    walk()
    assert model["calls"] == [] and status(pid) == "pending"


def test_worker_survives_errors_and_pauses_between_walks(monkeypatch):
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

    monkeypatch.setattr(jobs, "urgent_pass", fake_pass)
    monkeypatch.setattr(jobs.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(jobs.urgent_worker())
    assert sleeps == [jobs.URGENT_IDLE_SECONDS] * 3


def test_urgent_line(model):
    queued(KAZAN, minutes_ago=3)                                    # found
    queued(CHEL, text="ДТП, реклама", minutes_ago=4)
    queued(CHEL, text="ДТП, реклама опять", minutes_ago=2)          # exhausted
    queued(CHEL, minutes_ago=6)                                     # limited
    walk()
    queued(KAZAN)                                                   # waits its hour
    line = jobs.urgent_line()
    assert line.startswith("[URGENT] rounds=2 found=1 exhausted=1 empty=0 rejected=2 limited=1 model=3 "
                           "noverdict=0 expired=0 pending=1 waiting=1 age=")
    assert jobs._urgent_hour == {}
