"""
max_api.py — обёртка MAX Bot API (platform-api2.max.ru)

Аналог aiogram Bot для Telegram.
Покрывает все методы, нужные news_parser:
  - Отправка/редактирование/удаление сообщений
  - Загрузка изображений (двухшаговая: /uploads → upload URL → token)
  - Inline-клавиатура (callback/link кнопки)
  - Long polling (/updates)
  - Ответ на callback (/answers)
  - Получение информации о боте (/me)

Авторизация: заголовок Authorization: <token>
Rate limit: 30 RPS (встроенный AsyncLimiter)
"""

import asyncio
import json
import logging
import os
import time
from typing import Any, Dict, List, Optional, Union
import aiohttp

log = logging.getLogger(__name__)

BASE_URL = "https://platform-api2.max.ru"

# Лимит текста MAX (символов)
MAX_TEXT_LIMIT = 4000
MAX_CAPTION_LIMIT = 4000  # caption = тот же text в MAX, нет отдельного лимита


# ---------------------------------------------------------------------------
# Простой rate-limiter: не более 30 запросов в секунду
# ---------------------------------------------------------------------------
class _RateLimiter:
    def __init__(self, rps: int = 28):  # чуть ниже 30 для запаса
        self._rps = rps
        self._lock = asyncio.Lock()
        self._calls: List[float] = []

    async def acquire(self):
        async with self._lock:
            now = time.monotonic()
            self._calls = [t for t in self._calls if now - t < 1.0]
            if len(self._calls) >= self._rps:
                sleep_for = 1.0 - (now - self._calls[0]) + 0.01
                await asyncio.sleep(sleep_for)
            self._calls.append(time.monotonic())


# ---------------------------------------------------------------------------
# Исключения
# ---------------------------------------------------------------------------
class MaxAPIError(Exception):
    def __init__(self, code: str, message: str, status: int = 0):
        self.code = code
        self.message = message
        self.status = status
        super().__init__(f"[{status}] {code}: {message}")


class MaxNetworkError(Exception):
    pass


# ---------------------------------------------------------------------------
# Вспомогательные билдеры для attachments / keyboard
# ---------------------------------------------------------------------------

def inline_keyboard(buttons: List[List[Dict]]) -> Dict:
    """
    Строит attachment inline_keyboard.

    buttons — двумерный список кнопок:
      [[{"type":"callback","text":"Кнопка","payload":"data"}], ...]

    Типы кнопок: callback | link | message | clipboard
    Для link: {"type":"link","text":"...","url":"https://..."}
    """
    return {
        "type": "inline_keyboard",
        "payload": {"buttons": buttons}
    }


def btn_callback(text: str, payload: str) -> Dict:
    return {"type": "callback", "text": text, "payload": payload}


def btn_link(text: str, url: str) -> Dict:
    return {"type": "link", "text": text, "url": url}


def btn_message(text: str, payload: str) -> Dict:
    """Кнопка отправляет текстовое сообщение боту."""
    return {"type": "message", "text": text, "payload": payload}


def attachment_image(token_or_url_or_payload: Union[str, dict]) -> Dict:
    if isinstance(token_or_url_or_payload, dict):
        # Если передан payload, используем его как есть
        return {"type": "image", "payload": token_or_url_or_payload}
    if str(token_or_url_or_payload).startswith("http"):
        return {"type": "image", "payload": {"url": token_or_url_or_payload}}
    # Предполагаем, что это просто токен или что-то еще
    return {"type": "image", "payload": {"token": token_or_url_or_payload}}


def attachment_video(token: str) -> Dict:
    return {"type": "video", "payload": {"token": token}}


# ---------------------------------------------------------------------------
# Основной клиент
# ---------------------------------------------------------------------------

