"""One clock and one time policy (#18, docs/time.md).

Stored and compared: UTC without tzinfo. Moscow time only for the admin. The
server's own time zone is never used, so moving the server to another zone
shifts nothing. The bot's server runs in UTC, so the old code gave the same
results there: the equivalence tests pin that the change shifts no post.
"""
import ast
import asyncio
import sqlite3
import sys
import time
import types
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import db  # noqa: E402
from utils import clock  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
H = timedelta(hours=1)


@pytest.fixture
def server_in_vladivostok(monkeypatch):
    """The server's local time is UTC+10, as if it moved to Vladivostok."""
    monkeypatch.setenv("TZ", "Asia/Vladivostok")
    time.tzset()
    assert time.localtime().tm_gmtoff == 10 * 3600
    yield
    monkeypatch.undo()
    time.tzset()


# --- nothing shifts: the same results as the old "+3 hours" ---------------------------

def test_moscow_is_utc_plus_three_all_year():
    moment = datetime(2026, 1, 1)
    while moment < datetime(2027, 3, 1):
        assert clock.to_msk(moment) == moment + 3 * H
        assert clock.msk_to_utc(moment) == moment - 3 * H
        moment += 7 * H + timedelta(minutes=13)


def test_moscow_day_selects_the_same_posts_as_the_old_sql():
    """get_scheduled_by_folder and the slot lists used
    date(datetime(scheduled_at, '+3 hours')) = day; now [start, end) in UTC."""
    stamps = ["2026-10-02 20:59:59", "2026-10-02 21:00:00", "2026-10-02 21:00:00.500000",
              "2026-10-03 12:00:00", "2026-10-03 20:59:59", "2026-10-03 21:00:00",
              "2026-10-03 23:30:00"]
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT INTO scheduled_posts (post_id, channel_ids, scheduled_at, folder_id, status) "
                     "VALUES (?, '[]', ?, 1, 'pending')", list(enumerate(stamps, 1)))
    conn.commit()
    for day in ("2026-10-02", "2026-10-03", "2026-10-04"):
        old = [r[0] for r in conn.execute(
            "SELECT scheduled_at FROM scheduled_posts WHERE folder_id = 1 AND status = 'pending' "
            "AND date(datetime(scheduled_at, '+3 hours')) = ? ORDER BY scheduled_at", (day,))]
        assert [p["scheduled_at"] for p in db.get_scheduled_by_folder(1, target_date=day)] == old
        assert len(db.get_scheduled_times_today(1, day)) == len(old)
        assert len(db.get_scheduled_slots_today(1, day)) == len(old)
    conn.close()
    assert db.get_scheduled_slots_today(1, "2026-10-03") == ["00:00", "00:00", "15:00", "23:59"]


def test_today_by_default_is_today_in_moscow(monkeypatch):
    monkeypatch.setattr(clock, "utc_now", lambda: datetime(2026, 10, 3, 22, 0))   # 01:00 MSK, 04.10
    db.add_scheduled_post(post_id=1, channel_ids=["-501"], scheduled_at=datetime(2026, 10, 3, 23, 0),
                          folder_id=1)
    assert db.get_scheduled_slots_today(1) == ["02:00"]


# --- the server's time zone does not matter ---------------------------------------------

def test_due_posts_do_not_depend_on_the_server_time_zone(server_in_vladivostok):
    now = clock.utc_now()
    due = db.add_scheduled_post(post_id=1, channel_ids=["-501"], scheduled_at=now - timedelta(minutes=1),
                                folder_id=1)
    db.add_scheduled_post(post_id=2, channel_ids=["-501"], scheduled_at=now + 30 * timedelta(minutes=1),
                          folder_id=1)
    assert [p["id"] for p in db.get_pending_scheduled()] == [due]


def test_circuit_breaker_pause_does_not_depend_on_the_server_time_zone(server_in_vladivostok):
    from utils.circuit_breaker import CircuitBreaker
    breaker = CircuitBreaker(db, threshold=5, initial_pause=3600, max_pause=7200)
    breaker.pause_until("vk", clock.utc_now() + H, "test")
    assert breaker.is_open("vk")


def test_vk_quota_pause_does_not_depend_on_the_server_time_zone(server_in_vladivostok):
    import scheduler.jobs as jobs
    resume = jobs._vk_quota_resume_at()
    assert timedelta(0) < resume - clock.utc_now() <= 24 * H
    assert clock.to_msk(resume).strftime("%H:%M") == "00:05"


