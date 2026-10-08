"""An incoming MAX event, parsed once.

The dispatcher turns every event MAX sends (webhook or polling) into an
`Update`; handlers read its fields instead of digging in the raw dictionary.
https://dev.max.ru/docs-api/objects/Update

- message_created: the admin wrote something; `text`, `markup`, `attachments`
  and `message_id` are of that message.
- message_callback: the admin pressed a button; `callback_id`, `callback_data`
  are of the button, `message_id` is of the bot's message the button is on.
- bot_started: the admin opened the dialog.
"""
from dataclasses import dataclass, field
from typing import Optional

MEDIA_TYPES = ("image", "video", "audio", "file")


@dataclass(frozen=True)
class Update:
    type: str
    user_id: Optional[int] = None
    chat_id: Optional[int] = None
    message_id: Optional[str] = None
    callback_id: Optional[str] = None
    callback_data: Optional[str] = None
    text: str = ""
    markup: Optional[list] = None
    attachments: list = field(default_factory=list)
    raw: dict = field(default_factory=dict, repr=False)

    @classmethod
    def parse(cls, raw: dict) -> "Update":
        message = raw.get("message") or {}
        body = message.get("body") or {}
        callback = raw.get("callback") or {}
        kind = raw.get("update_type", "")
        return cls(
            type=kind,
            user_id=_user_id(kind, message, callback),
            chat_id=(message.get("recipient") or {}).get("chat_id") or (callback.get("chat") or {}).get("chat_id"),
            message_id=str(body["mid"]) if body.get("mid") else None,
            callback_id=callback.get("callback_id"),
            callback_data=callback.get("payload"),
            text=body.get("text") or "",
            markup=body.get("markup") or None,
            attachments=[a for a in body.get("attachments") or [] if a.get("type") in MEDIA_TYPES],
            raw=raw,
        )


def _user_id(kind: str, message: dict, callback: dict) -> Optional[int]:
    """Who acted: the one who pressed the button, or who wrote the message."""
    pressed = (callback.get("user") or {}).get("user_id")
    sender = (message.get("sender") or {}).get("user_id")
    if kind == "message_callback":
        return pressed or sender
    return sender or pressed


def message_id_of(reply: dict) -> Optional[str]:
    """Id of the message MAX created or returned (POST /messages reply)."""
    mid = ((reply or {}).get("message") or {}).get("body", {}).get("mid")
    return str(mid) if mid is not None else None
