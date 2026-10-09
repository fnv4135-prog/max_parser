"""ADMIN_NOTICES switch (10.10): with it empty the bot neither sends nor edits
the "План на сегодня" summary and the urgent notice. Every edit of such a
message reached the admins as a push: the summary was edited after each city,
the urgent notice every few minutes."""
import asyncio
import sys
import types

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from scheduler import autopilot_jobs as aj  # noqa: E402
from scheduler import jobs  # noqa: E402


class Recorder:
    """Any call to the bot is a failure here: nothing may reach MAX."""
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            self.calls.append(name)
            return {"message": {"body": {"mid": "mid.1"}}}
        return call


@pytest.fixture
def bot(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(aj, "get_bot", lambda: recorder)
    monkeypatch.setattr(jobs, "get_bot", lambda: recorder)
    monkeypatch.setattr(jobs.db, "get_urgent_count", lambda: 3)
    # a city with a plan and an admin chat: the summary would really be sent
    monkeypatch.setattr(aj.db, "get_autopilot_settings", lambda folder_id: {"is_enabled": 1})
    monkeypatch.setattr(aj.db, "get_scheduled_by_folder", lambda folder_id: [{"id": 1}])
    monkeypatch.setattr(aj.db, "get_all_autopilot_settings", lambda: [])
    monkeypatch.setattr(aj.db, "get_admin_chat", lambda user_id: 5)
    monkeypatch.setattr(aj.db, "get_bot_message", lambda key: None)
    monkeypatch.setattr(aj.db, "save_bot_message", lambda *a: None)
    return recorder


@pytest.mark.parametrize("value", ["", "0"])
def test_switch_off_sends_and_edits_nothing(bot, monkeypatch, value):
    monkeypatch.setenv("ADMIN_NOTICES", value)
    asyncio.run(jobs._notify_urgent_admins())
    asyncio.run(jobs.check_urgent_notify())
    asyncio.run(aj.send_morning_report(1))
    assert bot.calls == []


def test_switch_on_sends_both(bot, monkeypatch):
    monkeypatch.setenv("ADMIN_NOTICES", "1")
    asyncio.run(jobs._notify_urgent_admins())
    asyncio.run(aj.send_morning_report(1))
    assert bot.calls == ["send_message_to_user", "send_message"]
