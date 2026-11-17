"""The schema the code builds is the production schema (#19).

On 03.10 the production database had posts.ai_reject_reason, but no code
created it: a fresh install would start and then fail on every replacement
pool query. tests/data/schema.txt is a snapshot of the production schema
(scripts/schema_snapshot.py on the server); a database built from scratch by
the bot's code must match it exactly. A deliberate schema change updates the
snapshot in the same PR.
"""
import sqlite3
import sys
from pathlib import Path

import pytest


from database import Database  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import schema_snapshot  # noqa: E402

SNAPSHOT = ROOT / "tests" / "data" / "schema.txt"


def _fresh(path: Path) -> Database:
    Database._migrated_paths.discard(str(path.resolve()))
    return Database(str(path))


def test_code_builds_the_production_schema(tmp_path):
    db_file = tmp_path / "fresh.db"
    _fresh(db_file)
    assert schema_snapshot.snapshot(db_file) == SNAPSHOT.read_text(encoding="utf-8")


def test_old_database_gets_the_missing_columns_and_keeps_its_posts(tmp_path):
    db_file = tmp_path / "old.db"
    _fresh(db_file)
    conn = sqlite3.connect(db_file)
    conn.execute("ALTER TABLE posts DROP COLUMN ai_reject_reason")        # as a base from before the column
    conn.execute("ALTER TABLE posts DROP COLUMN text_raw")                # the production base before #53
    conn.execute("ALTER TABLE posts DROP COLUMN text_markup")             # the production base before #92
    conn.execute("ALTER TABLE scheduled_posts DROP COLUMN text_markup")
    conn.execute("DROP TABLE rejected_posts")                             # the production base before #88
    for column in ("origin", "attempts", "next_try_at", "sending_at", "sent_channels", "unknown_channels", "finished_at",
                   "outcome"):                                            # the production base before #81
        conn.execute(f"ALTER TABLE scheduled_posts DROP COLUMN {column}")
    conn.execute("DROP TABLE plan_state")
    for column in ("last_read_at", "last_error_on", "disabled_at", "disabled_reason"):
        conn.execute(f"ALTER TABLE sources DROP COLUMN {column}")         # the production base before 17.11
    conn.execute("INSERT INTO sources (folder_id, type, value, name, is_active) VALUES (1, 'vk', 'club1', 'club1', 0)")
    conn.execute("INSERT INTO posts (post_id, source, title, text) VALUES ('vk_-1_1', 'vk', 't', 'Новость')")
    conn.execute("INSERT INTO scheduled_posts (post_id, channel_ids, scheduled_at, status) "
                 "VALUES (1, '[\"-501\"]', '2026-10-21 09:00:00', 'done')")      # sent under the old model
    conn.execute("INSERT INTO scheduled_posts (post_id, channel_ids, scheduled_at, status) "
                 "VALUES (1, '[\"-501\"]', '2026-10-23 09:00:00', 'pending')")
    conn.execute("INSERT INTO scheduled_posts (post_id, channel_ids, scheduled_at, status, is_ad) "
                 "VALUES (-1, '[\"-501\"]', '2026-10-23 12:00:00', 'pending', 1)")         # an ad: the admin's
    conn.commit()
    conn.close()

    _fresh(db_file)                                                       # the bot starts on it

    assert schema_snapshot.snapshot(db_file) == SNAPSHOT.read_text(encoding="utf-8")
    conn = sqlite3.connect(db_file)
    assert conn.execute("SELECT post_id, ai_reject_reason, text_raw, text_markup FROM posts").fetchall() == [
        ("vk_-1_1", None, None, None)]
    assert conn.execute("SELECT value, is_active, last_read_at, disabled_at, disabled_reason FROM sources").fetchall() == [
        ("club1", 0, None, None, None)]                                   # switched off before 17.11: no reason
    assert conn.execute("SELECT status, origin, attempts, sent_channels FROM scheduled_posts ORDER BY id").fetchall() == [
        ("sent", "plan", 0, "[]"), ("pending", "plan", 0, "[]"), ("pending", "admin", 0, "[]")]
    conn.close()


def test_a_second_start_changes_nothing(tmp_path):
    db_file = tmp_path / "fresh.db"
    _fresh(db_file)
    before = schema_snapshot.snapshot(db_file)
    _fresh(db_file)
    assert schema_snapshot.snapshot(db_file) == before


def test_snapshot_never_creates_a_database(tmp_path):
    """Run in the wrong folder, the script must fail, not create an empty
    data/news.db next to it (it opens the base read-only)."""
    missing = tmp_path / "data" / "news.db"
    missing.parent.mkdir()
    with pytest.raises(sqlite3.OperationalError):
        schema_snapshot.snapshot(missing)
    assert not missing.exists()
