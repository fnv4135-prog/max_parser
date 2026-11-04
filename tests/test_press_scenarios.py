"""How admins really press, through the whole bot (main._build_dispatcher).

- A nervous triple tap on "Заменить" while the model checks: one replacement,
  one post deleted, the other taps answered "busy".
- Taps on "След." while the plan screen is still loading: the first one
  works, the others do not jump the plan ahead.
- After the action the admin presses again and it works.
- Two admins at once: neither waits for the other.
- A button on an old screen (the slot went out meanwhile): the plan without it,
  the reason on top.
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
from fakes import BOT_MESSAGE, CHAT, Admin, FakeBot  # noqa: E402
from handlers.autopilot import SLOT_GONE  # noqa: E402
from scheduler import autopilot_jobs as aj  # noqa: E402
from utils import ai_filter as af  # noqa: E402

CHELYABINSK = 4
DAY = "2030-01-01"
ADMIN, SECOND = 1, 2


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def city(monkeypatch):
    conn = sqlite3.connect(db.db_path)
    conn.execute("INSERT OR IGNORE INTO folders (id, name) VALUES (?, 'Челябинск')", (CHELYABINSK,))
    conn.commit()
    conn.close()
    import config
    import handlers._kb as kb
    monkeypatch.setattr(kb, "ADMIN_IDS", [ADMIN, SECOND])
    monkeypatch.setattr(config, "ADMIN_IDS", [ADMIN, SECOND])


@pytest.fixture
def slow_model(monkeypatch):
    """The model takes 50 ms per post and passes it."""
    calls = []

    async def classify(text, *, settings, source="", post_id=None, background=False):
        calls.append(post_id)
        await asyncio.sleep(0.05)
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}
    monkeypatch.setattr(af, "classify_post", classify)
    monkeypatch.setattr(aj, "classify_post", classify)
    return calls


def post(key, *, approved=False, hours_ago=1):
    db.add_post(post_id=key, source="vk", title="t",
                text=f"Новость {key} про жизнь города — подробности о том, что произошло сегодня",
                url="u", author="a", folder_id=CHELYABINSK, published_at=_now() - timedelta(hours=hours_ago))
    pid = db.get_post_by_source_id(key)["id"]
    if approved:
        db.set_ai_model(pid, "m")
    return pid


def slot(pid, hour=9):
    return db.add_scheduled_post(post_id=pid, channel_ids=["-501"], scheduled_at=datetime(2030, 1, 1, hour, 0),
                                 text=db.get_post_by_id(pid)["text"], folder_id=CHELYABINSK)


def tap(payload, cb, user=ADMIN):
    return {"update_type": "message_callback",
            "callback": {"callback_id": cb, "payload": payload, "user": {"user_id": user}},
            "message": {"recipient": {"chat_id": CHAT + user - ADMIN}, "body": {"mid": BOT_MESSAGE}}}


def run_taps(dp, taps, gap=0.01):
    async def scenario():
        tasks = []
        for raw in taps:
            tasks.append(asyncio.create_task(dp._dispatch(raw)))
            await asyncio.sleep(gap)
        await asyncio.gather(*tasks)
    asyncio.run(scenario())


def answered(bot):
    return {c[1]: c[2] for c in bot.calls if c[0] == "answer"}


def test_triple_tap_on_replace_replaces_once(slow_model):
    planned = post("planned", approved=True)
    post("fresh1")
    post("fresh2", hours_ago=2)
    sid = slot(planned)
    admin = Admin(FakeBot(), build=main._build_dispatcher)

    payload = f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}"
    run_taps(admin.dp, [tap(payload, "t1"), tap(payload, "t2"), tap(payload, "t3")])

    assert len(slow_model) == 1                                     # the model checked one post
    assert db.get_post_by_id(planned) is None                       # the old post deleted once
    replaced_with = db.get_scheduled_by_id(sid)["post_id"]
    assert db.get_post_by_id(replaced_with) is not None             # and the new one is not deleted again
    answers = answered(admin.bot)
    assert answers["t2"].startswith("⏳ Ещё выполняю") and answers["t3"].startswith("⏳ Ещё выполняю")
    assert [str(c[2]) for c in admin.bot.calls if c[0] == "edit"][-1].startswith("✅ Пост заменён")


def test_taps_on_next_while_the_screen_loads_do_not_jump_ahead(monkeypatch):
    for i in range(5):
        slot(post(f"p{i}", approved=True), hour=9 + i)
    bot = FakeBot()
    admin = Admin(bot, build=main._build_dispatcher)
    real_edit = bot.edit_message

    async def slow_edit(message_id, text, attachments=None, timeout=None):
        await asyncio.sleep(0.05)                                   # MAX shows the screen slowly
        return await real_edit(message_id, text, attachments, timeout)
    monkeypatch.setattr(bot, "edit_message", slow_edit)

    payload = f"ap_review|{CHELYABINSK}|{DAY}|1"
    run_taps(admin.dp, [tap(payload, "n1"), tap(payload, "n2"), tap(payload, "n3")])

    shown = [str(c[2]) for c in bot.calls if c[0] == "edit"]
    assert len(shown) == 1 and "пост 2/5" in shown[0]
    assert answered(bot)["n2"].startswith("⏳ Ещё выполняю")

    admin.press(f"ap_review|{CHELYABINSK}|{DAY}|2")                  # done: the next press works
    assert "пост 3/5" in [str(c[2]) for c in bot.calls if c[0] == "edit"][-1]


def test_two_admins_do_not_wait_for_each_other(slow_model):
    planned = post("planned", approved=True)
    post("fresh")
    sid = slot(planned)
    other = slot(post("other", approved=True), hour=12)
    bot = FakeBot()
    admin = Admin(bot, build=main._build_dispatcher)

    run_taps(admin.dp, [tap(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}", "a1"),
                        tap(f"ap_review|{CHELYABINSK}|{DAY}|1", "b1", user=SECOND)])

    answers = answered(bot)
    assert not str(answers.get("b1")).startswith("⏳") and not str(answers.get("a1")).startswith("⏳")
    assert db.get_scheduled_by_id(other)["status"] == "pending"


def test_a_button_on_an_old_screen_shows_why_nothing_happened():
    planned = post("planned", approved=True)
    post("spare", approved=True)
    sid = slot(planned)
    assert db.claim_slot(sid, _now()) and db.finish_slot(sid, "sent")    # it went out meanwhile
    admin = Admin(FakeBot(), build=main._build_dispatcher)

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    last = [str(c[2]) for c in admin.bot.calls if c[0] == "edit"][-1]
    assert last.startswith(f"⚠️ {SLOT_GONE}")
    assert admin.bot.answers() == [SLOT_GONE]
    assert db.get_post_by_id(planned) is not None