class MaxBot:
    """
    Async-клиент MAX Bot API.

    Использование:
        bot = MaxBot(token=os.getenv("MAX_TOKEN"))
        await bot.start()          # создаёт aiohttp.ClientSession
        ...
        await bot.close()          # закрывает сессию

    Или через async context manager:
        async with MaxBot(token=...) as bot:
            ...
    """

    def __init__(self, token: str, rps: int = 28):
        if not token:
            raise ValueError("MAX_TOKEN не задан")
        self._token = token
        self._session: Optional[aiohttp.ClientSession] = None
        self._limiter = _RateLimiter(rps)

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    async def start(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"Authorization": self._token,
                         "Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=60),
            )

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *_):
        await self.close()

    # ------------------------------------------------------------------
    # Low-level HTTP
    # ------------------------------------------------------------------

    def _url(self, path: str) -> str:
        return f"{BASE_URL}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict] = None,
        json_body: Optional[Dict] = None,
        data: Optional[aiohttp.FormData] = None,
        upload_url: Optional[str] = None,  # для загрузки файлов по внешнему URL
        custom_headers: Optional[Dict] = None,
    ) -> Dict:
        await self._limiter.acquire()
        url = upload_url or self._url(path)

        # Для загрузки по внешнему URL — другие заголовки
        if upload_url:
            try:
                upload_timeout = aiohttp.ClientTimeout(total=300)
                async with aiohttp.ClientSession(timeout=upload_timeout) as upload_session:
                    async with upload_session.post(url, data=data) as resp:
                        raw = await resp.text()
                        if resp.status not in (200, 201):
                            raise MaxAPIError("upload_error", raw, resp.status)
                        try:
                            return json.loads(raw) if raw.strip() else {}
                        except Exception:
                            return {}
            except aiohttp.ClientError as e:
                raise MaxNetworkError(str(e))

        # Обычный API-запрос
        kwargs: Dict[str, Any] = {"params": params}
        if data:
            # multipart — убираем Content-Type из сессионных заголовков
            req_headers = {"Authorization": self._token}
            kwargs["headers"] = req_headers
            kwargs["data"] = data
        else:
            kwargs["json"] = json_body

        try:
            async with self._session.request(method, url, **kwargs) as resp:
                raw = await resp.text()
                if resp.status == 429:
                    retry_after = float(resp.headers.get("Retry-After", "1"))
                    log.warning(f"[MAX] Rate limit, ждём {retry_after}s")
                    await asyncio.sleep(retry_after)
                    return await self._request(
                        method, path, params, json_body, data, upload_url, custom_headers
                    )
                try:
                    result = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError:
                    raise MaxAPIError("json_decode", raw, resp.status)
                if resp.status not in (200, 201):
                    code = result.get("code", "unknown")
                    msg = result.get("message", raw)
                    raise MaxAPIError(code, msg, resp.status)
                return result
        except aiohttp.ClientError as e:
            raise MaxNetworkError(str(e))

    # ------------------------------------------------------------------
    # Bot info
    # ------------------------------------------------------------------

    async def get_me(self) -> Dict:
        """GET /me — информация о боте."""
        return await self._request("GET", "/me")

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------

    async def send_message(
        self,
        chat_id: int,
        text: str,
        attachments: Optional[List[Dict]] = None,
        format: str = "html",
        disable_link_preview: bool = False,
        notify: bool = True,
    ) -> Dict:
        """
        POST /messages — отправить сообщение в чат/канал.

        Возвращает объект message с полем message.body.mid (message_id).
        """
        body: Dict[str, Any] = {
            "text": text[:MAX_TEXT_LIMIT],
            "format": format,
            "notify": notify,
        }
        if attachments:
            body["attachments"] = attachments
        if disable_link_preview:
            body["disable_link_preview"] = True

        result = await self._request(
            "POST", "/messages",
            params={"chat_id": chat_id},
            json_body=body,
        )
        log.debug(f"[MAX] send_message → chat={chat_id}, mid={result.get('message',{}).get('body',{}).get('mid')}")
        return result

    async def send_message_to_user(
        self,
        user_id: int,
        text: str,
        attachments: Optional[List[Dict]] = None,
        format: str = "html",
        notify: bool = True,
    ) -> Dict:
        """POST /messages с user_id вместо chat_id."""
        body: Dict[str, Any] = {
            "text": text[:MAX_TEXT_LIMIT],
            "format": format,
            "notify": notify,
        }
        if attachments:
            body["attachments"] = attachments

        return await self._request(
            "POST", "/messages",
            params={"user_id": user_id},
            json_body=body,
        )

    async def edit_message(
        self,
        message_id: str,
        text: str,
        attachments: Optional[List[Dict]] = None,
        format: str = "html",
    ) -> Dict:
        """PUT /messages — редактировать сообщение."""
        body: Dict[str, Any] = {
            "text": text[:MAX_TEXT_LIMIT],
            "format": format,
        }
        if attachments is not None:
            body["attachments"] = attachments

        return await self._request(
            "PUT", "/messages",
            params={"message_id": message_id},
            json_body=body,
        )

    async def delete_message(self, message_id: str) -> Dict:
        """DELETE /messages — удалить сообщение по message_id (query param)."""
        return await self._request(
            "DELETE", "/messages",
            params={"message_id": str(message_id)},
        )

    async def get_message(self, message_id: str) -> Dict:
        """GET /messages/{messageId}."""
        return await self._request("GET", f"/messages/{message_id}")

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    async def answer_callback(
            self,
            callback_id: str,
            text: Optional[str] = None,
            notification: bool = False,
    ) -> Dict:
        """
        POST /answers?callback_id=... — ответить на callback.

        callback_id передаётся как query-параметр.
        text — одноразовое всплывающее уведомление пользователю.
        Если text не указан, отправляем пустое уведомление, чтобы
        избежать ошибки API «Invalid request. message or notification required».
        """
        body: Dict[str, Any] = {}
        if text:
            body["notification"] = text  # MAX ожидает поле notification для текста уведомления
        else:
            body["notification"] = ""  # пустое уведомление подтверждает получение callback
        return await self._request(
            "POST", "/answers",
            params={"callback_id": callback_id},
            json_body=body,
        )

    # ------------------------------------------------------------------
    # Long polling
    # ------------------------------------------------------------------

    async def get_updates(
        self,
        marker: Optional[int] = None,
        timeout: int = 30,
        limit: int = 100,
        types: Optional[List[str]] = None,
    ) -> Dict:
        """
        GET /updates — long polling.

        Возвращает {"updates": [...], "marker": int}
        Типы событий: message_created, message_callback, bot_started, ...
        """
        params: Dict[str, Any] = {"timeout": timeout, "limit": limit}
        if marker is not None:
            params["marker"] = marker
        if types:
            params["types"] = ",".join(types)

        return await self._request("GET", "/updates", params=params)


    # ------------------------------------------------------------------
    # Webhook subscriptions
    # ------------------------------------------------------------------

    async def subscribe_webhook(
        self,
        url: str,
        update_types: List[str],
        secret: Optional[str] = None,
    ) -> Dict:
        """
        POST /subscriptions — регистрация вебхука.

        url          — HTTPS endpoint (порт 443, валидный сертификат)
        update_types — типы событий: message_created, message_callback, ...
        secret       — строка для проверки подлинности запросов от MAX
        """
        body: Dict[str, Any] = {"url": url, "update_types": update_types}
        if secret:
            body["secret"] = secret
        return await self._request("POST", "/subscriptions", json_body=body)

    async def unsubscribe_webhook(self) -> Dict:
        """DELETE /subscriptions — отписка от вебхука."""
        return await self._request("DELETE", "/subscriptions")

    async def get_subscriptions(self) -> Dict:
        """GET /subscriptions — список текущих подписок."""
        return await self._request("GET", "/subscriptions")

    # ------------------------------------------------------------------
    # File uploads (двухшаговая схема)
    # ------------------------------------------------------------------

    async def _get_upload_url(self, upload_type: str) -> Dict:
        """
        POST /uploads?type=image|video|audio|file
        Возвращает {"url": "...", "token": "..."} (token только для video/audio)
        """
        return await self._request(
            "POST", "/uploads",
            params={"type": upload_type},
            json_body={},
        )

    async def upload_video(self, file_path: str) -> Optional[str]:
        """
        Загружает видео из локального файла.
        Возвращает token.

        Схема для video:
          1. POST /uploads?type=video → {url, token}  ← token СРАЗУ здесь
          2. POST {url} multipart → {retval}            ← результат игнорируем
        """
        try:
            upload_info = await self._get_upload_url("video")
            upload_url = upload_info.get("url")
            token = upload_info.get("token")
            if not upload_url or not token:
                log.error(f"[MAX] upload_video: нет url/token в ответе: {upload_info}")
                return None

            form = aiohttp.FormData()
            with open(file_path, "rb") as f:
                file_data = f.read()
            form.add_field(
                "data",
                file_data,
                filename=os.path.basename(file_path),
                content_type="video/mp4",
            )
            retval = await self._request("POST", "", data=form, upload_url=upload_url)
            # sleep(10) убран 27.07.2026 -- проверено скриптом на видео 0-50MB (весь
            # диапазон, что допускает парсер), token готов к использованию сразу
            # после аплоада, задержка ни разу не влияла на успех send_message
            return token

        except Exception as e:
            log.error(f"[MAX] upload_video error: {type(e).__name__}: {e}")
            return None

    async def upload_image_file(self, file_path: str) -> Optional[dict]:
        """
        Загружает изображение в MAX по двухшаговой схеме (как в документации).
        Возвращает payload (словарь) для attachment_image.
        """
        try:
            # 1. Получаем upload_url — пробуем type=photo и type=image
            upload_info = None
            for img_type in ('image',):
                upload_info = await self._get_upload_url(img_type)
                log.info(f"[UPLOAD] _get_upload_url(type={img_type}) → {upload_info}")
                if upload_info and upload_info.get('url'):
                    break
            upload_url = upload_info.get("url") if upload_info else None
            if not upload_url:
                log.error("upload_image_file: не удалось получить upload_url")
                return None

            # 2. Читаем файл
            with open(file_path, 'rb') as f:
                file_data = f.read()

            # 3. Определяем Content-Type
            ext = os.path.splitext(file_path)[1].lower()
            content_type = "image/jpeg"
            if ext == '.png':
                content_type = "image/png"
            elif ext == '.gif':
                content_type = "image/gif"
            elif ext == '.webp':
                content_type = "image/webp"
            elif ext == '.bmp':
                content_type = "image/bmp"

            log.info(f"[UPLOAD] upload_url={upload_url}, size={len(file_data)}")

            # Upload URL — сторонний сервер iu.oneme.ru, Authorization не нужен.
            # Проверено: field=data, без доп. заголовков — работает.
            form = aiohttp.FormData()
            form.add_field('data', file_data,
                           filename=os.path.basename(file_path),
                           content_type=content_type)
            async with aiohttp.ClientSession() as upload_session:
                async with upload_session.post(upload_url, data=form) as resp:
                    raw = await resp.text()
                    log.info(f"[UPLOAD] status={resp.status}, body={raw[:300]}")
                    if resp.status not in (200, 201):
                        log.error(f"[UPLOAD] HTTP ошибка: {resp.status}")
                        return None
                    try:
                        payload = json.loads(raw)
                    except Exception:
                        log.error(f"[UPLOAD] Не JSON: {raw}")
                        return None
                    if not payload or 'error_code' in payload:
                        log.error(f"[UPLOAD] Ошибка: {payload}")
                        return None
                    log.info(f"[UPLOAD] Успех, keys={list(payload.keys())}")
                    return payload
        except Exception as e:
            log.error(f"upload_image_file error: {e}")
            return None

    async def send_video_msg(
        self,
        chat_id: int,
        video: str,  # локальный путь
        caption: Optional[str] = None,
        keyboard: Optional[List[List[Dict]]] = None,
        format: str = "html",
    ) -> Dict:
        """Отправить видео."""
        token = await self.upload_video(video)
        attachments: List[Dict] = []
        if token:
            attachments.append(attachment_video(token))
        if keyboard:
            attachments.append(inline_keyboard(keyboard))

        return await self.send_message(
            chat_id=chat_id,
            text=caption or "",
            attachments=attachments or None,
            format=format,
        )

    # ------------------------------------------------------------------
    # Chats
    # ------------------------------------------------------------------

    async def get_chat(self, chat_id: int) -> Dict:
        return await self._request("GET", f"/chats/{chat_id}")

    async def get_chats(self, count: int = 50, marker: Optional[int] = None) -> Dict:
        params: Dict[str, Any] = {"count": count}
        if marker:
            params["marker"] = marker
        return await self._request("GET", "/chats", params=params)

    # ------------------------------------------------------------------
    # Helpers для polling loop
    # ------------------------------------------------------------------

    def extract_message_id(self, update_or_message: Dict) -> Optional[str]:
        """Извлекает mid из update или message объекта."""
        # update → update.message.body.mid
        msg = update_or_message.get("message") or update_or_message
        body = msg.get("body") or {}
        return str(body.get("mid")) if body.get("mid") else None

    def extract_chat_id(self, update: Dict) -> Optional[int]:
        """Извлекает chat_id из update."""
        # Из recipient
        recipient = update.get("message", {}).get("recipient") or {}
        cid = recipient.get("chat_id")
        if cid:
            return cid
        # Из callback
        return update.get("callback", {}).get("chat", {}).get("chat_id")

    def extract_user_id(self, update: Dict) -> Optional[int]:
        """
        Извлекает user_id отправителя из update.
        Для callback-событий приоритет — callback.user,
        для обычных сообщений — message.sender.
        """
        utype = update.get("update_type")
        if utype == "message_callback":
            # В callback главный пользователь — тот, кто нажал кнопку
            user = update.get("callback", {}).get("user") or {}
            uid = user.get("user_id")
            if uid:
                return uid
            # fallback (на случай другой структуры)
            sender = update.get("message", {}).get("sender") or {}
            return sender.get("user_id")
        else:
            sender = (
                    update.get("message", {}).get("sender")
                    or update.get("callback", {}).get("user")
                    or {}
            )
            return sender.get("user_id")

    def extract_text(self, update: Dict) -> str:
        """Извлекает текст сообщения из update."""
        return update.get("message", {}).get("body", {}).get("text", "") or ""

    def extract_text_with_markup(self, update: Dict) -> str:
        """Конвертирует MAX markup в HTML теги."""
        body = update.get("message", {}).get("body", {})
        text = body.get("text", "") or ""
        markup = body.get("markup", [])
        if not markup or not text:
            return text
        from collections import defaultdict
        ranges = defaultdict(dict)
        for m in markup:
            key = (m.get("from", 0), m.get("length", 0))
            if m.get("type") == "link":
                ranges[key]["url"] = m.get("url", "")
            elif m.get("type") == "bold":
                ranges[key]["bold"] = True
            elif m.get("type") == "italic":
                ranges[key]["italic"] = True
        replacements = []
        for (start, length), attrs in ranges.items():
            end = start + length
            open_tag = close_tag = ""
            if "url" in attrs:
                open_tag += f'<a href="{attrs["url"]}">'
                close_tag = "</a>" + close_tag
            if attrs.get("bold"):
                open_tag += "<b>"
                close_tag = "</b>" + close_tag
            if attrs.get("italic"):
                open_tag += "<i>"
                close_tag = "</i>" + close_tag
            if open_tag:
                replacements.append((start, end, open_tag, close_tag))
        result = list(text)
        for start, end, open_tag, close_tag in sorted(replacements, key=lambda x: -x[0]):
            result.insert(end, close_tag)
            result.insert(start, open_tag)
        return "".join(result)

    def extract_text_with_markup(self, update: Dict) -> str:
        """
        Извлекает текст с форматированием из update.
        Конвертирует MAX markup в HTML теги.
        Поддерживает: link, bold, italic, underline.
        """
        body = update.get("message", {}).get("body", {})
        text = body.get("text", "") or ""
        markup = body.get("markup", [])

        if not markup or not text:
            return text

        # Сортируем по позиции, обрабатываем с конца чтобы не сбивать индексы
        # Группируем по позиции: один диапазон может иметь несколько атрибутов
        from collections import defaultdict
        ranges = defaultdict(dict)
        for m in markup:
            key = (m.get("from", 0), m.get("length", 0))
            if m.get("type") == "link":
                ranges[key]["url"] = m.get("url", "")
            elif m.get("type") == "bold":
                ranges[key]["bold"] = True
            elif m.get("type") == "italic":
                ranges[key]["italic"] = True

        # Строим список замен (from, to, open_tag, close_tag)
        replacements = []
        for (start, length), attrs in ranges.items():
            end = start + length
            open_tag = ""
            close_tag = ""
            if "url" in attrs:
                open_tag += f'<a href="{attrs["url"]}">'
                close_tag = "</a>" + close_tag
            if attrs.get("bold"):
                open_tag += "<b>"
                close_tag = "</b>" + close_tag
            if attrs.get("italic"):
                open_tag += "<i>"
                close_tag = "</i>" + close_tag
            if open_tag:
                replacements.append((start, end, open_tag, close_tag))

        # Применяем с конца
        result = list(text)
        for start, end, open_tag, close_tag in sorted(replacements, key=lambda x: -x[0]):
            result.insert(end, close_tag)
            result.insert(start, open_tag)

        return "".join(result)

    def extract_callback_data(self, update: Dict) -> Optional[str]:
        """Извлекает payload из callback-кнопки."""
        return update.get("callback", {}).get("payload")

    def extract_callback_id(self, update: Dict) -> Optional[str]:
        """Извлекает callback_id для answer_callback."""
        return update.get("callback", {}).get("callback_id")

    def extract_attachments(self, update: Dict) -> List[Dict]:
        """
        Извлекает список вложений из входящего сообщения.

        Возвращает список attachment-dict.
        Каждый элемент: {"type": "image"|"video"|..., "payload": {"token": "...", "url": "..."}}
        """
        body = update.get("message", {}).get("body") or {}
        attachments = body.get("attachments") or []
        # Фильтруем: только медиа-вложения (не inline_keyboard)
        return [
            att for att in attachments
            if att.get("type") in ("image", "video", "audio", "file")
        ]

    def get_update_type(self, update: Dict) -> str:
        """Тип update: message_created | message_callback | bot_started | ..."""
        return update.get("update_type", "")


