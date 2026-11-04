"""No verdict, no post (14.10).

When neither model answered, classify_post returns passed=True without
"model". The plan and "Заменить" used to let such a post through ("fail
open"), and that is how an ad reached a channel while the filter was down.
Now in a city with the AI filter:
- the plan takes only posts with a verdict. One post without a verdict may
  be the model stumbling on it; after NO_VERDICT_LIMIT in a row the models are
  down and the plan stops asking (every call would wait for the same timeout).
  It still takes the checked posts further down the list and, when the newest
  posts are all unchecked, tops up with approved posts of the "Заменить" pool.
  A plan still short is built again PLAN_RETRY_MINUTES later (only the free
  slots), and the admin is told the AI check is down, not "no posts";
- "Заменить" without a checked candidate and without a verdict leaves the slot
  as it is and tells the admin the check is unavailable - it does not offer to
  delete the slot.
Urgent posts and the pool refill already wait (test_urgent_worker,
test_ai_pool). Cities without the filter are unchanged.
"""
import asyncio
import sqlite3
import sys
import types
from datetime import UTC, datetime, timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import db  # noqa: E402
from fakes import Admin, FakeBot  # noqa: E402
from handlers.autopilot import AI_UNAVAILABLE  # noqa: E402
from scheduler import autopilot_jobs as aj  # noqa: E402
from utils import ai_filter as af  # noqa: E402

CHELYABINSK, NO_FILTER = 4, 17     # 17 has no AI filter
DAY = "2030-01-01"


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def cities():
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT OR IGNORE INTO folders (id, name) VALUES (?, ?)",
                     [(CHELYABINSK, "Челябинск"), (NO_FILTER, "Город без фильтра")])
    conn.commit()
    conn.close()


@pytest.fixture
def model(monkeypatch):
    """Down by default: no verdict. "answers" - post ids it does answer for,
    with a verdict (True - passes)."""
    state = {"calls": [], "answers": {}}

    async def fake_classify(text, *, settings, source="", post_id=None, background=False):
        state["calls"].append(post_id)
        if post_id in state["answers"]:
            ok = state["answers"][post_id]
            return {"passed": ok, "reason": "ок" if ok else "реклама: тест", "model": "m", "says": () if ok else ("ad",)}
        return {"passed": True, "reason": ""}                  # no verdict

    monkeypatch.setattr(af, "classify_post", fake_classify)
    monkeypatch.setattr(aj, "classify_post", fake_classify)
    return state


@pytest.fixture
def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def post(folder_id, key, hours_ago=1, *, approved=False):
    db.add_post(post_id=key, source="vk", title="t", text=f"Новость {key} про жизнь города — подробности о том, что произошло сегодня в городе",
                url="u", author="a", folder_id=folder_id, published_at=_now() - timedelta(hours=hours_ago))
    row = db.get_post_by_source_id(key)
    # The plan takes the newest received first (parsed_at); received "now",
    # posts made in one test tie within a second, and their order depended on
    # whether the clock ticked between them (CI 23.10). Received = published.
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET parsed_at = published_at WHERE id = ?", (row["id"],))
    conn.commit()
    conn.close()
    if approved:
        db.set_ai_model(row["id"], "m")
    return row["id"]


def slot(post_id, folder_id=CHELYABINSK):
    return db.add_scheduled_post(post_id=post_id, channel_ids=["-501"], scheduled_at=datetime(2030, 1, 1, 9, 0),
                                 text=db.get_post_by_id(post_id)["text"], folder_id=folder_id)


def plan(folder_id, needed):
    return [p["id"] for p in asyncio.run(aj._build_plan(folder_id, needed, ["10:00"] * needed, "Город"))]


# --- the plan --------------------------------------------------------------------------------

def test_plan_does_not_take_a_post_without_a_verdict(model, caplog):
    unchecked = post(CHELYABINSK, "unchecked")

    assert plan(CHELYABINSK, 1) == []
    assert model["calls"] == [unchecked]
    assert CHELYABINSK not in aj._plan_short          # one failure is not an outage: no retries
    assert db.get_post_by_id(unchecked)["ai_model"] is None          # stays for the next try
    assert any("модели не ответили, 1 непроверенных постов не взяты, в плане 0 из 1" in r.getMessage()
               for r in caplog.records)


