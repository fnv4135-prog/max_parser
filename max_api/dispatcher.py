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

A button press (message_callback) runs inside a Press (max_api/press.py): it
is answered within press.ANSWER_AFTER seconds whatever the handler does, a
second press of the same admin while one is being handled is answered "busy"
and dropped, and every press is measured ([PRESS], [PRESS_SLOW]).
Events are handled concurrently, from the webhook and from polling alike: one
admin's slow action does not hold up another admin.
"""
import asyncio
import logging
import time
import traceback
from typing import Awaitable, Callable, List, Optional, Tuple

from aiohttp import web

from max_api import press
from max_api.client import MaxBot
from max_api.errors import MaxAPIError, MaxNetworkError
from max_api.updates import Update

log = logging.getLogger("max_api")

Handler = Callable[[Update, MaxBot], Awaitable[Optional[bool]]]
RETRY_PAUSE = 5                     # seconds after a failed poll
FAILURE_TEXT = "❌ Не получилось. Попробуйте ещё раз или откройте /start"
DONE_TEXT = "Готово. Откройте раздел заново или /start"
NEXT_SCREEN_FAILED = "⚠️ Следующий экран не открылся - откройте раздел заново"
SECRET_HEADER = "X-Max-Bot-Api-Secret"
DELAY_WARN_SECONDS = 2              # an event that took longer to reach the bot is logged ([MAX_DELAY])

_activity: dict = {}                # user_id -> how many events came from that user


def activity(user_id) -> int:
    """How many events (presses, messages) the user has sent. A handler that
    waits for minutes (/parse_now) compares it before and after: if the
    admin did something meanwhile, it must not take over their screen."""
    return _activity.get(user_id, 0)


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
    def __init__(self, bot: MaxBot, way_out: Optional[list] = None):
        """way_out - buttons (rows) for a screen left without any: after a
        failure or a "⏳" nobody replaced (the bot's main menu)."""
        self.bot = bot
        self.way_out = way_out
        self._message_handlers: List[Tuple[Optional[str], Handler]] = []
        self._callback_handlers: List[Tuple[Optional[str], Handler]] = []
        self._started_handlers: List[Handler] = []
        self._press_listeners: List[Callable[[Update], None]] = []
        self._marker: Optional[int] = None
        self._tasks: set = set()      # events in progress (a task needs a reference to live)
        self._pressing: dict = {}     # user_id -> the Press being handled for that admin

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

    def on_any_press(self, func: Callable[[Update], None]) -> Callable[[Update], None]:
        """func(update) runs before the handler of every press, whatever the
        button: a screen that started text input learns that the admin left it
        with another button (handlers/ai_filter.py). Must be quick and sync;
        its error is logged and does not stop the press."""
        self._press_listeners.append(func)
        return func

    def _notify_press(self, update: Update) -> None:
        for listener in self._press_listeners:
            try:
                listener(update)
            except Exception as exc:
                log.error(f"[MAX] press listener {getattr(listener, '__name__', listener)}: "
                          f"{type(exc).__name__}: {exc}")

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
        if update.user_id:
            _activity[update.user_id] = _activity.get(update.user_id, 0) + 1
        _log_delay(raw, update)
        if update.type == "message_callback" and update.callback_id:
            await self._press(update)
            return
        try:
            if update.type == "message_created":
                await self._first(self._message_handlers, update,
                                  lambda c: update.text == c or update.text.startswith(c + " "))
            elif update.type == "message_callback":          # no callback_id: nothing to answer
                self._notify_press(update)
                payload = update.callback_data or ""
                await self._first(self._callback_handlers, update, payload.startswith)
            elif update.type == "bot_started":
                for handler in self._started_handlers:
                    await handler(update, self.bot)
        except Exception as exc:
            log.error(f"[MAX] Исключение в хэндлере ({update.type}): "
                      f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")
            await self._report_failure(update)

    async def _press(self, update: Update) -> None:
        """A button press: answered at once; one at a time per screen of an
        admin (the message the button is on). Another screen of the same
        admin - a fresh /start menu while a plan is being rebuilt - is not
        held up (review 23.10: one lock per admin froze every button for the
        whole of a long action)."""
        current = press.Press(self.bot, update.callback_id, update.callback_data,
                              update.user_id, update.chat_id, update.message_id)
        key = (update.user_id, update.message_id)
        running = self._pressing.get(key)
        if running is not None:
            age = time.monotonic() - running.started
            log.info(f"[PRESS_BUSY] {current.action} while {running.action} is handled for {age:.0f}s: "
                     f"dropped (user={update.user_id})")
            await self._answer_quietly(update.callback_id, press.BUSY_TEXT.format(round(age)))
            return
        self._pressing[key] = current
        loop = asyncio.get_running_loop()
        stuck = loop.call_later(press.STUCK_AFTER, self._report_stuck, current)
        release = loop.call_later(press.RELEASE_AFTER, self._release, key, current)
        try:
            with press.PressScope(current):
                failed = False
                try:
                    self._notify_press(update)
                    payload = update.callback_data or ""
                    await self._first(self._callback_handlers, update, payload.startswith)
                except Exception as exc:
                    failed = True
                    log.error(f"[MAX] Исключение в хэндлере ({update.type}): "
                              f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")
                await self._settle_screen(current, failed)
        finally:
            stuck.cancel()
            release.cancel()
            if self._pressing.get(key) is current:
                del self._pressing[key]
        await current.settled()

    def _report_stuck(self, current: "press.Press") -> None:
        log.warning(f"[PRESS_STUCK] {current.action} still handled after {press.STUCK_AFTER}s "
                    f"(user={current.user_id})")

    def _release(self, key, current: "press.Press") -> None:
        """A handler that never ends must not lock the screen forever."""
        if self._pressing.get(key) is current:
            del self._pressing[key]
            current.released = True
            log.error(f"[PRESS_STUCK] {current.action}: still handled after {press.RELEASE_AFTER}s, "
                      f"the screen is free for new presses (user={current.user_id})")

    async def _settle_screen(self, current: "press.Press", failed: bool) -> None:
        """What the admin is left with when the handler is done.
        - It failed: a pop-up if the press is not answered yet, and the screen
          says so where the admin looks - instead of "⏳", or a new message.
        - "⏳" is still on the screen (the handler never redrew it, or its
          redraw failed): the screen gets a way out instead of "⏳" without
          buttons."""
        if current.released:
            # The screen was freed (RELEASE_AFTER) and may show another press's
            # result by now: this late handler does not touch it (review 23.10).
            return
        done = current.result_note           # what is done already stays the message
        told_by_popup = failed and current.answered is None
        if told_by_popup:
            current.answer(f"{done}. {NEXT_SCREEN_FAILED}" if done else FAILURE_TEXT)
        stale_progress = current.progress_shown and not current.redrawn
        if not stale_progress and not (failed and not told_by_popup):
            return
        if not failed:
            log.warning(f"[PRESS_STUCK] {current.action}: the action ended with \"⏳\" on the screen - "
                        f"replaced with a way out (user={current.user_id})")
        if done:
            text = f"{done}\n\n{NEXT_SCREEN_FAILED}"
        else:
            text = FAILURE_TEXT if failed else DONE_TEXT
        try:
            if stale_progress and current.message_id:
                await self.bot.edit_message(current.message_id, text, attachments=self._way_out())
            elif current.chat_id:                   # failed after the press was answered: no pop-up left
                await self.bot.send_message(chat_id=current.chat_id, text=text, attachments=self._way_out())
        except Exception as e:
            log.warning(f"[MAX] не удалось сообщить админу об итоге: {e}")

    def _way_out(self) -> Optional[list]:
        from max_api.keyboard import inline_keyboard
        return [inline_keyboard(self.way_out)] if self.way_out else None

    async def _answer_quietly(self, callback_id: str, text: str) -> None:
        try:
            await self.bot.send_answer(callback_id, text, timeout=press.ANSWER_TIMEOUT)
        except Exception as e:
            log.warning(f"[PRESS] answer not taken: {type(e).__name__}: {e}")

    def _spawn(self, raw: dict) -> None:
        task = asyncio.create_task(self._dispatch(raw))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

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
            if update.type == "message_created" and update.chat_id:
                await self.bot.send_message(
                    chat_id=update.chat_id, text="❌ Произошла ошибка. Попробуйте ещё раз или используйте /start")
        except Exception as e:
            log.warning(f"[MAX] не удалось сообщить админу об ошибке: {e}")

    # --- long polling --------------------------------------------------------

    async def start_polling(self, timeout: int = 30, allowed_types: Optional[List[str]] = None) -> None:
        """Polls GET /updates until cancelled. Each event is handled in its own
        task, as from the webhook: before, polling handled them one by one,
        and one admin's long action held up every other event."""
        log.info("[MAX] Polling started")
        while True:
            try:
                data = await self.bot.get_updates(marker=self._marker, timeout=timeout, types=allowed_types)
                if data.get("marker"):
                    self._marker = data["marker"]
                for raw in data.get("updates", []):
                    self._spawn(raw)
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
            self._spawn(raw)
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
