"""Attachments of an outgoing message: inline keyboard, buttons, image, video.

https://dev.max.ru/docs-api/objects/InlineKeyboardAttachment
"""
from typing import Dict, List, Union


def inline_keyboard(buttons: List[List[Dict]]) -> Dict:
    """Keyboard attachment from rows of buttons (btn_callback, btn_link, ...)."""
    return {"type": "inline_keyboard", "payload": {"buttons": buttons}}


def btn_callback(text: str, payload: str) -> Dict:
    """A button that sends `payload` back to the bot (message_callback)."""
    return {"type": "callback", "text": text, "payload": payload}


def btn_link(text: str, url: str) -> Dict:
    return {"type": "link", "text": text, "url": url}


def btn_message(text: str, payload: str) -> Dict:
    """A button that sends its text to the bot as a message."""
    return {"type": "message", "text": text, "payload": payload}


def attachment_image(source: Union[str, dict]) -> Dict:
    """Image attachment: a payload from an upload (dict), a URL MAX downloads
    itself, or a token of an image uploaded before."""
    if isinstance(source, dict):
        return {"type": "image", "payload": source}
    if str(source).startswith("http"):
        return {"type": "image", "payload": {"url": source}}
    return {"type": "image", "payload": {"token": source}}


def attachment_video(token: str) -> Dict:
    return {"type": "video", "payload": {"token": token}}
