""""Заменить" and "Удалить" on a slot that already went to the channel (13.10).

The admin looks at the plan, the slot's time comes, check_scheduled_posts
sends it and marks it done, and then the admin presses "Заменить" on the
screen that still shows it. Before, the published post was deleted
(reason replace) and the done slot pointed to a post that never went out. The
same with "Удалить" after "Нет подходящих постов", and an edited text went
nowhere without a word. Now they answer that the post is no longer in the plan
and show the plan without it. "Заменить" checks again
right before the write: the model may take a minute, and the slot can go out
while it thinks. The other side: check_scheduled_posts reads the due slots
first and sends them one by one, so it claims each slot (pending -> done in
one statement) and reads it again right before sending it.

Also #81: the AI filter without a verdict no longer logs "пропускаем без
проверки" for every caller - urgent posts and the pool refill wait. The plan
and "Заменить", which do let the post through, say so themselves.
"""
import asyncio
import sqlite3
import sys
import types
from datetime import UTC, datetime, timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
import scheduler.jobs as jobs  # noqa: E402
from database import db  # noqa: E402
from handlers.autopilot import SLOT_GONE  # noqa: E402
from fakes import Admin, FakeBot  # noqa: E402
from scheduler import autopilot_jobs as aj  # noqa: E402
from utils import ai_filter as af  # noqa: E402

CHELYABINSK, KALININGRAD = 4, 28          # 28 has no AI filter
DAY = "2030-01-01"


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def cities():
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT OR IGNORE INTO folders (id, name) VALUES (?, ?)",
                     [(CHELYABINSK, "Челябинск"), (KALININGRAD, "Калининград")])
    conn.commit()
    conn.close()


@pytest.fixture
def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


@pytest.fixture
def model(monkeypatch):
    """Passes every post; hooks run inside the check (the model is thinking)."""
    state = {"calls": [], "during": [], "down": False}

    async def fake_classify(text, *, folder_id, city="", source="", post_id=None, background=False):
        state["calls"].append(post_id)
        for hook in state["during"]:
            hook()
        if state["down"]:
            return {"passed": True, "reason": ""}
        return {"passed": True, "reason": "ок", "model": "m"}

    monkeypatch.setattr(af, "classify_post", fake_classify)
    monkeypatch.setattr(aj, "classify_post", fake_classify)
    return state


def post(folder_id, key, hours_ago=1, *, approved=True):
    db.add_post(post_id=key, source="vk", title="t", text=f"Новость {key} про жизнь города",
                url="u", author="a", folder_id=folder_id, published_at=_now() - timedelta(hours=hours_ago))
    row = db.get_post_by_source_id(key)
    if approved:
        db.set_ai_model(row["id"], "m")
    return row["id"]


def slot(post_id, folder_id=CHELYABINSK):
    return db.add_scheduled_post(post_id=post_id, channel_ids=["-501"], scheduled_at=datetime(2030, 1, 1, 9, 0),
                                 text=db.get_post_by_id(post_id)["text"], folder_id=folder_id)


def sent_out(sid):
    """check_scheduled_posts has sent the slot."""
    db.mark_scheduled_done(sid)
    db.mark_as_posted(db.get_scheduled_by_id(sid)["post_id"])


# --- the slot went out before the press -------------------------------------------------------

@pytest.mark.parametrize("folder_id", [CHELYABINSK, KALININGRAD])
def test_replace_on_a_sent_slot_keeps_the_published_post(admin, model, folder_id):
    published = post(folder_id, "published")
    spare = post(folder_id, "spare")
    sid = slot(published, folder_id)
    sent_out(sid)

    admin.press(f"ap_replace|{folder_id}|{sid}|0|{DAY}")

    assert db.get_post_by_id(published) is not None                 # not deleted
    assert db.get_scheduled_by_id(sid)["post_id"] == published
    assert not db.get_post_by_id(spare)["is_posted"]
    assert model["calls"] == []
    assert admin.bot.answers() == [SLOT_GONE]


def test_replace_on_a_removed_slot(admin, model):
    gone = post(CHELYABINSK, "gone")
    sid = slot(gone)
    db.cancel_scheduled(sid)

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    assert db.get_post_by_id(gone) is not None
    assert model["calls"] == []
    assert admin.bot.answers() == [SLOT_GONE]


