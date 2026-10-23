"""A button press from the admin's side (max_api/press.py, owner's decision 23.10).

- The button stops spinning within ANSWER_AFTER, whatever the handler does and
  however slow MAX is; the press is answered exactly once.
- A second press while the first is handled is answered "busy" at once and
  does nothing; another admin is not held up; a failed or finished press
  frees the admin.
- MAX failing to take the answer does not break the action.
- A long action shows progress on the screen; a failure after that replaces
  the progress, not silence.
- Every press is measured: [PRESS], [PRESS_SLOW] when the screen did not
  change for SLOW_SCREEN.
- Polling handles events concurrently, as the webhook does.

The network is faked (FakeBot); the dispatcher and MaxBot.answer_callback are real.
"""
import asyncio
import logging

import pytest

import max_api.dispatcher as dispatcher_module
from fakes import CHAT, FakeBot
from max_api import MaxDispatcher, MaxNetworkError, press

ADMIN, OTHER_ADMIN = 1, 2


def callback(payload, user=ADMIN, cb="cb1", mid="screen"):
    return {"update_type": "message_callback",
            "callback": {"callback_id": cb, "payload": payload, "user": {"user_id": user},
                         "chat": {"chat_id": CHAT + user - ADMIN}},
            "message": {"recipient": {"chat_id": CHAT + user - ADMIN}, "body": {"mid": mid, "text": "Экран"}}}


def answers(bot):
    return [(c[1], c[2]) for c in bot.calls if c[0] == "answer"]


@pytest.fixture
def quick(monkeypatch):
    """Short limits so that a test waits milliseconds, not seconds."""
    monkeypatch.setattr(press, "ANSWER_AFTER", 0.02)
    monkeypatch.setattr(press, "SLOW_SCREEN", 0.1)


def setup(bot=None):
    bot = bot or FakeBot()
    bot.own.add("screen")
    return MaxDispatcher(bot), bot


# --- one answer, at once ---------------------------------------------------------------------

def test_a_quick_handler_answers_with_its_own_text():
    dp, bot = setup()

    @dp.on_callback("ap_city|")
    async def handler(update, bot):
        await bot.answer_callback(update.callback_id, "Сохранено")

    asyncio.run(dp._dispatch(callback("ap_city|7")))
    assert answers(bot) == [("cb1", "Сохранено")]


def test_a_handler_that_never_answers_is_answered_for_it():
    dp, bot = setup()

    @dp.on_callback("ap_city|")
    async def handler(update, bot):
        await bot.edit_message("screen", "Новый экран")

    asyncio.run(dp._dispatch(callback("ap_city|7")))
    assert answers(bot) == [("cb1", None)]


def test_a_slow_handler_does_not_keep_the_button_spinning(quick, caplog):
    dp, bot = setup()
    seen = {}

    @dp.on_callback("ap_rebuild|")
    async def handler(update, bot):
        await asyncio.sleep(0.1)                         # the model checks posts
        seen["answered before the end"] = answers(bot)
        await bot.answer_callback(update.callback_id, "План пересформирован")

    with caplog.at_level(logging.INFO, logger="max_api.press"):
        asyncio.run(dp._dispatch(callback("ap_rebuild|7")))
    assert seen["answered before the end"] == [("cb1", None)]         # empty, after ANSWER_AFTER
    assert answers(bot) == [("cb1", None)]                             # once
    late = [r for r in caplog.records if "[PRESS_LATE]" in r.getMessage()]
    assert late and late[0].levelno == logging.INFO and "too late" in late[0].getMessage()
    caplog.clear()                                                   # conftest fails a test that leaves it


def test_a_handler_answering_twice_is_a_mistake(caplog):
    """The second pop-up can never be shown: it is a WARNING, and conftest
    fails every test where a handler does it."""
    dp, bot = setup()

    @dp.on_callback("x")
    async def handler(update, bot):
        await bot.answer_callback(update.callback_id, "Начинаю")
        await bot.answer_callback(update.callback_id, "Готово")

    with caplog.at_level(logging.INFO, logger="max_api.press"):
        asyncio.run(dp._dispatch(callback("x")))
    assert answers(bot) == [("cb1", "Начинаю")]
    late = [r for r in caplog.records if "[PRESS_LATE]" in r.getMessage()]
    assert late[0].levelno == logging.WARNING and "answered twice" in late[0].getMessage()
    caplog.clear()


