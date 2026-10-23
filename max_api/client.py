"""MaxBot: the MAX Bot API methods the bot uses.

https://dev.max.ru/docs-api - authorization by the `Authorization` header,
30 requests a second (transport.py). Sending and editing return MAX's reply;
the id of the message in it is read by updates.message_id_of.
"""
import json
import logging
import os
from typing import Any, Dict, List, Optional

from max_api import press as _press
from max_api.text import Markup, fit_text, text_format
from max_api.transport import BASE_URL, Transport, query

log = logging.getLogger("max_api")

IMAGE_TYPES = {".png": "image/png", ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}


def _touched(chat_id=None, user_id=None, message_id=None) -> None:
    """MAX has taken a change to something the admin may be looking at:
    the press being handled notes when its screen first changed."""
    current = _press.current()
    if current is not None:
        current.touched(chat_id=chat_id, user_id=user_id, message_id=message_id)


class MaxBot:
    """Async client of the MAX Bot API.

        async with MaxBot(token) as bot:
            await bot.send_message(chat_id, "text")
    """

    def __init__(self, token: str, rps: int = 28, base_url: str = BASE_URL):
        self._http = Transport(token, rps, base_url)

    async def start(self) -> None:
        await self._http.start()

    async def close(self) -> None:
        await self._http.close()

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *_):
        await self.close()

    async def get_me(self) -> Dict:
        """GET /me - the bot itself."""
        return await self._http.request("GET", "/me")

    # --- messages ------------------------------------------------------------

    @staticmethod
    def _message_body(text: "str | Markup", attachments: Optional[List[Dict]], **extra: Any) -> Dict:
        """`text`: a str is sent as plain text, a Markup as HTML (max_api/text.py)."""
        text = fit_text(text)                   # an over-long Markup is cut as plain text: format after it
        body: Dict[str, Any] = {"text": text}
        fmt = text_format(text)
        if fmt:
            body["format"] = fmt
        if attachments is not None:
            body["attachments"] = attachments
        body.update({k: v for k, v in extra.items() if v is not None})
        return body

    async def send_message(self, chat_id: int, text: "str | Markup", attachments: Optional[List[Dict]] = None,
                           disable_link_preview: bool = False, notify: bool = True) -> Dict:
        """POST /messages to a chat or channel."""
        body = self._message_body(text, attachments or None, notify=notify,
                                  disable_link_preview=True if disable_link_preview else None)
        reply = await self._http.message_request("POST", {"chat_id": chat_id}, body)
        _touched(chat_id=chat_id)
        return reply

    async def send_message_to_user(self, user_id: int, text: "str | Markup",
                                   attachments: Optional[List[Dict]] = None, notify: bool = True) -> Dict:
        """POST /messages to a user's dialog with the bot."""
        body = self._message_body(text, attachments or None, notify=notify)
        reply = await self._http.message_request("POST", {"user_id": user_id}, body)
        _touched(user_id=user_id)
        return reply

    async def edit_message(self, message_id: str, text: "str | Markup",
                           attachments: Optional[List[Dict]] = None, timeout: Optional[float] = None) -> Dict:
        """PUT /messages. attachments=None keeps the message's attachments,
        [] removes them. timeout - this edit's own limit (press.progress)."""
        body = self._message_body(text, attachments)
        await _press.before_screen_change(message_id)
        reply = await self._http.message_request("PUT", {"message_id": message_id}, body, timeout=timeout)
        _touched(message_id=message_id)
        return reply

    async def delete_message(self, message_id: str) -> Dict:
        """DELETE /messages. In a dialog a bot deletes only its own messages
        (an admin's: 403 access.denied); in a channel where it is an admin -
        any. At most 2 deletions a second in one dialog.
        https://dev.max.ru/docs-api/methods/DELETE/messages (#36)"""
        await _press.before_screen_change(message_id)
        reply = await self._http.request("DELETE", "/messages", params={"message_id": str(message_id)})
        _touched(message_id=message_id)
        return reply

    async def get_messages(self, chat_id: int, from_ms: int, to_ms: int = 0, count: int = 100) -> Dict:
        """GET /messages of a chat between two times (ms), newest first:
        {"messages": [...]}. Used to clean old posts out of channels."""
        return await self._http.request("GET", "/messages", params={
            "chat_id": chat_id, "from": from_ms, "to": to_ms, "count": count})

    async def answer_callback(self, callback_id: str, text: Optional[str] = None) -> Dict:
        """Answers a button press, with a pop-up `text` if given. The press
        the dispatcher is handling is answered through it (max_api/press.py):
        once, in the background - the handler does not wait for MAX."""
        current = _press.current()
        if current is not None and current.callback_id == callback_id:
            current.answer(text)
            return {}
        return await self.send_answer(callback_id, text)

    async def send_answer(self, callback_id: str, text: Optional[str] = None,
                          timeout: Optional[float] = None) -> Dict:
        """POST /answers. MAX requires a message or a notification, so an
        empty notification is sent when there is no text."""
        return await self._http.request("POST", "/answers", params={"callback_id": callback_id},
                                        json_body={"notification": text or ""}, timeout=timeout)

    # --- events --------------------------------------------------------------

    async def get_updates(self, marker: Optional[int] = None, timeout: int = 30, limit: int = 100,
                          types: Optional[List[str]] = None) -> Dict:
        """GET /updates - long polling: {"updates": [...], "marker": int}."""
        params = query(timeout=timeout, limit=limit, marker=marker,
                       types=",".join(types) if types else None)
        return await self._http.request("GET", "/updates", params=params)

    async def subscribe_webhook(self, url: str, update_types: List[str], secret: Optional[str] = None) -> Dict:
        """POST /subscriptions. MAX sends `secret` back in X-Max-Bot-Api-Secret."""
        body = query(url=url, update_types=update_types, secret=secret or None)
        return await self._http.request("POST", "/subscriptions", json_body=body)

    async def unsubscribe_webhook(self) -> Dict:
        return await self._http.request("DELETE", "/subscriptions")

    # --- chats ---------------------------------------------------------------

    async def get_chat(self, chat_id: int) -> Dict:
        return await self._http.request("GET", f"/chats/{chat_id}")

    # --- uploads -------------------------------------------------------------
    # Two steps: POST /uploads gives a URL of MAX's upload server, the file goes
    # there. For a video the token comes in step 1; for an image - in the
    # answer of step 2, as the payload of the attachment.

    async def _upload_url(self, kind: str) -> Dict:
        return await self._http.request("POST", "/uploads", params={"type": kind}, json_body={})

    async def upload_video(self, file_path: str) -> Optional[str]:
        """Token of a video uploaded from a file, or None (logged)."""
        try:
            info = await self._upload_url("video")
            if not info.get("url") or not info.get("token"):
                log.error(f"[MAX] upload_video: нет url/token в ответе: {info}")
                return None
            with open(file_path, "rb") as f:
                await self._http.upload(info["url"], f.read(), os.path.basename(file_path), "video/mp4")
            # Checked 27.07 on videos of 0-50 MB: the token is usable right after
            # the upload; MAX may still be processing it (transport waits, #95).
            return info["token"]
        except Exception as e:
            log.error(f"[MAX] upload_video error: {type(e).__name__}: {e}")
            return None

    async def upload_image_file(self, file_path: str) -> Optional[dict]:
        """Payload for attachment_image of an image uploaded from a file, or None (logged)."""
        try:
            info = await self._upload_url("image")
            if not info.get("url"):
                log.error(f"[MAX] upload_image_file: нет url в ответе: {info}")
                return None
            content_type = IMAGE_TYPES.get(os.path.splitext(file_path)[1].lower(), "image/jpeg")
            with open(file_path, "rb") as f:
                data = f.read()
            log.debug(f"[UPLOAD] image {len(data)} bytes")
            raw = await self._http.upload(info["url"], data, os.path.basename(file_path), content_type)
            payload = json.loads(raw)
            if not payload or "error_code" in payload:
                log.error(f"[UPLOAD] Ошибка: {payload}")
                return None
            return payload
        except Exception as e:
            log.error(f"upload_image_file error: {type(e).__name__}: {e}")
            return None
