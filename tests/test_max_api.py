"""The MAX client package (#21): events, both ways of receiving them, HTTP.

MAX itself is replaced by a small real aiohttp server on localhost, so the
client's real HTTP code runs: requests, answers, errors, retries. The webhook is
served by the dispatcher's own aiohttp application.
"""
import asyncio
import logging
import sys
import types

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import max_api  # noqa: E402
from max_api import (MAX_TEXT_LIMIT, Markup, MaxAPIError, MaxBot, MaxDispatcher, MaxNetworkError,  # noqa: E402
                     Update, fit_text, message_id_of)
from max_api import transport  # noqa: E402


def run(coro):
    return asyncio.run(coro)


CALLBACK = {
    "update_type": "message_callback",
    "callback": {"callback_id": "cb1", "payload": "ap_review|19|2026-10-08|2",
                 "user": {"user_id": 7}, "chat": {"chat_id": 100}},
    "message": {"recipient": {"chat_id": 100}, "sender": {"user_id": 999},
                "body": {"mid": "botmsg", "text": "План"}},
}
MESSAGE = {
    "update_type": "message_created",
    "message": {"recipient": {"chat_id": 100}, "sender": {"user_id": 7},
                "body": {"mid": 55, "text": "/start now",
                         "markup": [{"type": "strong", "from": 0, "length": 6}],
                         "attachments": [{"type": "image", "payload": {"token": "t"}},
                                         {"type": "inline_keyboard", "payload": {}}]}},
}


# --- Update ------------------------------------------------------------------------------

def test_button_press_is_parsed():
    u = Update.parse(CALLBACK)
    assert (u.type, u.user_id, u.chat_id, u.message_id) == ("message_callback", 7, 100, "botmsg")
    assert (u.callback_id, u.callback_data) == ("cb1", "ap_review|19|2026-10-08|2")
    assert u.user_id != 999                       # who pressed, not who sent the message (the bot)


def test_message_is_parsed():
    u = Update.parse(MESSAGE)
    assert (u.type, u.user_id, u.chat_id, u.message_id, u.text) == ("message_created", 7, 100, "55", "/start now")
    assert u.markup == [{"type": "strong", "from": 0, "length": 6}]
    assert u.attachments == [{"type": "image", "payload": {"token": "t"}}]      # media only, no keyboard
    assert u.raw is MESSAGE


def test_empty_event_has_no_values():
    u = Update.parse({"update_type": "bot_started"})
    assert (u.user_id, u.chat_id, u.message_id, u.callback_id, u.text, u.markup, u.attachments) == \
        (None, None, None, None, "", None, [])


def test_callback_chat_comes_from_the_callback_when_the_message_has_none():
    raw = {"update_type": "message_callback", "callback": {"chat": {"chat_id": 5}, "user": {"user_id": 1}}}
    assert Update.parse(raw).chat_id == 5


def test_message_id_of_a_reply():
    assert message_id_of({"message": {"body": {"mid": 12}}}) == "12"
    assert message_id_of({}) is None and message_id_of(None) is None


def test_the_names_the_bot_imports_exist():
    for name in max_api.__all__:
        assert getattr(max_api, name)


# --- dispatcher ----------------------------------------------------------------------------

def dispatcher():
    bot = types.SimpleNamespace(answered=[], sent=[])

    async def send_answer(cb_id, text=None, timeout=None):
        bot.answered.append((cb_id, text))

    async def send_message(chat_id, text, **kwargs):
        bot.sent.append((chat_id, text))
    bot.send_answer, bot.send_message = send_answer, send_message
    return MaxDispatcher(bot), bot


def test_handler_gets_an_update_and_the_first_match_wins():
    dp, _ = dispatcher()
    got = []

    @dp.on_callback("ap_review|")
    async def review(update, bot):
        got.append(("review", update.callback_data))

    @dp.on_callback("ap_")
    async def other(update, bot):
        got.append("other")

    @dp.on_message("/start")
    async def start(update, bot):
        got.append(("start", update.text))

    run(dp._dispatch(CALLBACK))
    run(dp._dispatch(MESSAGE))
    assert got == [("review", "ap_review|19|2026-10-08|2"), ("start", "/start now")]