def test_the_answer_does_not_wait_for_max(quick):
    """MAX takes 0.3 s to take the answer: the screen is redrawn before that."""
    bot = FakeBot()
    bot.answer_delay = 0.3
    dp, bot = setup(bot)

    @dp.on_callback("ap_city|")
    async def handler(update, bot):
        await bot.answer_callback(update.callback_id)
        await bot.edit_message("screen", "Новый экран")

    asyncio.run(dp._dispatch(callback("ap_city|7")))
    kinds = [c[0] for c in bot.calls]
    assert kinds == ["edit", "answer"]                              # the screen first, MAX's answer later


def test_max_refusing_the_answer_does_not_break_the_action(caplog):
    bot = FakeBot()
    bot.answer_fault = TimeoutError()                               # 22.10: MAX did not answer for 60 s
    dp, bot = setup(bot)

    @dp.on_callback("ap_replace|")
    async def handler(update, bot):
        await bot.answer_callback(update.callback_id, "Пост заменён")
        await bot.edit_message("screen", "План с новым постом")

    with caplog.at_level(logging.WARNING, logger="max_api"):
        asyncio.run(dp._dispatch(callback("ap_replace|7|3")))
    assert ("edit", "screen", "План с новым постом", None) in bot.calls
    assert "Исключение в хэндлере" not in caplog.text
    assert "MAX did not take the answer" in caplog.text


# --- one press at a time ----------------------------------------------------------------------

def _two_presses(dp, first, second):
    async def both():
        task = asyncio.create_task(dp._dispatch(first))
        await asyncio.sleep(0.01)                                   # the first is being handled
        await dp._dispatch(second)
        await task
    asyncio.run(both())


def test_a_second_press_while_the_first_runs_is_answered_busy_and_dropped():
    dp, bot = setup()
    runs = []

    @dp.on_callback("urg_pub_confirm|")
    async def publish(update, bot):
        runs.append(update.callback_id)
        await asyncio.sleep(0.05)                                   # publishing

    _two_presses(dp, callback("urg_pub_confirm|5", cb="first"), callback("urg_pub_confirm|5", cb="second"))
    assert runs == ["first"]                                        # published once
    assert answers(bot)[0][0] == "second" and answers(bot)[0][1].startswith("⏳ Ещё выполняю предыдущее нажатие (0 с)")


def test_another_admin_is_not_held_up():
    dp, bot = setup()
    runs = []

    @dp.on_callback("ap_city|")
    async def handler(update, bot):
        runs.append(update.user_id)
        await asyncio.sleep(0.05)

    _two_presses(dp, callback("ap_city|1", cb="a"), callback("ap_city|1", user=OTHER_ADMIN, cb="b"))
    assert sorted(runs) == [ADMIN, OTHER_ADMIN]


def test_the_admin_is_free_again_after_a_press_and_after_a_failure(caplog):
    dp, bot = setup()
    runs = []

    @dp.on_callback("boom")
    async def boom(update, bot):
        raise ValueError("broken")

    @dp.on_callback("ok")
    async def ok(update, bot):
        runs.append(update.callback_id)

    with caplog.at_level(logging.ERROR, logger="max_api"):
        asyncio.run(dp._dispatch(callback("boom", cb="1")))
    asyncio.run(dp._dispatch(callback("ok", cb="2")))
    asyncio.run(dp._dispatch(callback("ok", cb="3")))
    assert runs == ["2", "3"]
    assert dp._pressing == {}


def test_text_messages_are_not_held_by_a_press():
    """An admin's message (a command, a text in a form) is not a press."""
    dp, bot = setup()
    got = []

    @dp.on_callback("slow")
    async def slow(update, bot):
        await asyncio.sleep(0.05)

    @dp.on_message("/start")
    async def start(update, bot):
        got.append("start")

    message = {"update_type": "message_created",
               "message": {"sender": {"user_id": ADMIN}, "recipient": {"chat_id": CHAT},
                           "body": {"mid": "m1", "text": "/start"}}}
    _two_presses(dp, callback("slow"), message)
    assert got == ["start"]


