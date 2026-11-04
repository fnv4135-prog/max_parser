"""The "Заменить" pool is fresh and refilled where it is used (13.10).

The pool counted any approved post, and an unposted post lives up to 7 days:
in quiet cities the pool was "full" of posts from the day before and earlier
(Ryazan 13.10: 23 of 31 older than a day), the refill stood still, and
"Заменить" gave a random one of them - a road accident two days old, so the
admin pressed again. Now:
- the pool, the refill and "Заменить" take only news of the last
  POOL_FRESH_HOURS hours (publication time, or collection time without it);
- "Заменить" gives the newest checked post, and the newest unchecked one is
  checked on the spot when the checked ones run out;
- a city where "Заменить" is pressed is refilled before the round
  (the round takes about an hour on the local model).

The model is faked; the database, the refill and the bot dispatcher are real.
"""
import asyncio
import sqlite3
import sys
import types
from datetime import UTC, datetime, timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import POOL_FRESH_HOURS, db  # noqa: E402
from fakes import Admin, FakeBot  # noqa: E402
from scheduler import autopilot_jobs as aj  # noqa: E402
from utils import ai_filter as af  # noqa: E402

KRASNOYARSK, CHELYABINSK, NO_FILTER = 3, 4, 17     # 17 has no AI filter


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
def model(monkeypatch):
    """Passes every post, rejects every post of the cities in "reject".
    Records (folder_id, post_id, source) of each call."""
    state = {"calls": [], "down": False, "reject": set()}

    async def fake_classify(text, *, settings, source="", post_id=None, background=False):
        folder_id = settings.folder_id
        state["calls"].append((folder_id, post_id, source))
        if state["down"]:
            return {"passed": True, "reason": ""}                 # fail open, no verdict
        if folder_id in state["reject"]:
            return {"passed": False, "reason": "реклама: тест", "model": "m", "says": ("ad",)}
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}

    monkeypatch.setattr(aj, "classify_post", fake_classify)
    monkeypatch.setattr(af, "classify_post", fake_classify)       # "Заменить" imports it at the call
    monkeypatch.setattr(aj, "_pool_cursor", None)
    monkeypatch.setattr(aj, "_pool_hour", {})
    monkeypatch.setattr(aj, "_hungry", {})
    return state


def setup_city(folder_id, name, per_day=2):
    conn = sqlite3.connect(db.db_path)
    conn.execute("INSERT OR IGNORE INTO folders (id, name) VALUES (?, ?)", (folder_id, name))
    conn.commit()
    conn.close()
    db.save_autopilot_settings(folder_id, is_enabled=1, posts_per_day=per_day, slots=["10:00"])


def post(folder_id, key, hours_ago, *, approved=False, rejected=False, published=True, media=None):
    """A post published hours_ago; published=False - no publication time, and
    the collection time is hours_ago instead."""
    when = _now() - timedelta(hours=hours_ago)
    db.add_post(post_id=key, source="vk", title="t", text=f"Новость {key} про жизнь города — подробности о том, что произошло сегодня в городе",
                url="u", author="a", folder_id=folder_id, published_at=when if published else None,
                media_urls=media)
    row = db.get_post_by_source_id(key)
    if not published:
        conn = sqlite3.connect(db.db_path)
        conn.execute("UPDATE posts SET parsed_at = ? WHERE id = ?", (when.strftime("%Y-%m-%d %H:%M:%S"), row["id"]))
        conn.commit()
        conn.close()
    if approved or rejected:
        db.set_ai_model(row["id"], "m")
    if rejected:
        db.set_ai_reject_reason(row["id"], "реклама: тест")
    return row["id"]


def keys(rows):
    return [r["post_id"] for r in rows]


# --- the pool holds only fresh news -----------------------------------------------------

def test_window_is_a_day():
    assert POOL_FRESH_HOURS == 24


def test_pool_counts_only_fresh_posts():
    for i in range(2):
        post(CHELYABINSK, f"fresh{i}", 2, approved=True)
    for i in range(3):
        post(CHELYABINSK, f"stale{i}", 30, approved=True)
    assert db.get_ai_pool_count(CHELYABINSK) == 2


def test_collection_time_counts_when_there_is_no_publication_time():
    post(CHELYABINSK, "old", 30, approved=True, published=False)
    post(CHELYABINSK, "new", 1, approved=True, published=False)
    assert db.get_ai_pool_count(CHELYABINSK) == 1


