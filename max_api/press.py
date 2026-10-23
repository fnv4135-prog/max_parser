"""A button press: answered at once, one at a time per admin, measured (#81, 23.10).

What the admin sees (owner's decision 23.10):
- the button stops spinning within ANSWER_AFTER seconds, whatever the handler
  does and however slow MAX is: the press is answered once, in the background,
  either with the handler's own text or, if the handler is still busy, empty;
- a second press while the first is still being handled is answered at once
  ("⏳ Ещё выполняю...") and does nothing else: no double publication, no two
  handlers racing over the same admin's screen;
- a long action shows progress on the screen (`progress`), the result comes
  on the same screen.

Before, a handler answered the press when it was done: the button spun for the
whole action, and on 22.10 MAX not answering in 60 s turned a replacement that
had worked into "Внутренняя ошибка" (TimeoutError in answer_callback).

The dispatcher opens a Press for every message_callback and keeps it in a
context variable; MaxBot.answer_callback for that press goes through it, and
MaxBot's message calls mark when the admin's screen first changed. One [PRESS]
line per press: when it was answered, when the screen changed, when the action
ended (scripts/daily_check.py sums them by button).
"""
import asyncio
import logging
import time
from contextvars import ContextVar
from typing import Optional

log = logging.getLogger("max_api.press")

ANSWER_AFTER = 0.3        # s: the handler has not answered by then - an empty answer stops the spinner
ANSWER_TIMEOUT = 10       # s: one answer request; it runs in the background, nobody waits for it
SLOW_SCREEN = 1.0         # s: the screen changed later than this - [PRESS_SLOW]
PROGRESS_TIMEOUT = 5      # s: MAX slow to show "⏳" - the action goes on without waiting longer
PROGRESS_LIMIT = 10       # s: the "⏳" request itself; a change of the screen waits for it at most this
BUSY_TEXT = "⏳ Ещё выполняю предыдущее нажатие ({} с), подождите"
STUCK_AFTER = 60          # s: a press still handled - [PRESS_STUCK] in the log
RELEASE_AFTER = 600       # s: the admin's screen is freed for new presses even if the handler still runs

_current: ContextVar[Optional["Press"]] = ContextVar("max_press", default=None)
_tasks: set = set()       # answers in flight: a task needs a reference to live


def current() -> Optional["Press"]:
    """The press being handled in this task, or None."""
    return _current.get()


def action_of(payload: Optional[str]) -> str:
    """The button without its ids: "ap_replace|19|7|0|..." -> "ap_replace"."""
    return (payload or "").split("|", 1)[0] or "?"


class Press:
    def __init__(self, bot, callback_id: str, payload: Optional[str], user_id, chat_id, message_id):
        self.bot = bot
        self.callback_id = callback_id
        self.action = action_of(payload)
        self.user_id = user_id
        self.chat_id = chat_id
        self.message_id = message_id
        self.started = time.monotonic()
        self.answered: Optional[float] = None      # when the answer was sent off
        self.answer_ok: Optional[float] = None     # when MAX confirmed it
        self.answer_error: Optional[str] = None
        self.screen: Optional[float] = None        # when the admin's screen first changed
        self.done: Optional[float] = None
        self.late_texts: list = []
        self.progress_shown = False                # "⏳ ..." is on the screen, without buttons
        self.redrawn = False                       # the screen changed after the last "⏳"
        self.progress_task: Optional[asyncio.Task] = None
        self.result_note: Optional[str] = None     # what the action already did (progress(result=...))
        self.released = False                      # the dispatcher freed the screen (RELEASE_AFTER)
        self.auto = False                          # the answer was the dispatcher's, not the handler's
        self._answer_task: Optional[asyncio.Task] = None

    # --- answering -------------------------------------------------------------

    def answer(self, text: Optional[str] = None, auto: bool = False) -> None:
        """Answers the press once, without waiting for MAX. auto - the
        dispatcher answers for the handler (it was slow, or it never
        answered). A text after the press was answered can no longer be shown
        as a pop-up ([PRESS_LATE]): what matters goes on the screen."""
        if self.answered is not None:
            if text:
                self.late_texts.append(text)
                if self.auto:
                    # The handler was slower than ANSWER_AFTER: the pop-up is
                    # skipped, the screen carries the result (owner, 23.10:
                    # pop-ups are quick or not at all).
                    log.info(f"[PRESS_LATE] {self.action}: pop-up too late, not shown: {text[:80]!r}")
                else:
                    # The handler answered twice: a mistake in the handler.
                    log.warning(f"[PRESS_LATE] {self.action}: answered twice, the second pop-up "
                                f"is never shown: {text[:80]!r}")
            return
        self.answered = time.monotonic()
        self.auto = auto
        self._answer_task = asyncio.get_running_loop().create_task(self._send(text))
        _tasks.add(self._answer_task)
        self._answer_task.add_done_callback(_tasks.discard)

    async def settled(self) -> None:
        """Waits for the answer request (it never raises). The dispatcher
        calls it after the admin is free to press again."""
        if self._answer_task is not None:
            await asyncio.shield(self._answer_task)

    async def _send(self, text: Optional[str]) -> None:
        try:
            await self.bot.send_answer(self.callback_id, text, timeout=ANSWER_TIMEOUT)
            self.answer_ok = time.monotonic()
        except Exception as e:                      # the action goes on: the answer is only "pressed"
            self.answer_error = f"{type(e).__name__}: {e}"[:120]
            log.warning(f"[PRESS] {self.action}: MAX did not take the answer to the press: {self.answer_error}")

    # --- the screen ----------------------------------------------------------

    def touched(self, chat_id=None, user_id=None, message_id=None) -> None:
        """MaxBot sends, edits or deletes a message: if it is the admin's
        screen (this press's message, or a new message in the admin's chat or
        dialog), the first such moment is when the admin saw a change. A post
        sent to a channel is not the screen."""
        if self.done is not None or not (
                (message_id is not None and str(message_id) == str(self.message_id))
                or (chat_id is not None and str(chat_id) in (str(self.chat_id), str(self.user_id)))
                or (user_id is not None and str(user_id) == str(self.user_id))):
            return
        if self.screen is None:
            self.screen = time.monotonic()
        if self.progress_shown and asyncio.current_task() is not self.progress_task:
            self.redrawn = True

    async def before_screen_change(self, message_id) -> None:
        """A change of the pressed screen waits for the "⏳" edit to finish:
        MAX applies them in the order they arrive, and a slow "⏳" overtaking
        the result would leave the admin with "⏳" and no buttons after the
        action is done (review 23.10). The "⏳" edit itself does not wait."""
        task = self.progress_task
        if (task is not None and not task.done() and str(message_id) == str(self.message_id)
                and asyncio.current_task() is not task):
            await asyncio.wait({task})

    # --- the end ---------------------------------------------------------------

    def finish(self) -> None:
        self.done = time.monotonic()
        self.answer(auto=True)                      # the handler did not answer: an empty answer

    def report(self) -> None:
        """One line per press; WARNING when the admin waited for the screen
        longer than SLOW_SCREEN without a change."""
        def ago(moment):
            return f"{moment - self.started:.2f}s" if moment is not None else "-"
        total = self.done - self.started
        line = (f"{self.action} answer={ago(self.answered)} ok={ago(self.answer_ok)} "
                f"screen={ago(self.screen)} total={total:.2f}s user={self.user_id}")
        first_change = (self.screen if self.screen is not None else self.done) - self.started
        if first_change > SLOW_SCREEN:
            log.warning(f"[PRESS_SLOW] {line}: the screen did not change for {first_change:.1f}s")
        else:
            log.info(f"[PRESS] {line}")


