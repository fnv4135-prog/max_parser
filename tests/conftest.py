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
for _switch in ("VK_VIDEO_FOLDERS", "PHOTO_PRELOAD_FOLDERS"):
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
    from utils import media_preload, post_sender, vk_video
    vk_video._failed_at.clear()
    media_preload._failed_at.clear()
    post_sender._video_token_cache.clear()
    conn = sqlite3.connect(Database().db_path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(posts)")}
    if "ai_reject_reason" not in columns:
        # No code in the repository creates this column (#19); the real
        # database has it. Without it the preload queries fail.
        conn.execute("ALTER TABLE posts ADD COLUMN ai_reject_reason TEXT")
    for table in ("scheduled_posts", "posts", "publish_channels", "sources", "autopilot_settings",
                  "circuit_breaker_state", "folders", "stop_words", "post_deletions"):
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT INTO folders (id, name) VALUES (1, 'Город')")
    conn.executemany(
        "INSERT INTO publish_channels (folder_id, channel_id, channel_name, signature) VALUES (1, ?, ?, ?)",
        [("-501", "Канал А", "Подпись А"), ("-502", "Канал Б", None)],
    )
    conn.commit()
    conn.close()
    yield


@pytest.fixture(autouse=True)
def bot_touches_only_its_own_messages():
    """MAX refuses to edit or delete a user's message in a dialog. Handlers
    catch that error, so it would pass unnoticed; this makes it a failure (#36)."""
    from fakes import FakeBot

    FakeBot.instances.clear()
    yield
    denied = [d for bot in FakeBot.instances for d in bot.denied]
    assert not denied, f"bot tried to change messages it did not send: {denied}"