# ---------------------------------------------------------------------------
# Polling dispatcher (минималистичный, аналог aiogram Dispatcher)
# ---------------------------------------------------------------------------

class MaxDispatcher:
    """
    Простой long-polling диспетчер.

    Регистрация хэндлеров:
        dp = MaxDispatcher(bot)

        @dp.on_message("/start")
        async def start_handler(update, bot): ...

        @dp.on_callback("publish_now")
        async def publish_handler(update, bot): ...

        @dp.on_message()   # любое сообщение (fallback)
        async def any_handler(update, bot): ...

    Запуск:
        await dp.start_polling()
    """

    def __init__(self, bot: MaxBot):
        self.bot = bot
        self._message_handlers: List[tuple] = []   # (prefix_or_None, coro)
        self._callback_handlers: List[tuple] = []  # (prefix_or_None, coro)
        self._started_handlers: List = []
        self._marker: Optional[int] = None

    # --- Декораторы ---

    def on_message(self, command: Optional[str] = None):
        """
        Хэндлер входящих сообщений.
        command="/start" — только команда /start
        command=None    — любое сообщение (fallback, последний в списке)
        """
        def decorator(func):
            self._message_handlers.append((command, func))
            return func
        return decorator

    def on_callback(self, prefix: Optional[str] = None):
        """
        Хэндлер callback-кнопок.
        prefix="publish_now" — только callback с payload, начинающимся на "publish_now"
        prefix=None         — любой callback
        """
        def decorator(func):
            self._callback_handlers.append((prefix, func))
            return func
        return decorator

    def on_bot_started(self):
        """Хэндлер события bot_started (пользователь впервые написал боту)."""
        def decorator(func):
            self._started_handlers.append(func)
            return func
        return decorator

    # --- Диспетчеризация ---

    async def _dispatch(self, update: Dict):
        import traceback as _tb
        utype = self.bot.get_update_type(update)
        try:
            if utype == "message_created":
                text = self.bot.extract_text(update)
                for prefix, handler in self._message_handlers:
                    if prefix is not None and (text == prefix or text.startswith(prefix + ' ')):
                        await handler(update, self.bot)
                        return
                for prefix, handler in self._message_handlers:
                    if prefix is None:
                        result = await handler(update, self.bot)
                        if result:
                            return
            elif utype == "message_callback":
                payload = self.bot.extract_callback_data(update) or ""
                for prefix, handler in self._callback_handlers:
                    if prefix is not None and payload.startswith(prefix):
                        await handler(update, self.bot)
                        return
                for prefix, handler in self._callback_handlers:
                    if prefix is None:
                        result = await handler(update, self.bot)
                        if result:
                            return
            elif utype == "bot_started":
                for handler in self._started_handlers:
                    await handler(update, self.bot)
        except Exception as exc:
            log.error(
                f"[MAX] Исключение в хэндлере ({utype}): "
                f"{type(exc).__name__}: {exc}\n{_tb.format_exc()}"
            )
            if utype == "message_callback":
                cb_id = self.bot.extract_callback_id(update)
                if cb_id:
                    try:
                        await self.bot.answer_callback(
                            cb_id,
                            text="❌ Внутренняя ошибка. Попробуйте ещё раз.",
                            notification=True,
                        )
                    except Exception:
                        pass
            elif utype == "message_created":
                chat_id = self.bot.extract_chat_id(update)
                if chat_id:
                    try:
                        await self.bot.send_message(
                            chat_id=chat_id,
                            text="❌ Произошла ошибка. Попробуйте ещё раз или используйте /start",
                        )
                    except Exception:
                        pass

    # --- Polling loop ---

    async def start_polling(
        self,
        timeout: int = 30,
        allowed_types: Optional[List[str]] = None,
    ):
        """
        Запускает long polling. Блокирует до отмены задачи.

        allowed_types — список типов событий (None = все).
        Например: ["message_created", "message_callback", "bot_started"]
        """
        log.info("[MAX] Polling started")
        while True:
            try:
                data = await self.bot.get_updates(
                    marker=self._marker,
                    timeout=timeout,
                    types=allowed_types,
                )
                updates = data.get("updates", [])
                if data.get("marker"):
                    self._marker = data["marker"]

                for update in updates:
                    await self._dispatch(update)

            except MaxNetworkError as e:
                log.warning(f"[MAX] Сетевая ошибка, retry через 5s: {e}")
                await asyncio.sleep(5)
            except MaxAPIError as e:
                log.error(f"[MAX] API ошибка polling: {e}")
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                log.info("[MAX] Polling остановлен")
                break
            except Exception as e:
                log.exception(f"[MAX] Неожиданная ошибка polling: {e}")
                await asyncio.sleep(5)
    async def start_webhook(
        self,
        host: str,
        port: int,
        path: str = "/webhook",
        secret: Optional[str] = None,
    ):
        """
        Запускает aiohttp-сервер для приёма вебхуков от MAX API.

        host   — адрес (127.0.0.1 — только через nginx)
        port   — порт (nginx проксирует сюда)
        path   — URL-путь эндпоинта
        secret — значение X-Max-Bot-Api-Secret для проверки подлинности
        """
        from aiohttp import web

        async def handle(request: web.Request) -> web.Response:
            if secret:
                header = request.headers.get("X-Max-Bot-Api-Secret", "")
                if header != secret:
                    log.warning(
                        f"[MAX] Webhook rejected: bad secret from {request.remote}"
                    )
                    return web.Response(status=403)
            try:
                data = await request.json()
            except Exception:
                return web.Response(status=400)

            asyncio.create_task(self._dispatch(data))
            return web.Response(status=200)

        app = web.Application()
        app.router.add_post(path, handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()
        log.info(f"[MAX] Webhook server listening on {host}:{port}{path}")

        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()