# --- a failure is told where the admin looks ------------------------------------------------------

def test_failure_before_the_answer_is_a_pop_up(caplog):
    dp, bot = setup()

    @dp.on_callback("boom")
    async def boom(update, bot):
        raise ValueError("broken")

    with caplog.at_level(logging.ERROR, logger="max_api"):
        asyncio.run(dp._dispatch(callback("boom")))
    assert answers(bot) == [("cb1", dispatcher_module.FAILURE_TEXT)]
    assert "ValueError: broken" in caplog.text and "Traceback" in caplog.text


def test_failure_after_progress_replaces_the_progress(quick, caplog):
    dp, bot = setup()

    @dp.on_callback("ap_rebuild|")
    async def rebuild(update, bot):
        await press.progress(bot, "Пересобираю план…")
        await asyncio.sleep(0.05)
        raise MaxNetworkError("Server disconnected")

    with caplog.at_level(logging.ERROR, logger="max_api"):
        asyncio.run(dp._dispatch(callback("ap_rebuild|7")))
    edits = [c[2] for c in bot.calls if c[0] == "edit"]
    assert edits == ["⏳ Пересобираю план…", dispatcher_module.FAILURE_TEXT]


def test_failure_after_a_late_answer_without_progress_is_a_message(quick, caplog):
    dp, bot = setup()

    @dp.on_callback("slow_boom")
    async def boom(update, bot):
        await asyncio.sleep(0.05)
        raise ValueError("broken")

    with caplog.at_level(logging.ERROR, logger="max_api"):
        asyncio.run(dp._dispatch(callback("slow_boom")))
    assert answers(bot) == [("cb1", None)]
    assert [(c[1], c[2]) for c in bot.calls if c[0] == "send"] == [(CHAT, dispatcher_module.FAILURE_TEXT)]


# --- progress ------------------------------------------------------------------------------------

def test_progress_shows_on_the_pressed_screen_without_buttons():
    dp, bot = setup()

    @dp.on_callback("ap_rebuild|")
    async def rebuild(update, bot):
        await press.progress(bot, "Пересобираю план…")
        await bot.edit_message("screen", "План готов")

    asyncio.run(dp._dispatch(callback("ap_rebuild|7")))
    assert [c[1:4] for c in bot.calls if c[0] == "edit"] == [
        ("screen", "⏳ Пересобираю план…", None), ("screen", "План готов", None)]   # media and buttons kept


def test_progress_outside_a_press_does_nothing():
    bot = FakeBot()
    asyncio.run(press.progress(bot, "Пересобираю план…"))
    assert bot.calls == []


def test_progress_that_max_refuses_does_not_stop_the_action(caplog):
    dp, bot = setup()
    done = []

    @dp.on_callback("x")
    async def handler(update, bot):
        update_mid = "gone"
        press.current().message_id = update_mid                       # the screen was deleted meanwhile
        await press.progress(bot, "Работаю")
        done.append(True)

    with caplog.at_level(logging.WARNING, logger="max_api.press"):
        asyncio.run(dp._dispatch(callback("x")))
    assert done == [True]
    assert "progress not shown" in caplog.text
    bot.denied.clear()                                              # refused on purpose: not the bot's message


# --- measured ------------------------------------------------------------------------------------

def test_every_press_is_measured_without_ids(caplog):
    dp, bot = setup()

    @dp.on_callback("ap_replace|")
    async def handler(update, bot):
        await bot.edit_message("screen", "Новый экран")

    with caplog.at_level(logging.INFO, logger="max_api.press"):
        asyncio.run(dp._dispatch(callback("ap_replace|19|7|0|2026-10-23")))
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("[PRESS] "))
    assert line.startswith("[PRESS] ap_replace answer=") and "screen=" in line and "|19|" not in line