def test_plan_stops_asking_after_three_without_a_verdict_and_takes_checked_posts(model):
    ids = [post(CHELYABINSK, f"u{i}", i) for i in range(1, 5)]
    checked = post(CHELYABINSK, "ok", 5, approved=True)
    post(CHELYABINSK, "u6", 6)

    assert plan(CHELYABINSK, 3) == [checked]
    assert model["calls"] == ids[:3]                                   # not u4, u6
    assert CHELYABINSK in aj._plan_short                               # the models are down: retry later


def test_one_post_the_model_stumbles_on_does_not_stop_the_plan(model):
    stumble = post(CHELYABINSK, "stumble", 1)
    good = post(CHELYABINSK, "good", 2)
    model["answers"] = {good: True}

    assert plan(CHELYABINSK, 1) == [good]
    assert model["calls"] == [stumble, good]


def test_only_failures_in_a_row_count(model):
    keys = ["s1", "s2", "g1", "s3", "s4", "g2"]
    ids = {k: post(CHELYABINSK, k, i + 1) for i, k in enumerate(keys)}
    model["answers"] = {ids["g1"]: True, ids["g2"]: True}

    assert plan(CHELYABINSK, 2) == [ids["g1"], ids["g2"]]


def test_plan_tops_up_from_the_approved_pool_beyond_the_newest_posts(model):
    """needed=1 looks at the 3 newest posts; all unchecked, the approved one is
    4th - before 14.10 it was never reached."""
    for i in range(1, 4):
        post(CHELYABINSK, f"u{i}", i)
    approved = post(CHELYABINSK, "approved", 5, approved=True)

    assert plan(CHELYABINSK, 1) == [approved]
    assert CHELYABINSK not in aj._plan_short


def test_top_up_skips_a_duplicate_title(model):
    for i in range(1, 4):
        post(CHELYABINSK, f"u{i}", i)
    a = post(CHELYABINSK, "a", 5, approved=True)
    db.add_post(post_id="dup", source="tg", title="t", text=db.get_post_by_id(a)["text"] + " (другой источник)",
                url="u", author="a",
                folder_id=CHELYABINSK, published_at=_now() - timedelta(hours=6))
    dup = db.get_post_by_source_id("dup")["id"]
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET parsed_at = published_at WHERE id = ?", (dup,))     # older than "a"
    conn.commit()
    conn.close()
    db.set_ai_model(dup, "m")

    assert plan(CHELYABINSK, 2) == [a]


def test_a_post_without_a_verdict_does_not_take_the_title_of_a_checked_duplicate(model):
    unchecked = post(CHELYABINSK, "same", 1)
    db.add_post(post_id="same2", source="tg", title="t", text=db.get_post_by_id(unchecked)["text"] + " (другой источник)",
                url="u",
                author="a", folder_id=CHELYABINSK, published_at=_now() - timedelta(hours=2))
    checked = db.get_post_by_source_id("same2")["id"]
    db.set_ai_model(checked, "m")

    assert plan(CHELYABINSK, 1) == [checked]


def test_plan_with_the_model_up_is_unchanged(model):
    good = post(CHELYABINSK, "good", 1)
    bad = post(CHELYABINSK, "bad", 2)
    model["answers"] = {good: True, bad: False}

    assert plan(CHELYABINSK, 2) == [good]
    assert db.get_post_by_id(bad)["ai_reject_reason"] == "реклама: тест"


def test_city_without_the_filter_does_not_need_a_verdict(model):
    unchecked = post(NO_FILTER, "unchecked")

    assert plan(NO_FILTER, 1) == [unchecked]
    assert model["calls"] == []


# --- a short plan is built again, the admin is told why ----------------------------------

