"""The loop watchdog reports a frozen event loop and where it froze (#48)."""
import asyncio
import logging
import time

from utils.loop_watchdog import LoopWatchdog


def block_the_loop_on_purpose():
    time.sleep(0.6)          # synchronous work inside the event loop


async def scenario():
    watchdog = LoopWatchdog(threshold=0.3, tick=0.05)
    task = watchdog.start()
    await asyncio.sleep(0.2)
    block_the_loop_on_purpose()
    await asyncio.sleep(0.2)
    task.cancel()
    watchdog.stop()


async def calm():
    # A generous threshold: a busy CI machine may pause a process for a moment,
    # and this test must not turn such a pause into a flaky failure.
    watchdog = LoopWatchdog(threshold=1.0, tick=0.05)
    task = watchdog.start()
    for _ in range(10):
        await asyncio.sleep(0.05)
    task.cancel()
    watchdog.stop()


def test_frozen_loop_is_reported_with_the_blocking_line(caplog):
    caplog.set_level(logging.WARNING)
    asyncio.run(scenario())
    messages = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[LOOP_LAG]")]
    duration = [m for m in messages if "was blocked for" in m]
    where = [m for m in messages if "main thread at" in m]
    assert duration and float(duration[0].split("for ")[1].rstrip("s")) >= 0.3
    assert len(where) == 1 and "block_the_loop_on_purpose" in where[0]


def test_calm_loop_writes_nothing(caplog):
    caplog.set_level(logging.WARNING)
    asyncio.run(calm())
    assert not [r for r in caplog.records if r.getMessage().startswith("[LOOP_LAG]")]