def test_publication_time_wins_over_collection_time():
    """A source added today brings posts published days ago: they are old news."""
    post(CHELYABINSK, "old_news_new_source", 50, approved=True)     # collected just now
    assert db.get_ai_pool_count(CHELYABINSK) == 0


def test_refill_takes_only_fresh_unchecked_posts_newest_first():
    post(CHELYABINSK, "h5", 5)
    post(CHELYABINSK, "h1", 1)
    post(CHELYABINSK, "h30", 30)
    assert keys(db.get_unclassified_posts_for_autopilot(CHELYABINSK)) == ["h1", "h5"]
    assert db.count_unclassified_posts_for_autopilot(CHELYABINSK) == 2


def test_replacement_candidates_checked_first_newest_first_fresh_only():
    for h in (3, 7, 1, 12, 5, 2):                             # inserted out of order
        post(CHELYABINSK, f"ok{h}h", h, approved=True)
    for h in (4, 0.5, 9, 2.5):
        post(CHELYABINSK, f"new{h}h", h)
    post(CHELYABINSK, "ok30h", 30, approved=True)
    post(CHELYABINSK, "ad1h", 1, rejected=True)
    assert keys(db.get_posts_for_replacement(CHELYABINSK)) == [
        "ok1h", "ok2h", "ok3h", "ok5h", "ok7h", "ok12h", "new0.5h", "new2.5h", "new4h", "new9h"]


def _published_elsewhere(folder_id, taken):
    sid = db.add_scheduled_post(post_id=taken, channel_ids=["-501"], scheduled_at=datetime(2030, 1, 1),
                                text="t", folder_id=folder_id)
    db.replace_scheduled_by_post(taken)
    slot = db.get_scheduled_by_id(sid)
    return slot["post_id"] if slot["status"] == "pending" else None      # cancelled: nothing to send


def test_published_post_frees_its_slot_with_a_fresh_approved_one():
    taken = post(CHELYABINSK, "taken", 1, approved=True)
    post(CHELYABINSK, "stale", 30, approved=True)
    post(CHELYABINSK, "unchecked", 0.5)
    fresh = post(CHELYABINSK, "fresh", 2, approved=True)
    assert _published_elsewhere(CHELYABINSK, taken) == fresh


def test_freed_slot_never_gets_an_unchecked_post_in_an_ai_city():
    """Nothing can check a post here; an unchecked one could reach the channel as an ad."""
    taken = post(CHELYABINSK, "taken", 1, approved=True)
    post(CHELYABINSK, "unchecked", 0.5)
    post(CHELYABINSK, "stale", 30, approved=True)
    assert _published_elsewhere(CHELYABINSK, taken) is None        # the slot is cancelled


def test_freed_slot_in_a_city_without_the_filter_gets_the_newest_post():
    taken = post(NO_FILTER, "taken", 1)
    post(NO_FILTER, "older", 3)
    newest = post(NO_FILTER, "newest", 0.5)
    assert _published_elsewhere(NO_FILTER, taken) == newest


def test_media_preload_skips_posts_replace_will_never_offer():
    setup_city(CHELYABINSK, "Челябинск")
    fresh = post(CHELYABINSK, "fresh", 2, approved=True, media=["https://x/1.jpg"])
    post(CHELYABINSK, "stale", 30, approved=True, media=["https://x/2.jpg"])
    assert [p["id"] for p in db.get_posts_for_preload()] == [fresh]


# --- the "Заменить" button --------------------------------------------------------------------

@pytest.fixture
def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def _slot(post_id):
    return db.add_scheduled_post(post_id=post_id, channel_ids=["-501"], scheduled_at=datetime(2030, 1, 1, 9, 0),
                                 text="t", folder_id=CHELYABINSK)


def test_replace_gives_the_newest_checked_post_without_the_model(admin, model):
    setup_city(CHELYABINSK, "Челябинск")
    sid = _slot(post(CHELYABINSK, "in_plan", 1, approved=True))
    post(CHELYABINSK, "ok5h", 5, approved=True)
    newest = post(CHELYABINSK, "ok2h", 2, approved=True)
    post(CHELYABINSK, "ok40h", 40, approved=True)
    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|2030-01-01")
    assert db.get_scheduled_by_id(sid)["post_id"] == newest
    assert model["calls"] == []
    assert CHELYABINSK in aj._hungry                          # the refill will top the pool up first