def test_unix_time_is_read_as_utc(server_in_vladivostok):
    assert clock.from_timestamp(0) == datetime(1970, 1, 1)


def test_scheduler_runs_in_utc():
    import scheduler.jobs as jobs
    assert str(jobs.scheduler.timezone) == "UTC"


# --- what goes into the database ----------------------------------------------------------

def test_datetime_is_written_as_utc_without_a_deprecation_warning():
    msk = timezone(timedelta(hours=3))
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        db.add_post(post_id="rss_1", source="rss", title="t", text="Новость 1", url="u", author="a",
                    folder_id=1, published_at=datetime(2026, 10, 3, 15, 0, tzinfo=msk))
        db.add_scheduled_post(post_id=1, channel_ids=["-501"], scheduled_at=datetime(2026, 10, 3, 12, 0),
                              folder_id=1)
        db.get_pending_scheduled()
    assert db.get_post_by_source_id("rss_1")["published_at"] == "2026-10-03 12:00:00"
    conn = sqlite3.connect(db.db_path)
    assert conn.execute("SELECT scheduled_at FROM scheduled_posts").fetchone()[0] == "2026-10-03 12:00:00"
    conn.close()


def test_post_list_sorts_posts_with_and_without_a_date():
    """A post without a date next to one with a date raised TypeError
    (datetime.min against a string from the database)."""
    from handlers import posts
    for key, published in [("rss_1", None), ("rss_2", datetime(2026, 10, 3, 12, 0)),
                           ("rss_3", datetime(2026, 10, 3, 9, 0))]:
        db.add_post(post_id=key, source="rss", title="t", text=f"Новость {key}", url="u", author="a",
                    folder_id=1, published_at=published)
    mixed = asyncio.run(posts._get_mixed_posts(1))
    assert [p["post_id"] for p in mixed] == ["rss_2", "rss_3", "rss_1"]


# --- the admin works in Moscow time, the base keeps UTC ------------------------------------

def _scheduled_at():
    conn = sqlite3.connect(db.db_path)
    rows = [r[0] for r in conn.execute("SELECT scheduled_at FROM scheduled_posts ORDER BY scheduled_at")]
    conn.close()
    return rows


def _autopilot_city(posts=7):
    db.save_autopilot_settings(1, is_enabled=1, posts_per_day=4, slots=["09:00", "12:00", "18:00", "23:00"],
                               plan_time="10:00")
    db.add_publish_channel(1, "-501", "Канал")
    for i in range(posts):
        db.add_post(post_id=f"vk_-1_{i}", source="vk", title="t", text=f"Новость номер {i} — подробности о том, что произошло сегодня в городе", url="u",
                    author="a", folder_id=1)
        db.set_ai_model(db.get_post_by_source_id(f"vk_-1_{i}")["id"], "m")    # already approved


def test_autopilot_plans_moscow_slots_in_utc(monkeypatch):
    """10:30 MSK: today's 09:00 has passed, 12:00/18:00/23:00 are left,
    tomorrow all four. Moscow slot = UTC - 3 hours."""
    from scheduler import autopilot_jobs as aj
    from fakes import FakeBot, set_msk_now
    _autopilot_city()
    monkeypatch.setattr(aj, "get_bot", lambda: FakeBot())
    monkeypatch.setattr(aj, "_last_planned_date", {})
    set_msk_now(monkeypatch, datetime(2026, 10, 3, 9, 59))
    asyncio.run(aj.run_autopilot_planner())
    assert _scheduled_at() == []                            # 09:59 MSK: before plan_time
    set_msk_now(monkeypatch, datetime(2026, 10, 3, 10, 30))
    asyncio.run(aj.run_autopilot_planner())
    assert _scheduled_at() == ["2026-10-03 09:00:00", "2026-10-03 15:00:00", "2026-10-03 20:00:00",
                               "2026-10-04 06:00:00", "2026-10-04 09:00:00", "2026-10-04 15:00:00",
                               "2026-10-04 20:00:00"]
    assert db.get_scheduled_slots_today(1) == ["12:00", "18:00", "23:00"]


