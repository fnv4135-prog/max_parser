# utils/loop_watchdog.py
"""
Сторож цикла событий (#48): ловит моменты, когда бот целиком "замирает".

Бот обрабатывает нажатия админа и разбор источников в одном цикле событий.
Если какой-то код долго работает, не отдавая управление (синхронный запрос к
базе, тяжёлое вычисление), ждут все нажатия. Замер [REVIEW_TIMING] этого не
видит: его часы запускаются, когда обработчик уже начал работать.

Два сторожа:
  - сердцебиение внутри цикла: отметка "живой" каждые TICK секунд. Если
    следующая пришла с опозданием больше THRESHOLD, пишется
    [LOOP_LAG] loop was blocked for N.Ns - сколько длилось замирание;
  - отдельный поток снаружи цикла: если отметки нет дольше THRESHOLD, он
    один раз за замирание пишет, на какой строке стоит поток цикла:
    [LOOP_LAG] loop blocked N.Ns so far, main thread at: <последние строки стека>.
    По ним виден виновник.
"""
import asyncio
import logging
import sys
import threading
import time
import traceback

log = logging.getLogger(__name__)

TICK = 0.25          # как часто цикл отмечается
THRESHOLD = 1.0      # замирание дольше этого уже заметно человеку
STACK_LINES = 8      # сколько последних кадров стека писать


class LoopWatchdog:
    def __init__(self, threshold: float = THRESHOLD, tick: float = TICK):
        self.threshold = threshold
        self.tick = tick
        self.last_beat = time.monotonic()
        self.loop_thread_id = threading.get_ident()
        self._reported = False
        self._stop = threading.Event()

    async def heartbeat(self) -> None:
        while True:
            now = time.monotonic()
            gap = now - self.last_beat
            if gap - self.tick > self.threshold:
                log.warning(f"[LOOP_LAG] loop was blocked for {gap - self.tick:.1f}s")
            self.last_beat = now
            self._reported = False
            await asyncio.sleep(self.tick)

    def _watch(self) -> None:
        while not self._stop.wait(self.tick):
            stalled = time.monotonic() - self.last_beat
            if stalled > self.threshold and not self._reported:
                self._reported = True
                frame = sys._current_frames().get(self.loop_thread_id)
                where = "".join(traceback.format_stack(frame)[-STACK_LINES:]) if frame else "unknown\n"
                log.warning(f"[LOOP_LAG] loop blocked {stalled:.1f}s so far, main thread at:\n{where.rstrip()}")

    def start(self) -> asyncio.Task:
        """Запускать изнутри работающего цикла событий."""
        self.loop_thread_id = threading.get_ident()
        self.last_beat = time.monotonic()
        threading.Thread(target=self._watch, name="loop-watchdog", daemon=True).start()
        return asyncio.get_running_loop().create_task(self.heartbeat())

    def stop(self) -> None:
        self._stop.set()