def test_replace_checks_the_newest_unchecked_post_when_the_checked_run_out(admin, model):
    setup_city(CHELYABINSK, "Челябинск")
    sid = _slot(post(CHELYABINSK, "in_plan", 1, approved=True))
    post(CHELYABINSK, "new3h", 3)
    newest = post(CHELYABINSK, "new1h", 1)
    post(CHELYABINSK, "ok30h", 30, approved=True)            # stale: never offered
    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|2030-01-01")
    assert db.get_scheduled_by_id(sid)["post_id"] == newest
    assert model["calls"] == [(CHELYABINSK, newest, "замена")]


# --- a hungry city is refilled before the round ---------------------------------------------------

def _unchecked(folder_id, n):
    for i in range(n):
        post(folder_id, f"u{folder_id}_{i}", 1 + i / 10)


def test_hungry_city_is_refilled_ahead_of_the_round(model):
    setup_city(KRASNOYARSK, "Красноярск", per_day=4)          # target 8, more than one batch
    setup_city(CHELYABINSK, "Челябинск", per_day=4)
    _unchecked(KRASNOYARSK, 20)
    _unchecked(CHELYABINSK, 20)
    aj.mark_hungry(CHELYABINSK)
    asyncio.run(aj.refill_round())
    folders = [c[0] for c in model["calls"]]
    # a batch out of turn before every city of the round, until the pool is full:
    # Chelyabinsk 3, Krasnoyarsk's batch, Chelyabinsk 3, then its own turn tops up the last 2
    assert folders == [CHELYABINSK] * 3 + [KRASNOYARSK] * 3 + [CHELYABINSK] * 3 + [CHELYABINSK] * 2
    assert db.get_ai_pool_count(CHELYABINSK) == 8
    assert aj._hungry == {}
    assert aj._pool_hour[CHELYABINSK]["first"] == 6


def test_city_pressed_during_the_round_waits_one_city_not_the_round(model, monkeypatch):
    setup_city(KRASNOYARSK, "Красноярск")
    setup_city(CHELYABINSK, "Челябинск")
    setup_city(5, "Кемерово")
    for folder_id in (KRASNOYARSK, CHELYABINSK, 5):
        _unchecked(folder_id, 10)
    calls = model["calls"]
    real = aj.classify_post

    async def press_after_first(text, **kw):
        result = await real(text, **kw)
        if len(calls) == 1:
            aj.mark_hungry(5)                                 # pressed while Krasnoyarsk is checked
        return result

    monkeypatch.setattr(aj, "classify_post", press_after_first)
    asyncio.run(aj.refill_round())
    folders = [c[0] for c in calls]
    # the round goes 3, 4, 5; folder 5 is served right after Krasnoyarsk's batch, not after 4
    assert folders[:6] == [KRASNOYARSK] * 3 + [5] * 3


def test_city_that_rejects_everything_does_not_take_the_model_from_the_round(model):
    """Kazan 04.10: 81% of posts rejected. Its pool may never fill, and the round
    must still reach the other cities."""
    model["reject"].add(KRASNOYARSK)
    setup_city(KRASNOYARSK, "Красноярск")
    setup_city(CHELYABINSK, "Челябинск")
    _unchecked(KRASNOYARSK, 30)
    _unchecked(CHELYABINSK, 10)
    aj.mark_hungry(KRASNOYARSK)
    asyncio.run(aj.refill_round())
    folders = [c[0] for c in model["calls"]]
    assert folders == [KRASNOYARSK] * 3 + [KRASNOYARSK] * 3 + [KRASNOYARSK] * 3 + [CHELYABINSK] * 3 \
        + [KRASNOYARSK] * 3
    assert KRASNOYARSK in aj._hungry                         # still short: it keeps its place


def test_refill_skips_a_post_replace_has_just_checked(model, monkeypatch):
    """The refill reads its batch, then waits for the model; meanwhile "Заменить"
    checks a post of that batch on the spot and puts it into the plan."""
    setup_city(CHELYABINSK, "Челябинск")
    ids = [post(CHELYABINSK, f"n{i}", 1 + i / 10) for i in range(3)]
    real = aj.classify_post

    async def replace_meanwhile(text, **kw):
        result = await real(text, **kw)
        if len(model["calls"]) == 1:
            db.set_ai_model(ids[1], "m")                      # checked by "Заменить"
            db.set_ai_model(ids[2], "m")                      # checked by "Заменить" and put into the plan
            db.add_scheduled_post(post_id=ids[2], channel_ids=["-501"], scheduled_at=datetime(2030, 1, 1),
                                  text="t", folder_id=CHELYABINSK)
        return result

    monkeypatch.setattr(aj, "classify_post", replace_meanwhile)
    asyncio.run(aj.refill_round())
    assert [c[1] for c in model["calls"]] == [ids[0]]