class PressScope:
    """The dispatcher's frame around one press: the context variable, the
    automatic answer after ANSWER_AFTER, the report."""

    def __init__(self, press: Press):
        self.press = press
        self._token = None
        self._timer = None

    def __enter__(self):
        self._token = _current.set(self.press)
        self._timer = asyncio.get_running_loop().call_later(ANSWER_AFTER, self.press.answer, None, True)
        return self.press

    def __exit__(self, *exc):
        self._timer.cancel()
        self.press.finish()
        self.press.report()
        _current.reset(self._token)
        return False


async def progress(bot, text: str, result: Optional[str] = None) -> None:
    """A long action: its screen says what is going on at once (text only: the
    media and the buttons stay, a press on them is answered "busy"). The result
    replaces it; if the handler never redraws the screen, the dispatcher does
    (MaxDispatcher._settle_screen). Outside a press - nothing to show it on.

    result - what is already done ("✅ Пост заменён"): it is shown above
    "⏳ text" at once, and it stays on the screen whatever happens next - a
    next screen that does not open is not a reason to tell the admin the
    action failed.

    The edit is not cancelled when MAX is slow: the handler waits for it at
    most PROGRESS_TIMEOUT and goes on, and its own change of the screen waits
    for it (Press.before_screen_change); the edit itself gives up after
    PROGRESS_LIMIT."""
    press = current()
    if press is None or not press.message_id:
        return
    previous = press.progress_task
    if previous is not None and not previous.done():
        await asyncio.wait({previous})

    async def show() -> None:
        try:
            # Только текст: медиа и кнопки остаются. Правка, убирающая фото, а следом
            # возвращающая его, у MAX шла до 10 с, и приложение админа зависало
            # на промежуточном экране (23.10). Нажатия на старые кнопки ловит
            # защита от повторного нажатия.
            await bot.edit_message(press.message_id, shown, attachments=None, timeout=PROGRESS_LIMIT)
        except Exception as e:
            press.progress_shown = False            # the old screen with its buttons is still there
            log.warning(f"[PRESS] {press.action}: progress not shown: {type(e).__name__}: {e}")

    shown = f"{result}\n\n⏳ {text}" if result else f"⏳ {text}"
    if result:
        press.result_note = result
    press.progress_shown, press.redrawn = True, False
    press.progress_task = asyncio.get_running_loop().create_task(show())
    _tasks.add(press.progress_task)
    press.progress_task.add_done_callback(_tasks.discard)
    done, _ = await asyncio.wait({press.progress_task}, timeout=PROGRESS_TIMEOUT)
    if not done:
        log.warning(f"[PRESS] {press.action}: progress not shown in {PROGRESS_TIMEOUT}s, going on")


async def before_screen_change(message_id) -> None:
    """MaxBot calls it before it edits or deletes a message."""
    press = current()
    if press is not None:
        await press.before_screen_change(message_id)
