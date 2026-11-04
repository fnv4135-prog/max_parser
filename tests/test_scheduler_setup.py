"""Schedule of the channel cleanup (13.10).

cleanup_channel_messages removes posts older than 14 days from the city
channels. It ran as 'interval', hours=24, and an interval counts from the bot
start: every restart moved the next run, and with restarts more often than once
a day the cleanup did not run for days (29.09 - 04.10 - 11.10). Now it is a cron
job at a fixed time: whenever the bot starts, the next run is the nearest
02:05 UTC."""
import asyncio
import sys
import types
from datetime import UTC, datetime

import pytest
from apscheduler.triggers.cron import CronTrigger

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from scheduler import jobs  # noqa: E402


@pytest.fixture
def registered_jobs(monkeypatch):
    """The real setup_scheduler, without starting the scheduler and the
    background queues."""
    monkeypatch.setattr(jobs.scheduler, "start", lambda *a, **k: None)

    async def idle():
        return None

    monkeypatch.setattr(jobs, "ai_pool_worker", idle)
    monkeypatch.setattr(jobs, "urgent_worker", idle)

    async def setup():
        jobs.setup_scheduler()
        await asyncio.sleep(0)

    asyncio.run(setup())
    try:
        yield jobs.scheduler
    finally:
        jobs.scheduler.remove_all_jobs()


def test_channel_cleanup_runs_at_a_fixed_daily_time(registered_jobs):
    job = registered_jobs.get_job("cleanup_channel_messages")
    assert isinstance(job.trigger, CronTrigger)
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert fields["hour"] == "2"
    assert fields["minute"] == "5"


@pytest.mark.parametrize("started_at, expected", [
    (datetime(2026, 10, 13, 0, 0, tzinfo=UTC), datetime(2026, 10, 13, 2, 5, tzinfo=UTC)),
    (datetime(2026, 10, 13, 2, 4, tzinfo=UTC), datetime(2026, 10, 13, 2, 5, tzinfo=UTC)),
    (datetime(2026, 10, 13, 2, 6, tzinfo=UTC), datetime(2026, 10, 14, 2, 5, tzinfo=UTC)),
    (datetime(2026, 10, 13, 23, 59, tzinfo=UTC), datetime(2026, 10, 14, 2, 5, tzinfo=UTC)),
])
def test_restart_does_not_move_the_channel_cleanup(registered_jobs, started_at, expected):
    """Whenever the bot starts, the next run is the nearest 02:05 UTC, not
    "a day after the start"."""
    trigger = registered_jobs.get_job("cleanup_channel_messages").trigger
    assert trigger.get_next_fire_time(None, started_at) == expected


@pytest.mark.parametrize("started_at, expected", [
    (datetime(2026, 11, 4, 9, 0, 30, tzinfo=UTC), datetime(2026, 11, 4, 10, 0, tzinfo=UTC)),
    (datetime(2026, 11, 4, 9, 59, tzinfo=UTC), datetime(2026, 11, 4, 10, 0, tzinfo=UTC)),
])
def test_urgent_notice_goes_on_the_hour_not_after_a_restart(registered_jobs, started_at, expected):
    """Once an hour (#81, 04.11): a restart neither moves it nor sends one at once."""
    job = registered_jobs.get_job("urgent_notices")
    assert isinstance(job.trigger, CronTrigger)
    assert job.trigger.get_next_fire_time(None, started_at) == expected
    assert registered_jobs.get_job("check_urgent") is None              # the 5-minute edit of the counter is gone
