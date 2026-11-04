"""The AI pool is refilled fairly, and the plan does not hold the model (#23).

05.10: the background refill walked the cities in order and gave each up to
"missing x 3" checks at once. Kazan, where 81% of posts are rejected, kept the
model for hours and Yaroslavl, last in the list, got no check at all. Now each
round gives every city with a short pool at most POOL_BATCH checks and the next
round starts after the last city served; the plan checks posts only until its
slots are filled; one [AI_POOL] line an hour shows every city's pool.

The model is faked (there is none in CI); the database and the code are real.
"""
import asyncio
import sqlite3
import sys
import types

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import db  # noqa: E402
from scheduler import autopilot_jobs as aj  # noqa: E402
from utils import ai_filter as af  # noqa: E402
from filter_fixtures import settings as S  # noqa: E402

HARD, EASY, OTHER = 1, 4, 3          # folder ids with the AI filter on


@pytest.fixture
def model(monkeypatch):
    """The model: rejects every post of the HARD city, passes the rest.
    Records each call as (folder_id, source, background)."""
    state = {"calls": [], "down": False}

    async def fake_classify(text, *, settings, source="", post_id=None, background=False):
        folder_id = settings.folder_id
        state["calls"].append((folder_id, source, background))
        if state["down"]:
            return {"passed": True, "reason": ""}                # fail open, no verdict
        if folder_id == HARD:
            return {"passed": False, "reason": "чужой регион: тест", "model": "m", "says": ("region",)}
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}

    monkeypatch.setattr(aj, "classify_post", fake_classify)
    monkeypatch.setattr(aj, "_pool_cursor", None)
    monkeypatch.setattr(aj, "_pool_hour", {})
    monkeypatch.setattr(aj, "_hungry", {})
    return state


def city(folder_id, name, posts, per_day=2, approved=0):
    conn = sqlite3.connect(db.db_path)
    conn.execute("INSERT OR IGNORE INTO folders (id, name) VALUES (?, ?)", (folder_id, name))
    conn.commit()
    conn.close()
    db.save_autopilot_settings(folder_id, is_enabled=1, posts_per_day=per_day, slots=["10:00"])
    for i in range(posts):
        db.add_post(post_id=f"vk_-{folder_id}_{i}", source="vk", title="t",
                    text=f"Новость {folder_id} номер {i} про жизнь города — подробности о том, что произошло сегодня в городе", url="u", author="a",
                    folder_id=folder_id)
    for i in range(approved):
        key = f"vk_-{folder_id}_ok{i}"
        db.add_post(post_id=key, source="vk", title="t", text=f"Готовая {folder_id} {i} новость — подробности о том, что произошло сегодня в городе",
                    url="u", author="a", folder_id=folder_id)
        db.set_ai_model(db.get_post_by_source_id(key)["id"], "m")


def folders_of(calls):
    return [c[0] for c in calls]


# --- fair refill ------------------------------------------------------------------------

def test_hard_city_does_not_starve_the_last_one(model):
    city(HARD, "Великий Новгород", posts=20)
    city(OTHER, "Красноярск", posts=5)
    city(EASY, "Челябинск", posts=5)
    asyncio.run(aj.refill_round())
    assert folders_of(model["calls"]) == [HARD] * 3 + [OTHER] * 3 + [EASY] * 3
    assert aj._pool_cursor == EASY                # the next round starts after it


def test_every_check_is_background_autopilot(model):
    city(EASY, "Челябинск", posts=2)
    asyncio.run(aj.refill_round())
    assert set(model["calls"]) == {(EASY, "автопилот", True)}
    assert af._priority_for("автопилот", True) > af._priority_for("замена", False)


def test_next_round_starts_after_the_last_city_served(model):
    city(HARD, "Великий Новгород", posts=20)
    city(OTHER, "Красноярск", posts=20)
    city(EASY, "Челябинск", posts=20)
    aj._pool_cursor = OTHER                       # e.g. the last round stopped after it
    asyncio.run(aj.refill_round())
    assert folders_of(model["calls"]) == [EASY] * 3 + [HARD] * 3 + [OTHER] * 3
    assert aj._pool_cursor == OTHER


def test_full_pool_is_left_alone(model):
    city(EASY, "Челябинск", posts=5, per_day=1, approved=2)      # target 1 * 2 = 2, has 2
    assert asyncio.run(aj.refill_round()) == 0
    assert model["calls"] == []


def test_refill_stops_when_the_pool_is_full(model):
    city(EASY, "Челябинск", posts=10, per_day=2)                 # target 2 * 2 = 4
    asyncio.run(aj.refill_round())
    asyncio.run(aj.refill_round())
    assert len(model["calls"]) == 4 and db.get_ai_pool_count(EASY) == 4