def test_late_event_is_logged_with_its_delay(caplog, monkeypatch):
    """[MAX_DELAY] (#81): a slow button - MAX or the bot."""
    import max_api.dispatcher as dispatcher_module
    monkeypatch.setattr(dispatcher_module.time, "time", lambda: 1_000_000.0)
    dp, _ = dispatcher()
    with caplog.at_level(logging.WARNING, logger="max_api"):
        run(dp._dispatch({**CALLBACK, "timestamp": 1_000_000_000 - 5_500}))     # 5.5 s late
        run(dp._dispatch({**CALLBACK, "timestamp": 1_000_000_000 - 1_000}))     # 1 s: normal
        run(dp._dispatch({**CALLBACK, "timestamp": "nonsense"}))
        run(dp._dispatch(CALLBACK))                                              # no timestamp
    delays = [r.getMessage() for r in caplog.records if "[MAX_DELAY]" in r.getMessage()]
    assert delays == ["[MAX_DELAY] message_callback пришло через 5.5 с после создания (user=7)"]


def test_command_is_a_whole_word_and_catch_all_handlers_go_in_order():
    dp, _ = dispatcher()
    got = []

    @dp.on_message("/start")
    async def start(update, bot):
        got.append("start")

    @dp.on_message()
    async def first(update, bot):
        got.append("first")
        return False

    @dp.on_message()
    async def second(update, bot):
        got.append("second")
        return True

    @dp.on_message()
    async def third(update, bot):
        got.append("third")

    run(dp._dispatch({**MESSAGE, "message": {**MESSAGE["message"], "body": {"text": "/startx"}}}))
    assert got == ["first", "second"]


def test_failing_handler_is_logged_and_the_admin_is_told(caplog):
    import max_api.dispatcher as dispatcher_module
    dp, bot = dispatcher()

    @dp.on_callback()
    async def boom(update, bot):
        raise ValueError("broken")

    @dp.on_message()
    async def boom2(update, bot):
        raise ValueError("broken too")

    with caplog.at_level(logging.ERROR, logger="max_api"):
        run(dp._dispatch(CALLBACK))
        run(dp._dispatch(MESSAGE))
    assert bot.answered == [("cb1", dispatcher_module.FAILURE_TEXT)]
    assert bot.sent and bot.sent[0][0] == 100
    assert "ValueError: broken" in caplog.text and "Traceback" in caplog.text


# --- webhook: the dispatcher's own application ------------------------------------------------

async def _webhook(secret, requests):
    dp, _ = dispatcher()
    got = []

    @dp.on_callback("ap_")
    async def review(update, bot):
        got.append(update.user_id)

    client = TestClient(TestServer(dp.webhook_app("/webhook", secret)))
    await client.start_server()
    try:
        statuses = []
        for headers, data in requests:
            resp = await client.post("/webhook", headers=headers, data=data)
            statuses.append(resp.status)
        for _ in range(50):                 # handled in the background
            if dp._tasks:
                await asyncio.sleep(0.01)
        return statuses, got, dp
    finally:
        await client.close()


def test_webhook_takes_an_event_and_handles_it():
    import json
    statuses, got, dp = run(_webhook("s3cret", [
        ({"X-Max-Bot-Api-Secret": "s3cret", "Content-Type": "application/json"}, json.dumps(CALLBACK)),
    ]))
    assert statuses == [200] and got == [7] and not dp._tasks


def test_webhook_refuses_a_wrong_secret_and_broken_json():
    import json
    statuses, got, _ = run(_webhook("s3cret", [
        ({"X-Max-Bot-Api-Secret": "wrong"}, json.dumps(CALLBACK)),
        ({"X-Max-Bot-Api-Secret": "s3cret"}, "{not json"),
    ]))
    assert statuses == [403, 400] and got == []