def test_short_plan_is_built_again_later(model, monkeypatch):
    from utils import clock
    calls = []

    async def fake_build(folder_id):
        calls.append(folder_id)
        aj._plan_short.add(folder_id)                        # the models were down
        return [], "Город"

    monkeypatch.setattr(aj, "build_autopilot_plan", fake_build)
    monkeypatch.setattr(db, "get_all_autopilot_settings", lambda: [{"folder_id": CHELYABINSK, "plan_time": "00:00"}])
    start = datetime(2030, 1, 1, 12, 0)
    monkeypatch.setattr(clock, "msk_now", lambda: start)
    asyncio.run(aj.run_autopilot_planner())
    asyncio.run(aj.run_autopilot_planner())                  # a minute later: not yet
    assert calls == [CHELYABINSK]

    monkeypatch.setattr(clock, "msk_now", lambda: start + timedelta(minutes=aj.PLAN_RETRY_MINUTES))
    asyncio.run(aj.run_autopilot_planner())
    assert calls == [CHELYABINSK, CHELYABINSK]


def test_full_plan_is_not_built_again(model, monkeypatch):
    from utils import clock
    calls = []

    async def fake_build(folder_id):
        calls.append(folder_id)
        return [], "Город"

    monkeypatch.setattr(aj, "build_autopilot_plan", fake_build)
    monkeypatch.setattr(db, "get_all_autopilot_settings", lambda: [{"folder_id": CHELYABINSK, "plan_time": "00:00"}])
    start = datetime(2030, 1, 1, 12, 0)
    monkeypatch.setattr(clock, "msk_now", lambda: start)
    asyncio.run(aj.run_autopilot_planner())
    monkeypatch.setattr(clock, "msk_now", lambda: start + timedelta(hours=3))
    asyncio.run(aj.run_autopilot_planner())
    assert calls == [CHELYABINSK]


def test_rebuild_tells_the_admin_how_many_posts(admin, model, monkeypatch):
    """build_autopilot_plan returns (slots, city): the buttons counted the pair
    and always said 2. 23.10: the result is on the city screen, the long
    build shows progress."""
    async def three(folder_id):
        return [(1, {}, None), (2, {}, None), (3, {}, None)], "Город"

    monkeypatch.setattr(aj, "build_autopilot_plan", three)
    admin.press(f"ap_rebuild|{CHELYABINSK}")
    screens = [str(c[2]) for c in admin.bot.calls if c[0] == "edit"]
    assert screens[0].startswith("⏳ Пересобираю план")                  # progress at once, then the result
    assert screens[-1].startswith("✅ План пересобран: 3 постов")
    assert admin.bot.answers() == ["✅ План пересобран: 3 постов"]       # the pop-up too: the fake is quick

    admin.press(f"ap_run_now|{CHELYABINSK}")
    screens = [str(c[2]) for c in admin.bot.calls if c[0] == "edit"]
    assert screens[-1].startswith("✅ Запланировано 3 постов")
    assert not [c for c in admin.bot.calls if c[0] == "send"]             # the same screen, no extra message


@pytest.mark.parametrize("models_down, expected", [
    (True, "ИИ-проверка сейчас недоступна"),
    (False, "Нет постов для плана"),
])
def test_empty_plan_notice_says_why(model, monkeypatch, models_down, expected):
    from config import ADMIN_IDS
    from fakes import set_msk_now
    set_msk_now(monkeypatch, datetime(2030, 1, 1, 12, 0))
    bot = FakeBot()
    db.save_autopilot_settings(CHELYABINSK, is_enabled=1, posts_per_day=1, slots=["23:59"])
    monkeypatch.setattr(db, "get_publish_channels_by_folder", lambda folder_id: [{"channel_id": "-501"}])
    monkeypatch.setattr(db, "get_admin_chat", lambda user_id: 100)
    monkeypatch.setattr(aj, "get_bot", lambda: bot)
    monkeypatch.setattr(aj, "send_morning_report", lambda folder_id: asyncio.sleep(0))
    monkeypatch.setattr(aj, "ADMIN_IDS", ADMIN_IDS or [1])

    async def nothing(folder_id, *a, **k):
        if models_down:
            aj._plan_short.add(folder_id)
        return []

    monkeypatch.setattr(aj, "_build_plan", nothing)
    aj._plan_short.add(CHELYABINSK)               # left by an earlier build: says nothing about this one
    asyncio.run(aj.build_autopilot_plan(CHELYABINSK))

    notices = [str(c[2]) for c in bot.calls if c[0] == "send" and c[1] == 100]
    assert notices and all(expected in n for n in notices)

    asyncio.run(aj.build_autopilot_plan(CHELYABINSK))                # the retry 30 minutes later
    again = [str(c[2]) for c in bot.calls if c[0] == "send" and c[1] == 100]
    assert len(again) == (len(notices) if models_down else 2 * len(notices))   # "AI down" - once a day


