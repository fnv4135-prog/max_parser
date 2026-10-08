"""MAX is still processing the video: wait and resend, do not lose the post (#95).

07.10 07:00 UTC: two plan posts were refused with
`[400] attachment.not.ready: errors.process.attachment.video.not.processed`
and the plan slots were lost. MAX accepts an upload and processes it
afterwards; the same message a few seconds later goes through. The real
MaxBot methods are used here; only the HTTP request and the pause are faked.
"""
import asyncio
import logging
import types

import pytest

from max_api import transport
from max_api import MaxAPIError, MaxBot


def bot_refusing(times, code="attachment.not.ready"):
    """A MaxBot whose /messages refuses `times` times with `code`, then accepts."""
    bot = MaxBot("token")
    bot.calls = bot._http.calls = []

    async def request(self, method, path, params=None, json_body=None, **kwargs):
        self.calls.append((method, path, params, json_body))
        if len(self.calls) <= times:
            raise MaxAPIError(code, "Key: errors.process.attachment.video.not.processed", 400)
        return {"message": {"body": {"mid": "m1"}}}

    bot._http.request = types.MethodType(request, bot._http)
    return bot


@pytest.fixture
def pauses(monkeypatch):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(transport.asyncio, "sleep", sleep)
    return slept


VIDEO = [{"type": "video", "payload": {"token": "v1"}}]


def test_sent_after_max_finished_processing(pauses, caplog):
    bot = bot_refusing(2)
    with caplog.at_level(logging.WARNING, logger="max_api"):
        result = asyncio.run(bot.send_message(chat_id=-501, text="Пост", attachments=VIDEO))
    assert result["message"]["body"]["mid"] == "m1"
    assert pauses == [2, 4]
    assert len(bot.calls) == 3 and all(c[3] == bot.calls[0][3] for c in bot.calls)   # the same message
    assert "[MAX_NOT_READY] sent after tries=3 waited=6s POST {'chat_id': -501}" in caplog.text


def test_gives_up_after_about_half_a_minute_with_an_error_line(pauses, caplog):
    bot = bot_refusing(99)
    with caplog.at_level(logging.WARNING, logger="max_api"):
        with pytest.raises(MaxAPIError):
            asyncio.run(bot.send_message(chat_id=-501, text="Пост", attachments=VIDEO))
    assert pauses == [2, 4, 8, 16] and len(bot.calls) == 5
    assert "[MAX_NOT_READY] gave up: tries=5 waited=30s" in caplog.text


def test_other_errors_are_not_waited_for(pauses):
    bot = bot_refusing(1, code="access.denied")
    with pytest.raises(MaxAPIError):
        asyncio.run(bot.send_message(chat_id=-501, text="Пост", attachments=VIDEO))
    assert pauses == [] and len(bot.calls) == 1


def test_first_try_is_quiet(pauses, caplog):
    bot = bot_refusing(0)
    with caplog.at_level(logging.WARNING, logger="max_api"):
        asyncio.run(bot.send_message(chat_id=-501, text="Пост", attachments=VIDEO))
    assert pauses == [] and "MAX_NOT_READY" not in caplog.text


@pytest.mark.parametrize("call", [
    lambda bot: bot.send_message_to_user(user_id=1, text="Превью", attachments=VIDEO),
    lambda bot: bot.edit_message("mid1", "Превью", attachments=VIDEO),
])
def test_dialog_messages_and_edits_wait_too(pauses, call):
    """Admin previews (plan, urgent, ad) send and edit messages with the same video."""
    bot = bot_refusing(1)
    asyncio.run(call(bot))
    assert pauses == [2] and len(bot.calls) == 2