def test_a_screen_that_did_not_change_in_time_is_slow(quick, caplog):
    dp, bot = setup()

    @dp.on_callback("ap_review|")
    async def handler(update, bot):
        await bot.send_message(chat_id=-501, text="пост в канал")       # not the admin's screen
        await asyncio.sleep(0.15)
        await bot.edit_message("screen", "Пост 2/5")

    with caplog.at_level(logging.INFO, logger="max_api.press"):
        asyncio.run(dp._dispatch(callback("ap_review|1|2026-10-23|1")))
    assert any(r.getMessage().startswith("[PRESS_SLOW] ap_review") for r in caplog.records)


def test_a_new_message_in_the_admins_chat_counts_as_the_screen(quick, caplog):
    dp, bot = setup()

    @dp.on_callback("menu")
    async def handler(update, bot):
        await bot.send_message(chat_id=CHAT, text="Меню")
        await asyncio.sleep(0.15)

    with caplog.at_level(logging.INFO, logger="max_api.press"):
        asyncio.run(dp._dispatch(callback("menu")))
    assert not any("[PRESS_SLOW]" in r.getMessage() for r in caplog.records)


# --- events side by side -----------------------------------------------------------------------

def test_polling_handles_events_side_by_side():
    """Before, polling awaited each event: one admin's long action held up the rest."""
    calls = {"n": 0}
    released = asyncio.Event

    class Polling(FakeBot):
        async def get_updates(self, marker=None, timeout=30, limit=100, types=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"updates": [callback("wait", cb="a"), callback("release", user=OTHER_ADMIN, cb="b")],
                        "marker": 1}
            await asyncio.sleep(1)
            return {"updates": []}

    async def scenario():
        gate = released()
        dp, bot = setup(Polling())
        finished = []

        @dp.on_callback("wait")
        async def wait(update, bot):
            await asyncio.wait_for(gate.wait(), 1)
            finished.append("wait")

        @dp.on_callback("release")
        async def release(update, bot):
            gate.set()

        task = asyncio.create_task(dp.start_polling(timeout=0))
        for _ in range(100):
            if finished:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return finished

    assert asyncio.run(scenario()) == ["wait"]


def test_a_callback_without_an_id_still_reaches_its_handler():
    dp, bot = setup()
    got = []

    @dp.on_callback("ap_city|")
    async def handler(update, bot):
        got.append(update.callback_data)

    raw = callback("ap_city|7")
    del raw["callback"]["callback_id"]
    asyncio.run(dp._dispatch(raw))
    assert got == ["ap_city|7"] and answers(bot) == []


# --- the transport limit ------------------------------------------------------------------------

