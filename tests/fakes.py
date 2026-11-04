"""Test doubles shared by the test files.

FakeBot replaces the network part of MaxBot with a call log. It is as strict
as the real MAX API where that matters: in a dialog a bot may edit and delete
only its own messages (https://dev.max.ru/docs-api/methods/DELETE/messages).
Touching an admin's message is refused with the same 403 and recorded in
`denied`; conftest.py fails any test that leaves something there, even when the
handler swallowed the error (#36).
"""
import asyncio
import html
import re

from max_api import Markup, MaxAPIError, MaxBot, MaxDispatcher
from max_api.client import _touched
from max_api.press import before_screen_change
from max_api.text import HTML_TAG

ADMIN = 1
CHAT = 100
BOT_MESSAGE = "flow"   # a bot message the admin presses buttons on


class FakeBot(MaxBot):
    """MaxBot with the network replaced by a call log. Updates go through the
    real dispatcher, so they are parsed (max_api.Update) exactly as in production."""

    instances: list = []

    def __init__(self, fail_channels=(), broken_photos=None, faults=None, list_faults=0):
        self.calls = []
        # chat_id -> errors for the next sends to it, in order (#81). An error
        # is raised before MAX accepts the message; ("accepted", error) - MAX
        # creates the message, and the bot gets the error instead of the answer
        # (a timeout or a broken connection after the request went through).
        self.faults = {chat: list(errors) for chat, errors in (faults or {}).items()}
        self.list_faults = list_faults   # how many get_messages calls fail with a network error
        self.channel_messages = []       # (chat_id, plain text, ms) - what get_messages finds
        self.answer_delay = 0            # seconds MAX takes to take a press's answer
        self.answer_fault = None         # an error MAX answers a press's answer with
        # photo URL -> how many more sends MAX refuses with it (#112); a large
        # number - the photo never downloads
        self.broken_photos = dict(broken_photos or {})
        self.denied = []
        self.plain_with_tags = []    # a str with HTML tags: MAX would show the tags (conftest fails the test)
        self.fail_channels = set(fail_channels)
        self.own = {BOT_MESSAGE}
        self._next_mid = 0
        FakeBot.instances.append(self)

    def _mid(self):
        self._next_mid += 1
        return f"mid{self._next_mid}"

    def _refuse_foreign(self, action, message_id):
        if str(message_id) not in self.own:
            self.denied.append((action, str(message_id)))
            raise RuntimeError("[403] access.denied: Insufficient permissions")

    def _check_text(self, text):
        """HTML the bot meant, sent as a plain str: MAX would show the tags."""
        if not isinstance(text, Markup) and HTML_TAG.search(text):
            self.plain_with_tags.append(text[:120])

    # The real MaxBot's parameters, no **kwargs: an argument MaxBot does not
    # take (format= after #21) must fail here as it fails in production.
    async def send_message(self, chat_id, text, attachments=None, disable_link_preview=False, notify=True):
        self._check_text(text)
        if chat_id in self.fail_channels:
            raise RuntimeError("channel is not available")
        fault = self.faults.get(chat_id, []).pop(0) if self.faults.get(chat_id) else None
        if fault is not None and not isinstance(fault, tuple):
            self.calls.append(("refused", chat_id, text, attachments))
            raise fault
        for att in attachments or []:
            url = att.get("type") == "image" and att["payload"].get("url")
            if self.broken_photos.get(url, 0) > 0:
                self.broken_photos[url] -= 1
                self.calls.append(("refused", chat_id, text, attachments))
                raise MaxAPIError("proto.payload", "Failed to upload image", 400)
        mid = self._mid()
        self.own.add(mid)
        self.calls.append(("send", chat_id, text, attachments, mid))
        self.channel_messages.append((chat_id, html.unescape(re.sub(r"<[^>]+>", "", str(text))), _now_ms()))
        if fault is not None:
            raise fault[1]
        _touched(chat_id=chat_id)
        return {"message": {"body": {"mid": mid}}}

    async def send_message_to_user(self, user_id, text, attachments=None, notify=True):
        """A message to an admin's dialog (MaxBot.send_message_to_user)."""
        self._check_text(text)
        mid = self._mid()
        self.own.add(mid)
        self.calls.append(("send_user", user_id, text, attachments, mid, notify))
        _touched(user_id=user_id)
        return {"message": {"body": {"mid": mid}}}

    async def get_messages(self, chat_id, from_ms, to_ms=0, count=100):
        """Messages of a chat between to_ms (oldest) and from_ms (newest),
        newest first, with the plain text MAX returns."""
        self.calls.append(("list", chat_id, from_ms, to_ms))
        if self.list_faults > 0:
            self.list_faults -= 1
            from max_api import MaxNetworkError
            raise MaxNetworkError("Server disconnected")
        found = [{"body": {"text": text}, "timestamp": ms} for chat, text, ms in reversed(self.channel_messages)
                 if chat == chat_id and to_ms <= ms <= from_ms]
        return {"messages": found[:count]}

    async def edit_message(self, message_id, text, attachments=None, timeout=None):
        await before_screen_change(message_id)
        self._check_text(text)
        self._refuse_foreign("edit", message_id)
        self.calls.append(("edit", message_id, text, attachments))
        _touched(message_id=message_id)
        return {}

    async def delete_message(self, message_id):
        await before_screen_change(message_id)
        self._refuse_foreign("delete", message_id)
        self.calls.append(("delete", message_id))
        _touched(message_id=message_id)
        return {}

    # answer_callback is MaxBot's own: a press the dispatcher handles is
    # answered through max_api/press.py, which calls this.
    async def send_answer(self, callback_id, text=None, timeout=None):
        if self.answer_delay:
            await asyncio.sleep(self.answer_delay)
        if self.answer_fault is not None:
            raise self.answer_fault
        self.calls.append(("answer", callback_id, text))
        return {}

    # helpers for assertions
    def sends_to(self, chat_id):
        return [c for c in self.calls if c[0] == "send" and c[1] == chat_id]

    def last_screen(self):
        """Text and buttons of the last message the bot drew for the admin."""
        for call in reversed(self.calls):
            if call[0] == "edit" or (call[0] == "send" and call[1] == CHAT):
                text, attachments = call[2], call[3]
                buttons = []
                for att in attachments or []:
                    if att.get("type") == "inline_keyboard":
                        buttons = att["payload"]["buttons"]
                return text, buttons
        raise AssertionError("nothing was shown to the admin")

    def answers(self):
        return [c[2] for c in self.calls if c[0] == "answer" and c[2]]