def test_admin_sees_the_plan_without_the_sent_slot(admin, model):
    published = post(CHELYABINSK, "published")
    waiting = post(CHELYABINSK, "waiting")
    sid = slot(published)
    slot(waiting)
    sent_out(sid)

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    text, _ = admin.bot.last_screen()
    assert "пост 1/1" in str(text) and "Новость waiting" in str(text)


def test_slot_sent_while_the_model_checks_the_replacement(admin, model):
    """The checked posts ran out, the model checks one on the spot, and the
    slot goes out meanwhile."""
    published = post(CHELYABINSK, "published")
    unchecked = post(CHELYABINSK, "unchecked", approved=False)
    sid = slot(published)
    model["during"].append(lambda: sent_out(sid))

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    assert model["calls"] == [unchecked]
    assert db.get_post_by_id(published) is not None
    assert db.get_scheduled_by_id(sid)["post_id"] == published
    assert db.get_post_by_id(unchecked)["ai_model"] == "m"          # the verdict is kept for the pool
    assert admin.bot.answers() == [SLOT_GONE]


def test_replace_on_a_waiting_slot_still_works(admin, model):
    planned = post(CHELYABINSK, "planned")
    spare = post(CHELYABINSK, "spare", hours_ago=2)
    sid = slot(planned)

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    assert db.get_scheduled_by_id(sid)["post_id"] == spare
    assert db.get_post_by_id(planned) is None


def test_delete_without_replacement_on_a_sent_slot_keeps_the_post(admin, model):
    published = post(CHELYABINSK, "published")
    sid = slot(published)
    sent_out(sid)

    admin.press(f"confirm_del_slot|{sid}|{CHELYABINSK}|0|{DAY}")

    assert db.get_post_by_id(published) is not None
    assert admin.bot.answers() == [SLOT_GONE]


def test_delete_without_replacement_on_a_waiting_slot_still_works(admin, model):
    planned = post(CHELYABINSK, "planned")
    sid = slot(planned)

    admin.press(f"confirm_del_slot|{sid}|{CHELYABINSK}|0|{DAY}")

    assert db.get_post_by_id(planned) is None
    assert db.get_scheduled_by_id(sid)["status"] == "done"


def test_delete_from_the_today_screen_returns_to_the_today_screen(admin, model):
    planned = post(CHELYABINSK, "planned")
    other = post(CHELYABINSK, "other")
    sid = slot(planned)
    slot(other)

    admin.press(f"confirm_del_slot|{sid}|{CHELYABINSK}|0|{DAY}|today")

    _, buttons = admin.bot.last_screen()
    payloads = [b["payload"] for row in buttons for b in row if b.get("payload")]
    assert any(p.startswith("today_") for p in payloads)
    assert not any(p.startswith("ap_replace") for p in payloads)