def test_an_answer_has_its_own_short_limit(monkeypatch):
    """A press's answer gives up after ANSWER_TIMEOUT, not the session's 60 s."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from max_api import MaxBot

    async def scenario():
        async def slow(request):
            await asyncio.sleep(1)
            return web.json_response({"success": True})
        app = web.Application()
        app.router.add_post("/answers", slow)
        server = TestServer(app)
        await server.start_server()
        try:
            async with MaxBot("tok", base_url=str(server.make_url("")).rstrip("/")) as bot:
                with pytest.raises(TimeoutError):
                    await bot.send_answer("cb1", timeout=0.1)
        finally:
            await server.close()
    asyncio.run(scenario())


def test_progress_that_max_is_slow_to_show_does_not_hold_the_action(monkeypatch, caplog):
    monkeypatch.setattr(press, "PROGRESS_TIMEOUT", 0.02)
    dp, bot = setup()
    real_edit = bot.edit_message
    order = []

    async def slow_edit(message_id, text, attachments=None, timeout=None):
        if text.startswith("⏳"):
            await asyncio.sleep(0.3)                                # MAX hangs on it
        result = await real_edit(message_id, text, attachments, timeout)
        order.append(text)                                          # the order in which MAX applied them
        return result
    monkeypatch.setattr(bot, "edit_message", slow_edit)

    @dp.on_callback("ap_rebuild|")
    async def rebuild(update, bot):
        await press.progress(bot, "Пересобираю план…")
        await bot.edit_message("screen", "План готов")

    with caplog.at_level(logging.WARNING, logger="max_api.press"):
        asyncio.run(dp._dispatch(callback("ap_rebuild|7")))
    # The action went on after PROGRESS_TIMEOUT, and its result was not
    # overtaken by the late "⏳": the admin ends with the result.
    assert order == ["⏳ Пересобираю план…", "План готов"]
    assert "progress not shown in" in caplog.text


def test_an_edit_of_the_pressed_screen_counts_as_the_screen(quick, caplog):
    dp, bot = setup()

    @dp.on_callback("ap_review|")
    async def handler(update, bot):
        await bot.edit_message("screen", "Пост 2/5")
        await asyncio.sleep(0.15)                                   # the rest takes long, the admin already sees it

    with caplog.at_level(logging.INFO, logger="max_api.press"):
        asyncio.run(dp._dispatch(callback("ap_review|1|2026-10-23|1")))
    assert not any("[PRESS_SLOW]" in r.getMessage() for r in caplog.records)


def test_progress_without_a_screen_message_edits_nothing():
    dp, bot = setup()

    @dp.on_callback("x")
    async def handler(update, bot):
        await press.progress(bot, "Работаю")

    raw = callback("x")
    del raw["message"]["body"]["mid"]
    asyncio.run(dp._dispatch(raw))
    assert [c for c in bot.calls if c[0] == "edit"] == []


# --- review 23.10 -------------------------------------------------------------------------

WAY_OUT = [[{"type": "callback", "text": "◀ Главное меню", "payload": "back_to_main_menu"}]]


def setup_with_way_out():
    bot = FakeBot()
    bot.own.add("screen")
    return MaxDispatcher(bot, way_out=WAY_OUT), bot


def _buttons(attachments):
    return [b["payload"] for att in attachments or [] if att.get("type") == "inline_keyboard"
            for row in att["payload"]["buttons"] for b in row]


def test_a_quick_failure_after_progress_leaves_the_screen_with_a_way_out(caplog):
    """The rebuild fails within ANSWER_AFTER, after "⏳": a pop-up, and the
    screen no longer says "⏳" without buttons."""
    dp, bot = setup_with_way_out()

    @dp.on_callback("ap_rebuild|")
    async def rebuild(update, bot):
        await press.progress(bot, "Пересобираю план…")
        raise ValueError("database is locked")

    with caplog.at_level(logging.ERROR, logger="max_api"):
        asyncio.run(dp._dispatch(callback("ap_rebuild|7")))
    assert answers(bot) == [("cb1", dispatcher_module.FAILURE_TEXT)]
    last = [c for c in bot.calls if c[0] == "edit"][-1]
    assert last[2] == dispatcher_module.FAILURE_TEXT and _buttons(last[3]) == ["back_to_main_menu"]


def test_progress_nobody_replaced_gets_a_way_out(caplog):
    dp, bot = setup_with_way_out()

    @dp.on_callback("x")
    async def forgetful(update, bot):
        await press.progress(bot, "Работаю")
        try:
            await bot.edit_message("gone", "результат")                 # the redraw failed
        except Exception:
            pass

    with caplog.at_level(logging.WARNING, logger="max_api"):
        asyncio.run(dp._dispatch(callback("x")))
    last = [c for c in bot.calls if c[0] == "edit"][-1]
    assert last[2] == dispatcher_module.DONE_TEXT and _buttons(last[3]) == ["back_to_main_menu"]
    assert "[PRESS_STUCK]" in caplog.text
    bot.denied.clear()


def test_a_redrawn_screen_is_left_alone():
    dp, bot = setup_with_way_out()

    @dp.on_callback("x")
    async def handler(update, bot):
        await press.progress(bot, "Работаю")
        await bot.edit_message("screen", "Готовый экран")

    asyncio.run(dp._dispatch(callback("x")))
    assert [c[2] for c in bot.calls if c[0] == "edit"] == ["⏳ Работаю", "Готовый экран"]


def test_a_failure_after_the_answer_comes_as_a_message_with_a_way_out(quick, caplog):
    dp, bot = setup_with_way_out()

    @dp.on_callback("slow_boom")
    async def boom(update, bot):
        await asyncio.sleep(0.05)
        raise ValueError("broken")

    with caplog.at_level(logging.ERROR, logger="max_api"):
        asyncio.run(dp._dispatch(callback("slow_boom")))
    sent = [c for c in bot.calls if c[0] == "send"]
    assert sent[0][2] == dispatcher_module.FAILURE_TEXT and _buttons(sent[0][3]) == ["back_to_main_menu"]


def test_another_screen_of_the_same_admin_is_not_held_up():
    """A plan is being rebuilt on one message; the admin opens /start and
    presses in the fresh menu - it works."""
    dp, bot = setup()
    bot.own.add("menu")
    runs = []

    @dp.on_callback("slow")
    async def slow(update, bot):
        await asyncio.sleep(0.05)
        runs.append("slow")

    @dp.on_callback("menu")
    async def menu(update, bot):
        runs.append("menu")

    _two_presses(dp, callback("slow", cb="a", mid="screen"), callback("menu", cb="b", mid="menu"))
    assert runs == ["menu", "slow"]


def test_a_press_still_running_is_reported_and_the_screen_freed_at_last(monkeypatch, caplog):
    monkeypatch.setattr(press, "STUCK_AFTER", 0.02)
    monkeypatch.setattr(press, "RELEASE_AFTER", 0.05)
    dp, bot = setup()
    runs = []

    @dp.on_callback("hang")
    async def hang(update, bot):
        runs.append(update.callback_id)
        await asyncio.sleep(0.1)                                    # an upload that does not end

    async def scenario():
        first = asyncio.create_task(dp._dispatch(callback("hang", cb="1")))
        await asyncio.sleep(0.07)                                   # after RELEASE_AFTER
        await dp._dispatch(callback("hang", cb="2"))
        await first

    with caplog.at_level(logging.WARNING, logger="max_api"):
        asyncio.run(scenario())
    assert runs == ["1", "2"]
    stuck = [r for r in caplog.records if "[PRESS_STUCK]" in r.getMessage()]
    assert any(r.levelno == logging.WARNING for r in stuck) and any(r.levelno == logging.ERROR for r in stuck)
    assert dp._pressing == {}


def test_two_admins_really_run_side_by_side():
    dp, bot = setup()
    finished = []

    @dp.on_callback("slow")
    async def slow(update, bot):
        await asyncio.sleep(0.1)
        finished.append(update.user_id)

    @dp.on_callback("quick")
    async def quick_one(update, bot):
        finished.append(update.user_id)

    _two_presses(dp, callback("slow"), callback("quick", user=OTHER_ADMIN, cb="b"))
    assert finished == [OTHER_ADMIN, ADMIN]                         # the second did not wait for the first


def test_the_session_limit_still_applies_without_an_own_one():
    """Review 23.10: passing timeout=None to aiohttp removed every limit."""
    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from max_api import MaxBot

    async def scenario():
        async def slow(request):
            await asyncio.sleep(1)
            return web.json_response({"success": True})
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", slow)
        server = TestServer(app)
        await server.start_server()
        try:
            async with MaxBot("tok", base_url=str(server.make_url("")).rstrip("/")) as bot:
                bot._http._session._timeout = aiohttp.ClientTimeout(total=0.1)   # instead of 60 s
                with pytest.raises(TimeoutError):
                    await bot.get_me()
        finally:
            await server.close()
    asyncio.run(scenario())


def test_a_message_to_the_admins_dialog_by_user_id_counts_as_the_screen(quick, caplog):
    """A callback without a chat: handlers send to chat_id=user_id."""
    dp, bot = setup()

    @dp.on_callback("menu")
    async def handler(update, bot):
        await bot.send_message(chat_id=ADMIN, text="Меню")
        await asyncio.sleep(0.15)

    raw = callback("menu")
    del raw["callback"]["chat"]
    del raw["message"]["recipient"]
    with caplog.at_level(logging.INFO, logger="max_api.press"):
        asyncio.run(dp._dispatch(raw))
    assert not any("[PRESS_SLOW]" in r.getMessage() for r in caplog.records)


def test_progress_max_refused_leaves_the_old_screen_alone(caplog):
    """MAX did not take the "⏳": the old screen still has its buttons, nothing to fix."""
    dp, bot = setup_with_way_out()

    @dp.on_callback("x")
    async def handler(update, bot):
        press.current().message_id = "foreign"                     # MAX refuses to edit it
        await press.progress(bot, "Работаю")

    with caplog.at_level(logging.WARNING, logger="max_api"):
        asyncio.run(dp._dispatch(callback("x")))
    assert [c for c in bot.calls if c[0] == "edit"] == []
    assert "[PRESS_STUCK]" not in caplog.text
    bot.denied.clear()


def test_maxbot_waits_for_the_progress_before_changing_the_screen():
    """The real client, a slow MAX: the result reaches MAX after the "⏳"."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from max_api import MaxBot

    async def scenario():
        order = []

        async def messages(request):
            body = await request.json()
            if body["text"].startswith("⏳"):
                await asyncio.sleep(0.3)
            order.append(body["text"])
            return web.json_response({"success": True})
        app = web.Application()
        app.router.add_put("/messages", messages)
        async def answers(request):
            return web.json_response({"success": True})
        app.router.add_post("/answers", answers)
        server = TestServer(app)
        await server.start_server()
        try:
            async with MaxBot("tok", base_url=str(server.make_url("")).rstrip("/")) as bot:
                monkey = press.PROGRESS_TIMEOUT
                press.PROGRESS_TIMEOUT = 0.02
                try:
                    dp = MaxDispatcher(bot)

                    @dp.on_callback("x")
                    async def handler(update, bot):
                        await press.progress(bot, "Работаю")
                        await bot.edit_message("screen", "Итог")

                    await dp._dispatch(callback("x"))
                finally:
                    press.PROGRESS_TIMEOUT = monkey
        finally:
            await server.close()
        return order
    assert asyncio.run(scenario()) == ["⏳ Работаю", "Итог"]


