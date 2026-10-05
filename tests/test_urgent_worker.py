"""Parsing cycles do not wait for the model on urgent posts (#23).

05.10: every new post with an urgent word was checked by the AI filter inside
the VK and Telegram cycles, and the cycle waited for the answer. In the morning
the model is busy: 94 such checks waited 62 minutes in total, and the Telegram
cycle took 60 minutes instead of 20. Now a cycle only queues the post in the
database (urgent_status='pending'); urgent_worker checks the queue one post at
a time, newest first, and notifies the admins. The queue lives in the database,
so a restart does not lose it. A verdict is saved for the replacement pool too,
and a post the pool already checked is not sent to the model again.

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

AI_CITY, PLAIN_CITY = 4, 2          # folder 4 has the AI filter, folder 2 does not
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
    no verdict (fail open). Records each checked post id."""
    state = {"calls": [], "down": False}

    async def fake_classify(text, *, folder_id, city="", source="", post_id=None, background=False):
        state["calls"].append(post_id)
        assert source == "срочные" and not background
        if state["down"]:
            return {"passed": True, "reason": ""}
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
                     [(AI_CITY, "Челябинск"), (PLAIN_CITY, "Без фильтра")])
    conn.commit()
    conn.close()
    return state


def new_post(key, text="ДТП на перекрёстке Ленина и Мира", folder_id=AI_CITY, minutes_ago=0):
    """A post the cycle has just saved, then queued as the cycle does."""
    db.add_post(post_id=key, source="vk", title="t", text=text, url="u", author="a", folder_id=folder_id)
    post = db.get_post_by_source_id(key)
    parsed = clock.to_db(clock.utc_now() - timedelta(minutes=minutes_ago))
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET parsed_at=? WHERE id=?", (parsed, post["id"]))
    conn.commit()
    conn.close()
    jobs.queue_urgent(key, text)
    return post["id"]


def row(post_id):
    return db.get_post_by_id(post_id)


def check():
    return asyncio.run(jobs.check_next_urgent())


# --- the cycle only queues ---------------------------------------------------------------

def test_queueing_does_not_call_the_model(model):
    pid = new_post("vk_-1_1")
    post = row(pid)
    assert (post["urgent_status"], int(post["is_urgent"]), post["urgent_word"]) == ("pending", 0, "дтп")
    assert model["calls"] == [] and db.count_urgent_checks() == 1
    assert db.get_urgent_count() == 0                      # not shown as urgent before the check


def test_post_without_urgent_word_is_not_queued(model):
    pid = new_post("vk_-1_1", text="Открыли новый сквер")
    assert row(pid)["urgent_status"] == "" and db.count_urgent_checks() == 0


def test_vk_cycle_queues_without_waiting_for_the_model(request, monkeypatch):
    parse_job_module, _ = request.getfixturevalue("parse_job")

    async def no_model(*args, **kwargs):
        raise AssertionError("the cycle must not wait for the model")

    monkeypatch.setenv("VK_VIDEO_FOLDERS", "")
    monkeypatch.setattr(af, "classify_post", no_model)
    db.add_urgent_word("пожар")
    _vk_source(AI_CITY)
    asyncio.run(parse_job_module.parse_vk_and_save())
    post = db.get_post_by_source_id("vk_-1_10")              # "Пожар на улице Ленина"
    assert (post["urgent_status"], post["urgent_word"]) == ("pending", "пожар")


# --- the worker -------------------------------------------------------------------------

def test_passed_post_becomes_urgent_and_admins_are_notified(model):
    pid = new_post("vk_-1_1")
    assert check() is True
    post = row(pid)
    assert (int(post["is_urgent"]), post["urgent_status"], post["ai_model"]) == (1, "new", "m")
    assert db.get_urgent_count() == 1
    assert model["bot"].sent == [(ADMIN, "Срочных новостей: <b>1</b>\n\nНажмите кнопку Срочные в меню")]
    assert check() is False                                # the queue is empty


def test_rejected_post_is_not_urgent_and_nobody_is_bothered(model):
    pid = new_post("vk_-1_1", text="ДТП? Нет, реклама автосервиса")
    check()
    post = row(pid)
    assert (int(post["is_urgent"]), post["urgent_status"]) == (0, "rejected")
    assert (post["ai_model"], post["ai_reject_reason"]) == ("m", "реклама: тест")
    assert model["bot"].sent == [] and db.get_urgent_count() == 0


def test_newest_first(model):
    old = new_post("vk_-1_1", minutes_ago=30)
    fresh = new_post("vk_-1_2", minutes_ago=1)
    check()
    assert model["calls"] == [fresh]
    check()
    assert model["calls"] == [fresh, old]


def test_post_checked_by_the_pool_is_not_sent_to_the_model_again(model):
    ok = new_post("vk_-1_1")
    bad = new_post("vk_-1_2")
    db.set_ai_model(ok, "m")
    db.set_ai_model(bad, "m")
    db.set_ai_reject_reason(bad, "чужой регион: тест")
    check()
    check()
    assert model["calls"] == []
    assert row(ok)["urgent_status"] == "new" and row(bad)["urgent_status"] == "rejected"


def test_city_without_ai_filter_is_urgent_without_the_model(model):
    pid = new_post("vk_-2_1", folder_id=PLAIN_CITY)
    check()
    assert model["calls"] == [] and row(pid)["urgent_status"] == "new"


def test_model_down_post_is_urgent_as_before(model):
    model["down"] = True
    pid = new_post("vk_-1_1")
    check()
    post = row(pid)
    assert post["urgent_status"] == "new" and post["ai_model"] is None   # the pool will check it later


def test_post_published_while_waiting_is_left_alone(model):
    pid = new_post("vk_-1_1")
    db.mark_as_posted(pid)
    assert check() is False and model["calls"] == []
    assert db.count_urgent_checks() == 0


def test_old_post_expires_without_a_check(model):
    pid = new_post("vk_-1_1", minutes_ago=jobs.URGENT_MAX_AGE_HOURS * 60 + 5)
    assert check() is False
    assert row(pid)["urgent_status"] == "expired" and model["calls"] == []
    assert jobs._urgent_hour["expired"] == 1


def test_queue_survives_a_restart(model):
    """The queue is a column in the database: a new process finds it."""
    pid = new_post("vk_-1_1")
    jobs._urgent_hour.clear()                              # memory is gone
    assert db.next_urgent_check()["id"] == pid


# --- the loop and the hourly line --------------------------------------------------------

def test_worker_waits_only_when_idle_and_survives_errors(monkeypatch):
    results = iter([RuntimeError("db locked"), True, True, False])
    sleeps, ran = [], []

    async def fake_check():
        ran.append(1)
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(jobs, "check_next_urgent", fake_check)
    monkeypatch.setattr(jobs.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(jobs.urgent_worker())
    # error -> wait, checked -> next at once (twice), empty -> wait
    assert sleeps == [jobs.URGENT_IDLE_SECONDS] * 2
    assert len(ran) == 4


def test_urgent_line(model):
    pool_checked = new_post("vk_-1_1", minutes_ago=4)
    db.set_ai_model(pool_checked, "m")
    new_post("vk_-1_2", text="ДТП, реклама", minutes_ago=2)
    new_post("vk_-1_3", minutes_ago=1)
    check()
    check()
    line = jobs.urgent_line()
    assert line.startswith("[URGENT] urgent=1 rejected=1 model=2 expired=0 pending=1 age=")
    assert jobs._urgent_hour == {}
    assert jobs.urgent_line() == "[URGENT] urgent=0 rejected=0 model=0 expired=0 pending=1 age=-"