# --- a fake MAX on localhost ------------------------------------------------------------------

class FakeMax:
    """The MAX API as far as these tests need it; records every request."""

    def __init__(self):
        self.requests = []
        self.updates = [[CALLBACK], []]
        self.limited = 0              # 429 answers to give before a normal one
        self.upload_reply = None      # the upload server's answer; None - a video's one

    async def handle(self, request):
        body = await request.text()
        self.requests.append((request.method, request.path, dict(request.query), body,
                              request.headers.get("Authorization")))
        if self.limited:
            self.limited -= 1
            return web.Response(status=429, headers={"Retry-After": "0"})
        if request.path == "/updates":
            batch = self.updates.pop(0) if self.updates else []
            return web.json_response({"updates": batch, "marker": 41 + len(self.requests)})
        if request.path == "/broken":
            return web.Response(text="<html>oops</html>", status=502)
        if request.path == "/uploads":
            return web.json_response({"url": str(request.url.with_path("/upload-server")), "token": "vtok"})
        if request.path == "/upload-server":
            if self.upload_reply:
                return await self.upload_reply(request)
            return web.Response(text="<retval>1</retval>")      # not JSON: a video's answer is ignored
        if request.path == "/messages" and request.method == "POST":
            return web.json_response({"message": {"body": {"mid": "m1"}}})
        if request.path == "/messages" and request.method == "PUT":
            return web.json_response({"success": True})
        if request.path == "/me":
            return web.json_response({"user_id": 1, "username": "bot"})
        if request.path == "/answers":
            return web.json_response({"success": True})
        return web.json_response({"code": "not.found", "message": "no such method"}, status=404)


async def _with_max(test):
    fake = FakeMax()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", fake.handle)
    server = TestServer(app)
    await server.start_server()
    bot = MaxBot("tok", base_url=str(server.make_url("")).rstrip("/"))
    await bot.start()
    try:
        return await test(bot, fake)
    finally:
        await bot.close()
        await server.close()


def test_polling_takes_events_and_passes_the_marker_on():
    async def test(bot, fake):
        dp = MaxDispatcher(bot)
        got = []

        @dp.on_callback("ap_")
        async def review(update, bot):
            got.append(update.callback_id)

        task = asyncio.create_task(dp.start_polling(timeout=0, allowed_types=["message_callback"]))
        for _ in range(100):
            if len(fake.requests) >= 3:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return got, fake.requests
    got, requests = run(_with_max(test))
    assert got == ["cb1"]
    first, second = requests[0][2], requests[1][2]
    assert first == {"timeout": "0", "limit": "100", "types": "message_callback"}
    assert second["marker"] == "42"                          # the marker of the first answer
    assert requests[0][4] == "tok"                           # authorized by the token


def test_send_message_body_and_reply():
    async def test(bot, fake):
        reply = await bot.send_message(chat_id=-501, text="Пост", attachments=[{"type": "image"}], notify=False)
        return reply, fake.requests[0]
    reply, (method, path, query, body, _) = run(_with_max(test))
    import json
    assert (method, path, query) == ("POST", "/messages", {"chat_id": "-501"})
    assert json.loads(body) == {"text": "Пост", "attachments": [{"type": "image"}], "notify": False}
    assert message_id_of(reply) == "m1"


def test_plain_or_html_is_the_type_of_the_text(caplog):
    """A str is plain text: "a < b & c" reaches the reader as typed. A Markup
    is HTML. A str with tags still goes as plain, and the mistake is logged."""
    async def test(bot, fake):
        await bot.send_message(chat_id=1, text="a < b & c")
        await bot.edit_message("m1", Markup("<b>{}</b>").format("a<b>c"))
        await bot.send_message(chat_id=1, text="<b>Заголовок</b>")
        return [json.loads(r[3]) for r in fake.requests]
    import json
    with caplog.at_level(logging.WARNING, logger="max_api"):
        plain, html, mistake = run(_with_max(test))
    assert plain == {"text": "a < b & c", "notify": True}
    assert html == {"text": "<b>a&lt;b&gt;c</b>", "format": "html"}
    assert mistake == {"text": "<b>Заголовок</b>", "notify": True}
    warned = [r.getMessage() for r in caplog.records if "[MAX_TEXT]" in r.getMessage()]
    assert len(warned) == 1 and "Заголовок" in warned[0]
    caplog.clear()                                           # provoked on purpose (conftest)