def test_the_bot_gives_a_stuck_screen_the_main_menu():
    import sys
    import types
    sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))
    import main
    dp = main._build_dispatcher(FakeBot())
    assert [b["payload"] for row in dp.way_out for b in row] == ["back_to_main_menu"]


def test_a_failure_after_the_action_was_done_keeps_what_was_done(caplog):
    dp, bot = setup_with_way_out()

    @dp.on_callback("x")
    async def handler(update, bot):
        await press.progress(bot, "Открываю план…", result="✅ Пост заменён")
        raise RuntimeError("database is locked")

    with caplog.at_level(logging.ERROR, logger="max_api"):
        asyncio.run(dp._dispatch(callback("x")))
    last = [c for c in bot.calls if c[0] == "edit"][-1]
    assert last[2].startswith("✅ Пост заменён") and dispatcher_module.NEXT_SCREEN_FAILED in last[2]
    assert _buttons(last[3]) == ["back_to_main_menu"]
    assert answers(bot)[0][1].startswith("✅ Пост заменён")         # the pop-up does not say "failed" either


def test_a_released_late_handler_does_not_touch_the_screen(monkeypatch, caplog):
    monkeypatch.setattr(press, "STUCK_AFTER", 10)
    monkeypatch.setattr(press, "RELEASE_AFTER", 0.05)
    dp, bot = setup_with_way_out()

    @dp.on_callback("hang")
    async def hang(update, bot):
        await press.progress(bot, "Работаю")
        await asyncio.sleep(0.15)

    @dp.on_callback("menu")
    async def menu(update, bot):
        await bot.edit_message("screen", "МЕНЮ")

    async def scenario():
        first = asyncio.create_task(dp._dispatch(callback("hang", cb="1")))
        await asyncio.sleep(0.08)
        await dp._dispatch(callback("menu", cb="2"))
        await first

    with caplog.at_level(logging.ERROR, logger="max_api"):
        asyncio.run(scenario())
    assert [c[2] for c in bot.calls if c[0] == "edit"][-1] == "МЕНЮ"