def test_plan_summary_counts_a_city_once(monkeypatch):
    from config import ADMIN_IDS
    bot = FakeBot()
    db.save_autopilot_settings(CHELYABINSK, is_enabled=1, posts_per_day=1, slots=["10:00"])
    monkeypatch.setattr(aj, "admin_notices_enabled", lambda: True)
    monkeypatch.setattr(aj, "get_bot", lambda: bot)
    monkeypatch.setattr(db, "get_admin_chat", lambda user_id: 100)
    monkeypatch.setattr(aj, "ADMIN_IDS", ADMIN_IDS or [1])
    monkeypatch.setattr(db, "get_bot_message", lambda key: None)     # the summary message id would outlive
    monkeypatch.setattr(db, "save_bot_message", lambda *a: None)     # this test's FakeBot
    slot(post(CHELYABINSK, "planned", approved=True))

    asyncio.run(aj.send_morning_report(CHELYABINSK))
    asyncio.run(aj.send_morning_report(CHELYABINSK))                  # rebuilt or retried

    shown = [str(c[2]) for c in bot.calls if c[0] in ("send", "edit")]
    assert shown and "Городов: 1" in shown[-1]


# --- "Заменить" -----------------------------------------------------------------------------

def test_replace_without_a_verdict_keeps_the_slot(admin, model):
    planned = post(CHELYABINSK, "planned", approved=True)
    unchecked = post(CHELYABINSK, "unchecked")
    post(CHELYABINSK, "unchecked2", 2)
    sid = slot(planned)

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    assert db.get_scheduled_by_id(sid)["post_id"] == planned
    assert db.get_post_by_id(planned) is not None
    assert model["calls"] == [unchecked]                              # stopped after the first
    assert admin.bot.answers() == [AI_UNAVAILABLE]
    assert not any("Удалить слот без замены" in str(c[2]) for c in admin.bot.calls if c[0] in ("send", "edit"))
    screens = [str(c[2]) for c in admin.bot.calls if c[0] == "edit"]
    assert screens[0].startswith("⏳ Ищу замену")                       # the model is asked: progress at once
    assert screens[-1].startswith(f"⚠️ {AI_UNAVAILABLE}")              # the plan back, with why
    assert "пост 1/1" in screens[-1]


def test_replace_skips_a_rejected_post_then_stops_without_a_verdict(admin, model):
    planned = post(CHELYABINSK, "planned", approved=True)
    rejected = post(CHELYABINSK, "rejected", 1)
    silent = post(CHELYABINSK, "silent", 2)
    sid = slot(planned)
    model["answers"] = {rejected: False}

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    assert model["calls"] == [rejected, silent]
    assert db.get_scheduled_by_id(sid)["post_id"] == planned
    assert admin.bot.answers() == [AI_UNAVAILABLE]


def test_replace_takes_a_checked_post_even_with_the_model_down(admin, model):
    planned = post(CHELYABINSK, "planned", approved=True)
    checked = post(CHELYABINSK, "checked", 2, approved=True)
    sid = slot(planned)

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    assert db.get_scheduled_by_id(sid)["post_id"] == checked
    assert model["calls"] == []
    screens = [str(c[2]) for c in admin.bot.calls if c[0] == "edit"]
    assert not any(s.startswith("⏳") for s in screens)                 # no model call - no progress flash
    assert screens[-1].startswith("✅ Пост заменён")
    assert admin.bot.answers() == ["Пост заменён"]