def test_admin_moves_a_scheduled_post_in_moscow_time(monkeypatch):
    import main
    from fakes import Admin, FakeBot, set_msk_now
    set_msk_now(monkeypatch, datetime(2026, 10, 3, 10, 30))
    sid = db.add_scheduled_post(post_id=1, channel_ids=["-501"], scheduled_at=datetime(2026, 10, 3, 12, 0),
                                folder_id=1)
    bot = FakeBot()
    admin = Admin(bot, build=main._build_dispatcher)
    admin.press(f"edit_sched_time|{sid}")
    admin.say("2026-10-03 10:00")                           # already passed in Moscow
    assert _scheduled_at() == ["2026-10-03 12:00:00"]
    admin.say("2026-10-05 15:30")
    assert _scheduled_at() == ["2026-10-05 12:30:00"]


def test_admin_schedules_a_post_in_moscow_time(monkeypatch):
    import main
    from fakes import ADMIN, Admin, FakeBot, set_msk_now
    from state import PostEditStates, set_state, user_pending_schedule
    set_msk_now(monkeypatch, datetime(2026, 10, 3, 10, 30))
    bot = FakeBot()
    admin = Admin(bot, build=main._build_dispatcher)
    user_pending_schedule[ADMIN] = {"post_id": 1, "channel_ids": ["-501"], "folder_id": 1}
    set_state(ADMIN, PostEditStates.waiting_time)
    admin.say("2026-10-03 10:00")                           # already passed in Moscow
    assert _scheduled_at() == []
    admin.say("2026-10-05 15:30")
    assert _scheduled_at() == ["2026-10-05 12:30:00"]


@pytest.mark.parametrize("screen", ["review", "review_new"])
def test_plan_review_shows_the_slot_in_moscow_time(screen):
    from fakes import BOT_MESSAGE, CHAT, FakeBot
    from handlers import autopilot
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Пост плана", url="u", author="a", folder_id=1)
    db.add_scheduled_post(post_id=db.get_post_by_source_id("vk_-1_1")["id"], channel_ids=["-501"],
                          scheduled_at=datetime(2026, 10, 3, 12, 0), text="Пост плана", folder_id=1)
    bot = FakeBot()
    if screen == "review":
        asyncio.run(autopilot._show_review(bot, 1, 0, BOT_MESSAGE, "2026-10-03"))
    else:
        asyncio.run(autopilot._show_review_new(bot, CHAT, 1, 0, "2026-10-03"))
    assert "Слот: 15:00" in bot.last_screen()[0]


# --- the rule stays: one clock ----------------------------------------------------------------

def _project_files():
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if rel.parts[0] in ("tests", "venv", ".venv") or rel == Path("utils/clock.py"):
            continue
        yield rel, ast.parse(path.read_text(encoding="utf-8"))


FORBIDDEN_CALLS = {
    "now": "clock.utc_now() / clock.msk_now()",
    "utcnow": "clock.utc_now()",
    "today": "clock.msk_today()",
    "fromtimestamp": "clock.from_timestamp()",
    "utcfromtimestamp": "clock.from_timestamp()",
    "get_event_loop": "asyncio.get_running_loop()",
}


def test_time_is_read_only_through_the_clock():
    found = []
    for rel, tree in _project_files():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in FORBIDDEN_CALLS:
                found.append(f"{rel}:{node.lineno} .{func.attr}() -> {FORBIDDEN_CALLS[func.attr]}")
            if (isinstance(func, ast.Name) and func.id in ("timedelta", "_td")
                    and any(k.arg == "hours" and isinstance(k.value, ast.Constant) and k.value.value in (3, -3)
                            for k in node.keywords)):
                found.append(f"{rel}:{node.lineno} timedelta(hours=3) -> clock.to_msk() / clock.msk_to_utc()")
    assert found == []


def test_sql_does_not_shift_to_moscow_by_hand():
    found = [f"{rel}:{node.lineno}" for rel, tree in _project_files() for node in ast.walk(tree)
             if isinstance(node, ast.Constant) and isinstance(node.value, str) and "+3 hours" in node.value]
    assert found == []


def test_log_time_is_utc():
    """#14: the log shows UTC because the bot says so, not because the server
    happens to be in UTC (log commands cut it by UTC)."""
    import logging
    import time as _time
    import main  # noqa: F401  (configures logging on import)
    assert logging.Formatter.converter is _time.gmtime
    record = logging.LogRecord("x", logging.INFO, "", 0, "m", None, None)
    record.created = 0.0                                    # 1970-01-01 00:00:00 UTC
    assert logging.Formatter("%(asctime)s").format(record).startswith("1970-01-01 00:00:00")