def test_verdicts_are_saved(model):
    city(HARD, "Великий Новгород", posts=1)
    city(EASY, "Челябинск", posts=1)
    assert asyncio.run(aj.refill_round()) == 2
    hard = db.get_post_by_source_id(f"vk_-{HARD}_0")
    easy = db.get_post_by_source_id(f"vk_-{EASY}_0")
    assert hard["ai_model"] == "m" and hard["ai_reject_reason"] == "чужой регион: тест"
    assert easy["ai_model"] == "m" and not easy["ai_reject_reason"]


def test_model_down_leaves_posts_unchecked(model):
    model["down"] = True
    city(EASY, "Челябинск", posts=2)
    assert asyncio.run(aj.refill_round()) == 0
    assert db.count_unclassified_posts_for_autopilot(EASY) == 2


# --- the worker -----------------------------------------------------------------------------

def test_worker_waits_when_there_is_no_work_and_survives_errors(monkeypatch):
    rounds = iter([RuntimeError("db locked"), 0, 2, 0])
    sleeps, ran = [], []

    async def fake_round():
        ran.append(1)
        result = next(rounds)
        if isinstance(result, Exception):
            raise result
        return result

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(aj, "refill_round", fake_round)
    monkeypatch.setattr(aj.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(aj.ai_pool_worker())
    # error -> wait, nothing to do -> wait, work done -> next round at once, nothing -> wait
    assert sleeps == [aj.POOL_IDLE_SECONDS] * 3
    assert len(ran) == 4                          # no wait between "2" and the next round


# --- the plan checks only what it needs -----------------------------------------------------

def test_plan_stops_checking_when_the_slots_are_filled(model):
    city(EASY, "Челябинск", posts=10, per_day=2)
    selected = asyncio.run(aj._build_plan(EASY, 2, ["10:00", "12:00"], "Челябинск", 2, "2026-10-05"))
    assert len(selected) == 2
    assert len(model["calls"]) == 2                 # not the whole reserve (6 before)


def test_plan_takes_checked_posts_without_the_model(model):
    city(EASY, "Челябинск", posts=0, per_day=2, approved=2)
    selected = asyncio.run(aj._build_plan(EASY, 2, ["10:00", "12:00"], "Челябинск", 2, "2026-10-05"))
    assert len(selected) == 2 and model["calls"] == []


# --- the hourly line --------------------------------------------------------------------------

def test_pool_line(model, monkeypatch):
    city(HARD, "Великий Новгород", posts=5)
    city(EASY, "Челябинск", posts=5, approved=1)
    asyncio.run(aj.refill_round())
    monkeypatch.setattr(af, "_latency", {"count": 6, "seconds": 144.0})
    line = aj.ai_pool_line()
    assert line == ("[AI_POOL] 1 Великий Новгород 0/4 +3 rej=3 wait=2; "
                    "4 Челябинск 4/4 +3 rej=0 wait=2; avg=24s/6; api=0 fallback=0 cost=0.00RUB")
    assert aj._pool_hour == {} and af._latency == {"count": 0, "seconds": 0.0}     # the hour starts over


def test_pool_line_shows_which_model_answered_and_the_cost(monkeypatch):
    monkeypatch.setattr(af, "_models", {"api": 40, "fallback": 2, "cost_rub": 1.976, "api_seconds": 126.0})
    assert aj.ai_pool_line().endswith("; api=40 api_avg=3.1s fallback=2 cost=1.98RUB")   # 126 s / 40
    assert af._models == {"api": 0, "fallback": 0, "cost_rub": 0.0, "api_seconds": 0.0}


def test_pool_line_without_api_answers_has_no_average(monkeypatch):
    monkeypatch.setattr(af, "_models", {"api": 0, "fallback": 3, "cost_rub": 0.0, "api_seconds": 0.0})
    assert aj.ai_pool_line().endswith("; api=0 fallback=3 cost=0.00RUB")


def test_model_checks_are_timed_for_the_line(monkeypatch):
    """The real classify_post counts every model answer for avg= in [AI_POOL]."""
    async def fake_enqueue(prompt, schema, source, background, use_api):
        return {"ad_reason": "-", "is_ad": False, "region_reason": "-", "is_wrong_region": False}, af.MODEL
    monkeypatch.setattr(af, "_enqueue", fake_enqueue)
    monkeypatch.setattr(af, "_latency", {"count": 0, "seconds": 0.0})
    asyncio.run(af.classify_post("Пост", settings=S(4)))
    asyncio.run(af.classify_post("Пост", settings=S(4)))
    count, seconds = af.take_latency()
    assert count == 2 and seconds >= 0
    assert af.take_latency() == (0, 0.0)