def test_an_over_long_html_text_is_cut_and_sent_as_plain_text():
    """Cutting HTML could split a tag, so the text is cut: and sent as text,
    or "a &lt; b" unescaped by the cut would reach MAX as broken HTML."""
    long = Markup("<b>a &lt; b</b>\n\n") + "я" * 5000
    assert fit_text(long) == ("a < b\n\n" + "я" * 5000)[:MAX_TEXT_LIMIT]

    async def test(bot, fake):
        await bot.send_message(chat_id=1, text=long)
        return json.loads(fake.requests[0][3])
    import json
    body = run(_with_max(test))
    assert "format" not in body and body["text"].startswith("a < b\n\nя")


@pytest.mark.parametrize("html", [
    Markup('<a href="https://max.ru/join/' + "a" * 40 + '">x</a>') * 60 + "😀" * 2500,   # tags gone, emoji move in
    Markup("&amp;" * 900) + "😀" * 2000,                                                # entities shrink to "&"
])
def test_a_cut_html_text_fits_in_what_max_receives(html):
    out = fit_text(html)
    assert not isinstance(out, Markup) and len(out.encode("utf-16-le")) // 2 <= MAX_TEXT_LIMIT


def test_button_answer_always_has_a_notification():
    async def test(bot, fake):
        await bot.answer_callback("cb1")
        await bot.answer_callback("cb2", "Готово")
        return [(r[2], r[3]) for r in fake.requests]
    import json
    assert [(q, json.loads(b)) for q, b in run(_with_max(test))] == [
        ({"callback_id": "cb1"}, {"notification": ""}), ({"callback_id": "cb2"}, {"notification": "Готово"})]


def test_rate_limit_is_waited_out_then_given_up(monkeypatch):
    async def no_sleep(_):
        return None
    monkeypatch.setattr(transport.asyncio, "sleep", no_sleep)

    async def test(bot, fake):
        fake.limited = 2
        ok = await bot.get_me()
        fake.limited = transport.RATE_LIMIT_RETRIES + 1
        with pytest.raises(MaxAPIError) as refused:
            await bot.get_me()
        return ok, refused.value.status, len(fake.requests)
    ok, status, count = run(_with_max(test))
    assert status == 429 and count == 3 + transport.RATE_LIMIT_RETRIES + 1     # bounded, not endless


def test_errors_come_back_as_max_errors():
    async def test(bot, fake):
        with pytest.raises(MaxAPIError) as not_found:
            await bot.get_chat(1)
        with pytest.raises(MaxAPIError) as broken:
            await bot._http.request("GET", "/broken")
        return not_found.value, broken.value
    not_found, broken = run(_with_max(test))
    assert (not_found.status, not_found.code) == (404, "not.found")
    assert (broken.status, broken.code) == (502, "json_decode")


def test_network_failure_is_a_network_error():
    async def test():
        bot = MaxBot("tok", base_url="http://127.0.0.1:9")          # nothing listens there
        await bot.start()
        try:
            with pytest.raises(MaxNetworkError):
                await bot.get_me()
        finally:
            await bot.close()
    run(test())


def test_video_upload_gives_the_token_whatever_the_upload_server_answers(tmp_path):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\0" * 1000)

    async def test(bot, fake):
        token = await bot.upload_video(str(clip))
        return token, [(r[0], r[1]) for r in fake.requests]
    token, requests = run(_with_max(test))
    assert token == "vtok"
    assert requests == [("POST", "/uploads"), ("POST", "/upload-server")]