def test_refill_does_not_overwrite_the_verdict_of_a_post_replace_took_meanwhile(model, monkeypatch):
    """The post waits in the model queue at background priority; "Заменить" checks
    it on the spot, it passes and goes into the plan. The refill's own verdict
    (here: rejected) must not land on a post that is already in the plan."""
    model["reject"].add(CHELYABINSK)
    setup_city(CHELYABINSK, "Челябинск")
    pid = post(CHELYABINSK, "x", 1)                          # the first verdict wins: save_ai_verdict
    real = aj.classify_post

    async def replace_while_queued(text, **kw):
        db.set_ai_model(pid, "replace-model")
        db.add_scheduled_post(post_id=pid, channel_ids=["-501"], scheduled_at=datetime(2030, 1, 1),
                              text="t", folder_id=CHELYABINSK)
        return await real(text, **kw)

    monkeypatch.setattr(aj, "classify_post", replace_while_queued)
    asyncio.run(aj.refill_round())
    row = db.get_post_by_id(pid)
    assert row["ai_model"] == "replace-model" and not row["ai_reject_reason"]


def test_post_planned_in_another_slot_is_not_offered_to_the_refill():
    """A post planned by hand (/posts) may sit in a slot of no city."""
    pid = post(CHELYABINSK, "planned", 1)
    db.add_scheduled_post(post_id=pid, channel_ids=["-501"], scheduled_at=datetime(2030, 1, 1), text="t")
    assert db.get_unclassified_posts_for_autopilot(CHELYABINSK) == []


def test_hungry_city_does_not_spin_when_the_model_is_down(model):
    model["down"] = True
    setup_city(CHELYABINSK, "Челябинск", per_day=4)
    _unchecked(CHELYABINSK, 20)
    aj.mark_hungry(CHELYABINSK)
    assert asyncio.run(aj.refill_round()) == 0
    # one batch out of turn, one batch in the round - no endless retries
    assert len(model["calls"]) == 2 * aj.POOL_BATCH
    assert aj._hungry == {}


def test_full_hungry_city_costs_no_check(model):
    setup_city(CHELYABINSK, "Челябинск", per_day=1)
    post(CHELYABINSK, "a", 1, approved=True)
    post(CHELYABINSK, "b", 2, approved=True)
    _unchecked(CHELYABINSK, 5)
    aj.mark_hungry(CHELYABINSK)
    asyncio.run(aj.refill_round())
    assert model["calls"] == []


def test_city_without_the_ai_filter_is_never_hungry(model):
    aj.mark_hungry(NO_FILTER)
    assert aj._hungry == {}


def test_pool_line_shows_checks_out_of_turn(model):
    setup_city(CHELYABINSK, "Челябинск", per_day=1)
    _unchecked(CHELYABINSK, 5)
    aj.mark_hungry(CHELYABINSK)
    asyncio.run(aj.refill_round())
    line = aj.ai_pool_line()
    assert "4 Челябинск 2/2 +2 first=2 rej=0 wait=3;" in line


def test_a_planned_post_without_a_verdict_is_checked_first(model):
    """A settings change reset the verdict of a planned post: the refill checks
    it before the pool, the nearest slot first - without a verdict it would
    not go out."""
    setup_city(CHELYABINSK, "Челябинск")
    pool = [post(CHELYABINSK, f"n{i}", 1 + i / 10) for i in range(2)]
    later, sooner = post(CHELYABINSK, "p1", 30), post(CHELYABINSK, "p2", 30)    # old: out of the pool window
    for pid, at in ((later, datetime(2030, 1, 1, 12)), (sooner, datetime(2030, 1, 1, 9))):
        db.add_scheduled_post(post_id=pid, channel_ids=["-501"], scheduled_at=at, text="t", folder_id=CHELYABINSK)
    asyncio.run(aj.refill_round())
    assert [c[1] for c in model["calls"]][:3] == [sooner, later, pool[0]]       # POOL_BATCH = 3
