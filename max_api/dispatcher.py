"""MaxDispatcher: an incoming event to its handler; events from a webhook or by polling.

    dp = MaxDispatcher(bot)

    @dp.on_message("/start")          # a command: "/start" or "/start ..."
    async def start(update: Update, bot): ...

    @dp.on_callback("ap_review|")     # a button whose payload starts with it
    async def review(update: Update, bot): ...

    @dp.on_message()                  # any message no command took; returns
    async def any_text(update, bot):  # True when it handled it
        ...

Handlers registered first win. A handler that raises is logged with its
traceback and the admin gets a short error message instead of silence.
"""
import asyncio
import logging
import time
import traceback
from typing import Awaitable, Callable, List, Optional, Tuple

from aiohttp import web

from max_api.client import MaxBot
from max_api.errors import MaxAPIError, MaxNetworkError
from max_api.updates import Update

log = logging.getLogger("max_api")

Handler = Callable[[Update, MaxBot], Awaitable[Optional[bool]]]
RETRY_PAUSE = 5                     # seconds after a failed poll
SECRET_HEADER = "X-Max-Bot-Api-Secret"
DELAY_WARN_SECONDS = 2              # an event that took longer to reach the bot is logged ([MAX_DELAY])


def _log_delay(raw: dict, update: Update) -> None:
    """How long MAX took to hand the event to the bot (#81): a slow button is
    either MAX or the bot, and only this line tells them apart. timestamp -
    when MAX created the event, ms."""
    created = raw.get("timestamp")
    if not isinstance(created, (int, float)) or isinstance(created, bool):
        return
    delay = time.time() - created / 1000
    if delay > DELAY_WARN_SECONDS:
        log.warning(f"[MAX_DELAY] {update.type} пришло через {delay:.1f} с после создания "
                    f"(user={update.user_id})")


class MaxDispatcher:
    def __init__(self, bot: MaxBot):
        self.bot = bot
        self._message_handlers: List[Tuple[Optional[str], Handler]] = []
        self._callback_handlers: List[Tuple[Optional[str], Handler]] = []
        self._started_handlers: List[Handler] = []
        self._marker: Optional[int] = None
        self._tasks: set = set()      # webhook events in progress (a task needs a reference to live)

    # --- registration --------------------------------------------------------

    def on_message(self, command: Optional[str] = None):
        def decorator(func: Handler) -> Handler:
            self._message_handlers.append((command, func))
            return func
        return decorator

    def on_callback(self, prefix: Optional[str] = None):
        def decorator(func: Handler) -> Handler:
            self._callback_handlers.append((prefix, func))
            return func
        return decorator

    def on_bot_started(self):
        def decorator(func: Handler) -> Handler:
            self._started_handlers.append(func)
            return func
        return decorator

    # --- dispatching ---------------------------------------------------------

    async def _dispatch(self, raw: dict) -> None:
        if not isinstance(raw, dict):
            log.warning(f"[MAX] событие не объект, пропущено: {str(raw)[:200]!r}")
            return
        update = Update.parse(raw)
        _log_delay(raw, update)
        try:
            if update.type == "message_created":
                await self._first(self._message_handlers, update,
                                  lambda c: update.text == c or update.text.startswith(c + " "))
            elif update.type == "message_callback":
                payload = update.callback_data or ""
                await self._first(self._callback_handlers, update, payload.startswith)
            elif update.type == "bot_started":
                for handler in self._started_handlers:
                    await handler(update, self.bot)
        except Exception as exc:
            log.error(f"[MAX] Исключение в хэндлере ({update.type}): "
                      f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")
            await self._report_failure(update)

    async def _first(self, handlers, update: Update, matches) -> None:
        """The first handler whose key matches; then the catch-all ones in
        order until one returns True."""
        for key, handler in handlers:
            if key is not None and matches(key):
                await handler(update, self.bot)
                return
        for key, handler in handlers:
            if key is None and await handler(update, self.bot):
                return

    async def _report_failure(self, update: Update) -> None:
        try:
            if update.type == "message_callback" and update.callback_id:
                await self.bot.answer_callback(update.callback_id, "❌ Внутренняя ошибка. Попробуйте ещё раз.")
            elif update.type == "message_created" and update.chat_id:
                await self.bot.send_message(
                    chat_id=update.chat_id, text="❌ Произошла ошибка. Попробуйте ещё раз или используйте /start")
        except Exception as e:
            log.warning(f"[MAX] не удалось сообщить админу об ошибке: {e}")

    # --- long polling --------------------------------------------------------

    async def start_polling(self, timeout: int = 30, allowed_types: Optional[List[str]] = None) -> None:
        """Polls GET /updates until cancelled; events are handled one by one."""
        log.info("[MAX] Polling started")
        while True:
            try:
                data = await self.bot.get_updates(marker=self._marker, timeout=timeout, types=allowed_types)
                if data.get("marker"):
                    self._marker = data["marker"]
                for raw in data.get("updates", []):
                    await self._dispatch(raw)
            except asyncio.CancelledError:
                log.info("[MAX] Polling остановлен")
                raise
            except MaxNetworkError as e:
                log.warning(f"[MAX] Сетевая ошибка, retry через {RETRY_PAUSE}s: {e}")
                await asyncio.sleep(RETRY_PAUSE)
            except MaxAPIError as e:
                log.error(f"[MAX] API ошибка polling: {e}")
                await asyncio.sleep(RETRY_PAUSE)
            except Exception as e:
                log.exception(f"[MAX] Неожиданная ошибка polling: {e}")
                await asyncio.sleep(RETRY_PAUSE)

    # --- webhook -------------------------------------------------------------

    def webhook_app(self, path: str = "/webhook", secret: Optional[str] = None) -> web.Application:
        """aiohttp application that takes MAX's events. MAX waits for the
        answer, so an event is handled in the background and 200 goes at once."""

        async def handle(request: web.Request) -> web.Response:
            if secret and request.headers.get(SECRET_HEADER, "") != secret:
                log.warning(f"[MAX] Webhook rejected: bad secret from {request.remote}")
                return web.Response(status=403)
            try:
                raw = await request.json()
            except Exception:
                return web.Response(status=400)
            if not isinstance(raw, dict):
                return web.Response(status=400)
            task = asyncio.create_task(self._dispatch(raw))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return web.Response(status=200)

        app = web.Application()
        app.router.add_post(path, handle)
        return app

    async def start_webhook(self, host: str, port: int, path: str = "/webhook",
                            secret: Optional[str] = None) -> None:
        """Serves the webhook until cancelled (host 127.0.0.1: nginx in front)."""
        runner = web.AppRunner(self.webhook_app(path, secret))
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        log.info(f"[MAX] Webhook server listening on {host}:{port}{path}")
        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()
