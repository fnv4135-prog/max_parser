"""Database layer: connections always closed (#44), one instance, no SQL outside (#19)."""
import ast
import gc
import sqlite3
import sys
import types
from datetime import datetime
from pathlib import Path

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import database  # noqa: E402
from database import db  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def other_writer_can_write():
    conn = sqlite3.connect(db.db_path, timeout=0.1)
    try:
        conn.execute("DELETE FROM sources WHERE value = 'probe'")
        conn.commit()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def test_failed_write_does_not_leave_the_database_locked():
    """The CI failure of PR #41: a failed INSERT kept the write lock until the
    garbage collector found the connection. The collector is switched off here,
    so only the layer itself can release the lock."""
    gc.disable()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            db.add_source(None, "vk", "club1")      # folder_id NOT NULL
        assert other_writer_can_write()
    finally:
        gc.enable()


class TrackedConnection(sqlite3.Connection):
    opened: list = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        TrackedConnection.opened.append(self)


def is_closed(conn):
    try:
        conn.execute("SELECT 1")
        return False
    except sqlite3.ProgrammingError:
        return True


def test_every_connection_is_closed_on_success_and_on_error(monkeypatch):
    TrackedConnection.opened.clear()
    real_connect = sqlite3.connect
    monkeypatch.setattr(database.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=TrackedConnection, **kwargs))
    db.get_folders()
    db.add_stop_word("проверка")
    with pytest.raises(sqlite3.IntegrityError):
        db.add_source(None, "vk", "club1")
    assert len(TrackedConnection.opened) == 3
    assert all(is_closed(c) for c in TrackedConnection.opened)


def test_connect_rolls_back_an_unfinished_write():
    with pytest.raises(RuntimeError):
        with db.connect() as conn:
            conn.execute("INSERT INTO folders (id, name) VALUES (99, 'Недописанный')")
            raise RuntimeError("something failed before commit")
    assert db.get_folder_by_id(99) is None
    assert other_writer_can_write()


def test_only_connect_opens_connections():
    """New methods must use `with self.connect()`, not a bare get_conn()."""
    tree = ast.parse((ROOT / "database.py").read_text(encoding="utf-8"))
    callers = {
        func.name
        for func in ast.walk(tree) if isinstance(func, ast.FunctionDef)
        for node in ast.walk(func)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get_conn"
    }
    assert callers == {"connect"}


@pytest.mark.parametrize("folder", ["handlers", "scheduler", "utils", "parsers"])
def test_no_sql_outside_the_database_layer(folder):
    for path in (ROOT / folder).rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "sqlite3" not in text, f"{path.relative_to(ROOT)} talks to SQLite directly"
        assert "get_conn(" not in text, f"{path.relative_to(ROOT)} opens its own connection"


@pytest.mark.parametrize("folder", ["handlers", "scheduler", "utils", "parsers"])
def test_one_instance_for_the_whole_bot(folder):
    """Modules use `from database import db`; a second Database() would bring
    back separate instances (there were 22)."""
    for path in (ROOT / folder).rglob("*.py"):
        assert "Database(" not in path.read_text(encoding="utf-8"), f"{path.relative_to(ROOT)} creates its own Database"


def test_modules_share_the_instance():
    import handlers.ad
    import handlers.folders
    import scheduler.jobs
    assert handlers.ad.db is handlers.folders.db is scheduler.jobs.db is database.db


def test_queries_moved_from_handlers():
    db.add_post(post_id="tg_1", source="telegram", title="t", text="старый", url="u", author="a", folder_id=1)
    post = db.get_post_by_source_id("tg_1")
    db.update_post_text(post["id"], "новый")
    assert db.get_post_by_id(post["id"])["text"] == "новый"
    assert db.get_last_parsed_at("telegram") is not None
    assert db.get_last_parsed_at("vk") is None

    db.add_scheduled_post(post_id=post["id"], channel_ids=["-501"], scheduled_at=datetime(2026, 10, 5, 9, 0),
                          text="слот", folder_id=1)
    [slot] = db.get_scheduled_by_folder(1)
    db.update_scheduled_text(slot["id"], "слот исправлен")
    assert db.get_scheduled_by_folder(1)[0]["text"] == "слот исправлен"
    db.delete_pending_scheduled(1)
    assert db.get_scheduled_by_folder(1) == []

    channel = db.get_publish_channel_by_channel_id("-501")
    assert db.get_publish_channel(channel["id"])["channel_name"] == "Канал А"
    assert db.get_publish_channel(10**6) is None