def _now_ms() -> int:
    from datetime import UTC

    from utils import clock
    return int(clock.utc_now().replace(tzinfo=UTC).timestamp() * 1000)


def payloads(buttons):
    return [b["payload"] for row in buttons for b in row]


def labels(buttons):
    return [b["text"] for row in buttons for b in row]


def photo(token):
    return {"type": "image", "payload": {"token": token}}


def video(token):
    return {"type": "video", "payload": {"token": token}}


class Admin:
    """Drives a dispatcher the way an admin would. By default only /ad is
    registered; pass build=main._build_dispatcher for the whole bot."""

    def __init__(self, bot, build=None):
        from state import user_ad_msg_id
        self._ad_msg_id = user_ad_msg_id
        self.bot = bot
        if build:
            self.dp = build(bot)
        else:
            import handlers.ad as ad
            self.dp = MaxDispatcher(bot)
            ad.register(self.dp)
        self._mid = 1000

    def _next(self):
        self._mid += 1
        return f"u{self._mid}"

    def run(self, update):
        asyncio.run(self.dp._dispatch(update))

    def say(self, text="", attachments=None, markup=None):
        """An admin's message; markup is MAX's formatting list, as MAX sends it."""
        body = {"mid": self._next(), "text": text, "attachments": attachments or []}
        if markup is not None:
            body["markup"] = markup
        self.run({
            "update_type": "message_created",
            "message": {
                "sender": {"user_id": ADMIN},
                "recipient": {"chat_id": CHAT},
                "body": body,
            },
        })

    def press(self, payload):
        mid = self._ad_msg_id.get(ADMIN) or BOT_MESSAGE
        self.run({
            "update_type": "message_callback",
            "callback": {"callback_id": f"cb-{payload}", "payload": payload, "user": {"user_id": ADMIN}},
            "message": {"recipient": {"chat_id": CHAT}, "body": {"mid": mid}},
        })


def set_msk_now(monkeypatch, moment_msk):
    """Часы бота показывают moment_msk по Москве. Подменяется clock.utc_now -
    единственный источник текущего времени (#18), поэтому время одинаково для
    экранов админа, планировщика и базы."""
    from utils import clock
    utc = clock.msk_to_utc(moment_msk)
    monkeypatch.setattr(clock, "utc_now", lambda: utc)
