"""Client of the MAX Bot API (platform-api2.max.ru, https://dev.max.ru/docs-api).

The only place that knows how MAX is spoken to:

    transport.py   HTTP: session, 30 requests a second, retries, "attachment.not.ready"
    client.py      MaxBot: messages, uploads, button answers, events, chats
    text.py        plain text or HTML (Markup), the 4000-unit limit
    keyboard.py    keyboard, buttons, image and video attachments
    updates.py     Update: an incoming event parsed once; message_id_of a reply
    dispatcher.py  MaxDispatcher: event to handler, webhook and polling
    errors.py      MaxAPIError, MaxNetworkError

The rest of the bot imports from here: `from max_api import MaxBot, Update, ...`.
All modules log as "max_api" (utils/logging_setup.py keeps it at WARNING).
"""
from max_api.client import MaxBot
from max_api.dispatcher import MaxDispatcher
from max_api.errors import MaxAPIError, MaxNetworkError
from max_api.keyboard import (attachment_image, attachment_video, btn_callback, btn_link, btn_message,
                              inline_keyboard)
from max_api.text import MAX_TEXT_LIMIT, Markup, escape, fit_text
from max_api.updates import Update, message_id_of

__all__ = [
    "MaxBot", "MaxDispatcher", "MaxAPIError", "MaxNetworkError", "Update", "message_id_of",
    "inline_keyboard", "btn_callback", "btn_link", "btn_message", "attachment_image", "attachment_video",
    "MAX_TEXT_LIMIT", "Markup", "escape", "fit_text",
]