def test_replace_with_nothing_at_all_still_offers_to_delete(admin, model):
    planned = post(CHELYABINSK, "planned", approved=True)
    sid = slot(planned)

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    assert any("Нет подходящих постов" in str(c[2]) for c in admin.bot.calls if c[0] == "edit")


def test_replace_after_a_model_check_shows_progress_then_the_new_post(admin, model):
    planned = post(CHELYABINSK, "planned", approved=True)
    fresh = post(CHELYABINSK, "fresh", 1)
    sid = slot(planned)
    model["answers"] = {fresh: True}

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    assert db.get_scheduled_by_id(sid)["post_id"] == fresh
    screens = [str(c[2]) for c in admin.bot.calls if c[0] == "edit"]
    assert screens[0].startswith("⏳ Ищу замену") and screens[-1].startswith("✅ Пост заменён")
    assert "fresh" in screens[-1]


def test_replace_shows_progress_once_however_many_posts_the_model_checks(admin, model):
    planned = post(CHELYABINSK, "planned", approved=True)
    first = post(CHELYABINSK, "first", 1)
    second = post(CHELYABINSK, "second", 2)
    sid = slot(planned)
    model["answers"] = {first: False, second: True}

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    assert db.get_scheduled_by_id(sid)["post_id"] == second
    assert [str(c[2]) for c in admin.bot.calls if c[0] == "edit"].count("⏳ Ищу замену: проверяю пост…") == 1


def test_two_admins_replacing_the_same_slot_do_not_delete_each_others_posts(admin, model, monkeypatch):
    """While the model checks for admin 1, admin 2 replaced the slot."""
    from handlers.autopilot import SLOT_CHANGED
    planned = post(CHELYABINSK, "planned", approved=True)
    fresh = post(CHELYABINSK, "fresh", 1)
    other = post(CHELYABINSK, "other", 3)
    sid = slot(planned)
    model["answers"] = {fresh: True}
    real = af.classify_post

    async def meanwhile(text, **kw):
        db.update_scheduled_post(sid, post_id=other, text="other", image_url=None, media_list=None)
        return await real(text, **kw)
    monkeypatch.setattr(af, "classify_post", meanwhile)

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    assert db.get_scheduled_by_id(sid)["post_id"] == other            # admin 2's choice stays
    assert db.get_post_by_id(other) is not None and db.get_post_by_id(planned) is not None
    assert [str(c[2]) for c in admin.bot.calls if c[0] == "edit"][-1].startswith(f"⚠️ {SLOT_CHANGED}")


def test_replace_from_an_old_screen_does_not_replace_a_post_nobody_saw(admin, model):
    """Admin A replaced X with Y; admin B still sees X and presses "Заменить"."""
    from handlers.autopilot import SLOT_CHANGED
    x = post(CHELYABINSK, "x", approved=True)
    y = post(CHELYABINSK, "y", 2, approved=True)
    post(CHELYABINSK, "z", 3, approved=True)
    sid = slot(x)
    db.update_scheduled_post(sid, post_id=y, text="y", image_url=None, media_list=None)   # admin A

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}|{x}")                         # B's old button

    assert db.get_scheduled_by_id(sid)["post_id"] == y and db.get_post_by_id(y) is not None
    assert [str(c[2]) for c in admin.bot.calls if c[0] == "edit"][-1].startswith(f"⚠️ {SLOT_CHANGED}")


def test_the_replace_button_carries_the_post_it_replaces(admin, model):
    x = post(CHELYABINSK, "x", approved=True)
    sid = slot(x)
    admin.press(f"ap_review|{CHELYABINSK}|{DAY}|0")
    from fakes import payloads
    _, buttons = admin.bot.last_screen()
    assert f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}|{x}" in payloads(buttons)