def test_no_replacement_screen_keeps_the_today_screen_for_delete(admin, model):
    sid = slot(post(CHELYABINSK, "planned"))          # nothing else to offer

    admin.press(f"today_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    _, buttons = admin.bot.last_screen()
    payloads = [b["payload"] for row in buttons for b in row if b.get("payload")]
    assert f"confirm_del_slot|{sid}|{CHELYABINSK}|0|{DAY}|today" in payloads


def test_edit_of_a_slot_sent_meanwhile_is_not_applied_and_the_admin_is_told(admin, model):
    planned = post(CHELYABINSK, "planned")
    sid = slot(planned)
    admin.press(f"ap_edit|{sid}|{CHELYABINSK}|0|{DAY}")
    sent_out(sid)

    admin.say("Исправленный текст")

    assert db.get_scheduled_by_id(sid)["text"] == db.get_post_by_id(planned)["text"]
    assert any(SLOT_GONE in str(c[2]) for c in admin.bot.calls if c[0] == "send")


def test_edit_of_a_waiting_slot_still_works(admin, model):
    sid = slot(post(CHELYABINSK, "planned"))
    admin.press(f"ap_edit|{sid}|{CHELYABINSK}|0|{DAY}")

    admin.say("Исправленный текст")

    assert db.get_scheduled_by_id(sid)["text"] == "Исправленный текст"


# --- the scheduler sends what is in the slot now ------------------------------------------------

async def press_now(admin, payload):
    """A press that lands inside the running scheduler job (same event loop)."""
    await admin.dp._dispatch({
        "update_type": "message_callback",
        "callback": {"callback_id": f"cb-{payload}", "payload": payload, "user": {"user_id": 1}},
        "message": {"recipient": {"chat_id": 100}, "body": {"mid": "flow"}},
    })


def _due_slot(post_id, minutes_ago):
    return db.add_scheduled_post(post_id=post_id, channel_ids=["-501"],
                                 scheduled_at=_now() - timedelta(minutes=minutes_ago),
                                 text=db.get_post_by_id(post_id)["text"], folder_id=CHELYABINSK)


def test_slot_replaced_while_an_earlier_slot_is_being_sent(admin, model, monkeypatch):
    """Two slots are due in one minute; while the first is being sent, the
    admin replaces the second. The second goes out with what is in the slot
    now, not with the list read before the cycle. (The replacement first
    gets the post being sent - the newest; once it is published,
    replace_scheduled_by_post moves the slot on to the next one.)"""
    first = post(CHELYABINSK, "first")
    second = post(CHELYABINSK, "second")
    spare = post(CHELYABINSK, "spare", hours_ago=2)
    a = _due_slot(first, 2)
    b = _due_slot(second, 1)

    class AdminPressesMeanwhile(FakeBot):
        pressed = False

        async def send_message(self, chat_id, text, attachments=None, disable_link_preview=False, notify=True):
            if chat_id == -501 and not self.pressed:
                self.pressed = True
                await press_now(admin, f"ap_replace|{CHELYABINSK}|{b}|1|{DAY}")
            return await super().send_message(chat_id, text, attachments, disable_link_preview, notify)

    bot = AdminPressesMeanwhile()
    admin.bot = bot
    admin.dp = main._build_dispatcher(bot)
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    asyncio.run(jobs.check_scheduled_posts())

    sent = [str(c[2]) for c in bot.sends_to(-501)]
    assert len(sent) == 2 and "first" in sent[0] and "spare" in sent[1], sent
    assert db.get_scheduled_by_id(b)["post_id"] == spare
    assert db.get_post_by_id(spare)["is_posted"] == 1
    assert db.get_scheduled_by_id(a)["status"] == "done"


def test_slot_deleted_while_an_earlier_slot_is_being_sent(admin, model, monkeypatch):
    first = post(CHELYABINSK, "first")
    second = post(CHELYABINSK, "second")
    _due_slot(first, 2)
    b = _due_slot(second, 1)

    class AdminDeletesMeanwhile(FakeBot):
        pressed = False

        async def send_message(self, chat_id, text, attachments=None, disable_link_preview=False, notify=True):
            if chat_id == -501 and not self.pressed:
                self.pressed = True
                await press_now(admin, f"confirm_del_slot|{b}|{CHELYABINSK}|1|{DAY}|ap")
            return await super().send_message(chat_id, text, attachments, disable_link_preview, notify)

    bot = AdminDeletesMeanwhile()
    admin.bot = bot
    admin.dp = main._build_dispatcher(bot)
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    asyncio.run(jobs.check_scheduled_posts())

    sent = [str(c[2]) for c in bot.sends_to(-501)]
    assert len(sent) == 1 and "first" in sent[0]


# --- #81: who says "without a check" ----------------------------------------------------------

def test_filter_without_a_verdict_does_not_promise_to_let_the_post_through(monkeypatch, caplog):
    async def down(*a, **k):
        raise TimeoutError("ollama")

    monkeypatch.setattr(af, "_enqueue", down)
    result = asyncio.run(af.classify_post("Новость", folder_id=CHELYABINSK, city="Челябинск",
                                          source="срочные", post_id=7))

    assert "model" not in result
    [line] = [r.getMessage() for r in caplog.records if "[AI-фильтр]" in r.getMessage()]
    assert "вердикта нет" in line and "без проверки" not in line


def test_replace_says_it_goes_without_a_check(admin, model, caplog):
    sid = slot(post(CHELYABINSK, "planned"))
    unchecked = post(CHELYABINSK, "unchecked", approved=False)
    model["down"] = True

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|{DAY}")

    assert db.get_scheduled_by_id(sid)["post_id"] == unchecked
    assert any(f"пост {unchecked}: вердикта нет, замена идёт без проверки" in r.getMessage()
               for r in caplog.records)


def test_plan_says_it_goes_without_a_check(model, caplog):
    unchecked = post(CHELYABINSK, "unchecked", approved=False)
    model["down"] = True

    selected = asyncio.run(aj._build_plan(CHELYABINSK, 1, ["10:00"], "Челябинск"))

    assert [p["id"] for p in selected] == [unchecked]
    assert any(f"пост {unchecked}: вердикта нет, в план идёт без проверки" in r.getMessage()
               for r in caplog.records)
