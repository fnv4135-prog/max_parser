"""Shared test setup.

The bot's modules read their settings at import time: `config` reads ADMIN_ID
from the environment and `handlers.ad` opens the SQLite database at the
relative path data/news.db. So the environment and the working directory are
set up here, before any project module is imported: every test run works on
its own temporary database and never touches data/news.db of a real bot.

The per-folder switches are cleared for the same reason: `config` loads .env
from the project folder, and a developer's local .env must not change what
the tests see. A test that needs a switch sets it itself.
"""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ADMIN_ID"] = "1"
os.environ["ADMIN_NOTICES"] = "1"           # notices on by default; tests of the switch clear it
for _switch in ("VIDEO_FOLDERS", "VK_VIDEO_FOLDERS", "PHOTO_PRELOAD_FOLDERS",
                "AI_API_FOLDERS", "POLZA_API_KEY"):    # a local .env must never reach a paid API
    os.environ[_switch] = ""                # load_dotenv does not override what is set
_workdir = tempfile.mkdtemp(prefix="max_parser_tests_")
os.chdir(_workdir)
sys.path.insert(0, str(ROOT / "tests"))    # shared test doubles: tests/fakes.py


@pytest.fixture(autouse=True)
def clean_state_and_db():
    """Every test starts from empty in-memory state and the same small
    database: one city with two publish channels."""
    import state
    from database import Database

    for name, value in vars(state).items():
        if name.startswith("user_") and isinstance(value, dict):
            value.clear()
    from utils import media_preload, post_sender
    media_preload._failed_at.clear()
    post_sender._video_token_cache.clear()
    Database._weights = None                 # word frequencies of post prints: counted from this test's prints
    delivery = sys.modules.get("scheduler.delivery")
    if delivery is not None:                 # the process that delivers: a new one for each test
        delivery._inflight.clear()
        delivery._process_started = None
    pool = sys.modules.get("scheduler.autopilot_jobs")
    if pool is not None:                     # the AI pool queue: "Заменить" marks cities hungry
        pool._hungry.clear()
        pool._pool_hour.clear()
        pool._plan_short.clear()
        pool._pool_cursor = None
    urgent = sys.modules.get("scheduler.urgent")
    if urgent is not None:                   # the urgent queue's hourly counters
        urgent._hour.clear()
        import asyncio
        urgent._publish_all_lock = asyncio.Lock()    # a lock is bound to the loop of the test that waited on it
    owner = sys.modules.get("scheduler.owner_report")
    if owner is not None:                    # signals caught from the log, not yet in the base
        owner._pending.clear()
        import asyncio
        owner._lock = asyncio.Lock()
    conn = sqlite3.connect(Database().db_path)
    for table in ("scheduled_posts", "posts", "publish_channels", "sources", "autopilot_settings",
                  "circuit_breaker_state", "folders", "stop_words", "post_deletions", "removed_by_admin", "tg_invite_peers",
                  "urgent_posts", "urgent_cities", "urgent_admins", "urgent_words",
                  "ai_regions", "ai_region_words", "folder_ai_settings", "ai_settings_log",
                  "rejected_posts", "post_prints", "plan_state",
                  "bot_messages", "autopilot_summary_messages", "owner_alerts", "monitor_state"):
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT INTO folders (id, name) VALUES (1, 'Город')")
    from filter_fixtures import copy_seed_into
    copy_seed_into(conn)                     # ИИ-фильтр в городах 1-33, как на сервере (#26)
    conn.executemany(
        "INSERT INTO publish_channels (folder_id, channel_id, channel_name, signature) VALUES (1, ?, ?, ?)",
        [("-501", "Канал А", "Подпись А"), ("-502", "Канал Б", None)],
    )
    conn.commit()
    conn.close()
    yield


@pytest.fixture(autouse=True)
def shared_books(tmp_path, monkeypatch):
    """The shared books of both bots (bots_core.tg_identity, vk_identity) are
    real code: each test gets its own files, never /root/bots/shared, and the
    process memory of the books starts empty."""
    from bots_core import tg_identity, vk_identity
    monkeypatch.setenv("TG_IDENTITY_DB", str(tmp_path / "tg_identity.db"))
    monkeypatch.setenv("VK_IDENTITY_DB", str(tmp_path / "vk_identity.db"))
    for module in (tg_identity, vk_identity):
        monkeypatch.setattr(module._store, "_ready", set())
        monkeypatch.setattr(module._store, "failures", 0)
        monkeypatch.setattr(module._store, "_down_since", None)
        monkeypatch.setattr(module._store, "_retry_at", 0.0)
        monkeypatch.setattr(module._store, "ok", True)
    for memory in (tg_identity._peers, tg_identity._floods, tg_identity._method_floods, tg_identity._budget,
                   vk_identity._groups, vk_identity._circuits, vk_identity._budget):
        memory.clear()


@pytest.fixture(autouse=True)
def bot_touches_only_its_own_messages(caplog):
    """MAX refuses to edit or delete a user's message in a dialog. Handlers
    catch that error, so it would pass unnoticed; this makes it a failure (#36).
    The same for HTML built as a plain str (#21): sent, or escaped by render.
    A test that provokes [MAX_TEXT] on purpose clears caplog after checking it."""
    from fakes import FakeBot

    FakeBot.instances.clear()
    yield
    denied = [d for bot in FakeBot.instances for d in bot.denied]
    assert not denied, f"bot tried to change messages it did not send: {denied}"
    lost = [t for bot in FakeBot.instances for t in bot.plain_with_tags]
    lost += [r.getMessage() for r in caplog.records if "[MAX_TEXT]" in r.getMessage()]
    twice = [r.getMessage() for r in caplog.records if "answered twice" in r.getMessage()]
    assert not twice, f"a handler answered its press twice - the second pop-up is never shown: {twice}"
    assert not lost, f"HTML sent as plain text (tags would show as is; build it as Markup): {lost}"