def test_list_of_channel_messages_for_the_cleanup():
    async def test(bot, fake):
        with pytest.raises(MaxAPIError):                      # the fake has no GET /messages
            await bot.get_messages(-501, from_ms=1000, count=50)
        return fake.requests[0][2]
    assert run(_with_max(test)) == {"chat_id": "-501", "from": "1000", "to": "0", "count": "50"}


def test_session_is_closed_and_reopened():
    async def test():
        bot = MaxBot("tok")
        await bot.start()
        first = bot._http._session
        await bot.close()
        assert first.closed
        await bot.start()
        assert bot._http._session is not first and not bot._http._session.closed
        await bot.close()
    run(test())


def test_token_is_required():
    with pytest.raises(ValueError):
        MaxBot("")



def test_edit_keeps_or_removes_attachments():
    """None keeps the message's attachments (only the text changes), [] removes them."""
    async def test(bot, fake):
        for attachments in (None, []):
            try:
                await bot.edit_message("m1", "Текст", attachments=attachments)
            except MaxAPIError:
                pass                                # the fake has no PUT /messages
        return [r[3] for r in fake.requests]
    import json
    keep, remove = [json.loads(b) for b in run(_with_max(test))]
    assert "attachments" not in keep and remove["attachments"] == []


def test_send_without_attachments_sends_none():
    async def test(bot, fake):
        await bot.send_message(chat_id=1, text="x", attachments=[])
        await bot.send_message_to_user(user_id=1, text="x")
        return [r[3] for r in fake.requests]
    import json
    assert all("attachments" not in json.loads(b) for b in run(_with_max(test)))


def test_a_message_is_from_its_sender():
    raw = {**MESSAGE, "callback": {"user": {"user_id": 8}}}
    assert Update.parse(raw).user_id == 7


def test_webhook_refuses_json_that_is_not_an_event():
    import json
    statuses, got, _ = run(_webhook(None, [({}, json.dumps([CALLBACK])), ({}, json.dumps("x"))]))
    assert statuses == [400, 400] and got == []


def test_polling_skips_an_event_that_is_not_an_object(caplog):
    dp, _ = dispatcher()
    with caplog.at_level(logging.WARNING, logger="max_api"):
        run(dp._dispatch(["not", "an", "event"]))
    assert "событие не объект" in caplog.text


@pytest.mark.parametrize("answer,status", [("not json", 200), ('{"error_code": "bad"}', 200), ("boom", 500)])
def test_failed_image_upload_gives_none(tmp_path, answer, status, caplog):
    picture = tmp_path / "p.png"
    picture.write_bytes(b"png")

    async def test(bot, fake):
        async def reply(request):
            return web.Response(text=answer, status=status)
        fake.upload_reply = reply
        return await bot.upload_image_file(str(picture))
    with caplog.at_level(logging.ERROR, logger="max_api"):
        assert run(_with_max(test)) is None
    assert caplog.text


def test_image_upload_gives_the_payload(tmp_path):
    picture = tmp_path / "p.webp"
    picture.write_bytes(b"webp")
    seen = []

    async def test(bot, fake):
        async def reply(request):
            seen.append(await request.text())
            return web.json_response({"photos": {"x": {"token": "ptok"}}})
        fake.upload_reply = reply
        return await bot.upload_image_file(str(picture))
    assert run(_with_max(test)) == {"photos": {"x": {"token": "ptok"}}}
    assert "image/webp" in seen[0]


def test_the_tests_fake_bot_takes_what_max_bot_takes():
    """FakeBot (tests/fakes.py) stands for MaxBot in every handler test. With
    **kwargs it took format= after MaxBot stopped taking it (#21), and the ad
    flow's crash passed the tests."""
    import inspect
    from fakes import FakeBot
    for name in ("send_message", "edit_message", "delete_message", "answer_callback"):
        real = list(inspect.signature(getattr(MaxBot, name)).parameters)
        fake = list(inspect.signature(getattr(FakeBot, name)).parameters)
        assert fake == real, name
