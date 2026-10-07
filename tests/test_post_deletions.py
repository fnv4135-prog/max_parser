"""Every post deletion leaves a trace (#52).

On 30.09 eleven approved Kazan posts vanished and only two could be
explained. Now SQLite itself records every deletion from posts (a trigger
writes post_deletions), our code adds the reason in the same transaction, and
a deletion without a reason (a path the code does not mark) is reported by the
hourly cleanup. scripts/where_is_post.py answers "where is post N" in one call.
"""
import logging
import sqlite3
import sys
import types
from datetime import datetime

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import db  # noqa: E402

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent / "scripts"))
import where_is_post  # noqa: E402


def _sql(query, args=()):
    conn = sqlite3.connect(db.db_path)
    rows = conn.execute(query, args).fetchall()
    conn.commit()
    conn.close()
    return rows


def _post(key, folder_id=1, posted=False, days_old=0, source="vk"):
    db.add_post(post_id=key, source=source, title="t", text=f"Новость {key}", url="u",
                author="a", folder_id=folder_id)
    pid = db.get_post_by_source_id(key)["id"]
    _sql("UPDATE posts SET is_posted = ?, parsed_at = datetime('now', ?) WHERE id = ?",
         (int(posted), f"-{days_old} days", pid))
    return pid


def _journal(pid):
    return _sql("SELECT reason, folder_id, source_key, was_posted FROM post_deletions WHERE post_id = ?",
                (pid,))


# --- every known path leaves its reason ------------------------------------------

@pytest.mark.parametrize("reason", ["replace", "slot_deleted"])
def test_delete_post_records_its_reason_and_logs_it(caplog, reason):
    pid = _post("vk_-1_1")
    with caplog.at_level(logging.INFO):
        db.delete_post(pid, reason=reason)
    assert _journal(pid) == [(reason, 1, "vk_-1_1", 0)]
    assert f"[POST_DELETE] reason={reason} folder=1 count=1 posts={pid}" in caplog.text


def test_delete_post_needs_a_reason():
    pid = _post("vk_-1_2")
    with pytest.raises(TypeError):
        db.delete_post(pid)
    assert db.get_post_by_id(pid) is not None


def test_deleting_a_missing_post_leaves_no_trace(caplog):
    with caplog.at_level(logging.INFO):
        db.delete_post(999999, reason="replace")
    assert _journal(999999) == [] and "[POST_DELETE]" not in caplog.text


def test_folder_deletion_records_every_post(caplog):
    _sql("INSERT INTO folders (id, name) VALUES (2, 'Казань')")
    a, b = _post("vk_-2_1", folder_id=2), _post("vk_-2_2", folder_id=2)
    keep = _post("vk_-1_3", folder_id=1)
    with caplog.at_level(logging.INFO):
        db.delete_folder(2)
    assert [r[0] for r in _journal(a) + _journal(b)] == ["folder_deleted"] * 2
    assert _journal(keep) == [] and db.get_post_by_id(keep) is not None
    assert f"reason=folder_deleted folder=2 count=2 posts={min(a, b)},{max(a, b)}" in caplog.text


def test_cleanup_records_each_rule(caplog):
    old_posted = _post("vk_-1_4", posted=True, days_old=4)
    old_unposted = _post("vk_-1_5", days_old=8)
    fresh = _post("vk_-1_6")
    with caplog.at_level(logging.INFO):
        result = db.cleanup_old_posts(days=3)
    assert result["posts"] == 2
    assert _journal(old_posted)[0][0] == "cleanup:posted_3d" and _journal(old_posted)[0][3] == 1
    assert _journal(old_unposted)[0][0] == "cleanup:unposted_7d"
    assert _journal(fresh) == []
    assert f"reason=cleanup:unposted_7d folder=1 count=1 posts={old_unposted}" in caplog.text


def test_cleanup_over_the_limit_records_the_oldest(caplog):
    conn = sqlite3.connect(db.db_path)
    conn.executemany(
        "INSERT INTO posts (post_id, source, title, text, folder_id, is_posted, parsed_at) "
        "VALUES (?, 'vk', 't', ?, 1, 0, datetime('now', ?))",
        [(f"vk_-9_{i}", f"Текст {i}", f"-{i} minutes") for i in range(152)])
    conn.commit()
    conn.close()
    oldest = [r[0] for r in _sql("SELECT id FROM posts ORDER BY parsed_at ASC LIMIT 2")]
    db.cleanup_old_posts(days=3)
    assert [_journal(p)[0][0] for p in oldest] == ["cleanup:over_limit_vk"] * 2
    assert _sql("SELECT COUNT(*) FROM posts")[0][0] == 150


# --- a deletion the code does not mark ---------------------------------------------

def test_raw_delete_is_caught_without_a_reason_and_reported_once():
    pid = _post("vk_-1_7")
    _sql("DELETE FROM posts WHERE id = ?", (pid,))          # e.g. by hand in sqlite3
    assert _journal(pid)[0][0] is None
    first = db.take_unknown_deletions()
    assert [u["post_id"] for u in first] == [pid] and first[0]["source_key"] == "vk_-1_7"
    assert _journal(pid)[0][0] == "unknown"
    assert db.take_unknown_deletions() == []


def test_hourly_cleanup_warns_about_unknown_deletions(caplog):
    from scheduler import jobs
    pid = _post("vk_-1_8")
    _sql("DELETE FROM posts WHERE id = ?", (pid,))
    with caplog.at_level(logging.WARNING):
        jobs.cleanup_old_posts()
    assert f"[POST_DELETE] UNKNOWN path: count=1 posts={pid}" in caplog.text


def test_known_deletions_raise_no_warning(caplog):
    db.delete_post(_post("vk_-1_9"), reason="replace")
    from scheduler import jobs
    with caplog.at_level(logging.WARNING):
        jobs.cleanup_old_posts()
    assert "UNKNOWN" not in caplog.text


def test_journal_keeps_a_month():
    """The journal is also the post memory (#88): 30 days, not 14."""
    for key in ("vk_-1_10", "vk_-1_11", "vk_-1_12"):
        db.delete_post(_post(key), reason="replace")
    _sql("UPDATE post_deletions SET deleted_at = datetime('now', '-31 days') WHERE source_key = 'vk_-1_10'")
    _sql("UPDATE post_deletions SET deleted_at = datetime('now', '-29 days') WHERE source_key = 'vk_-1_11'")
    db.cleanup_old_posts(days=3)
    assert [r[0] for r in _sql("SELECT source_key FROM post_deletions ORDER BY source_key")] == ["vk_-1_11", "vk_-1_12"]


# --- scripts/where_is_post.py ---------------------------------------------------------

def _where(key):
    return where_is_post.describe(key, where_is_post.find_post(db.db_path, key))


def test_where_is_a_post_in_the_pool_and_in_the_plan():
    pid = _post("vk_-1_12")
    assert "ИИ ещё не проверял" in _where(str(pid))
    _sql("UPDATE posts SET ai_model = 'm' WHERE id = ?", (pid,))
    assert "одобрен ИИ, в пуле замен" in _where("vk_-1_12")
    db.add_scheduled_post(post_id=pid, channel_ids=["-501"], scheduled_at=datetime(2026, 10, 5, 9),
                          text="t", folder_id=1)
    assert "в плане на 2026-10-05 09:00:00" in _where(str(pid))


def test_where_is_a_deleted_post():
    pid = _post("vk_-1_13")
    db.delete_post(pid, reason="replace")
    line = _where(str(pid))
    assert "удалён" in line and "причина: replace" in line and "НЕИЗВЕСТНЫЙ" not in line


def test_where_shows_an_unknown_path():
    pid = _post("vk_-1_14")
    _sql("DELETE FROM posts WHERE id = ?", (pid,))
    assert "НЕИЗВЕСТНЫЙ ПУТЬ" in _where(str(pid))


def test_where_is_a_post_that_never_was():
    assert "нет ни в базе, ни в журнале" in _where("123456789")


def test_lookup_does_not_write_to_the_base():
    pid = _post("vk_-1_15")
    _sql("DELETE FROM posts WHERE id = ?", (pid,))
    _where(str(pid))
    assert _journal(pid)[0][0] is None            # still unmarked: the script only reads


def test_startup_dedup_records_the_removed_copy(caplog):
    """The startup merge of duplicates (_migrate_posts_fingerprint) deletes posts
    too. The unique index normally makes duplicates impossible, so it is dropped
    here to recreate the state the merge was written for."""
    _sql("DROP INDEX idx_posts_folder_fingerprint_unique")
    conn = sqlite3.connect(db.db_path)
    conn.executemany(
        "INSERT INTO posts (post_id, source, title, text, folder_id, is_posted, fingerprint) "
        "VALUES (?, 'vk', 't', 'Один и тот же текст', 1, 0, 'fp1')",
        [("vk_-7_1",), ("vk_-7_2",)])
    conn.commit()
    ids = [r[0] for r in conn.execute("SELECT id FROM posts ORDER BY id")]
    with caplog.at_level(logging.INFO):
        db._migrate_posts_fingerprint(conn.cursor())
        conn.commit()
    conn.close()
    removed = [i for i in ids if db.get_post_by_id(i) is None]
    assert len(removed) == 1 and _journal(removed[0])[0][0] == "dedup"
    assert f"[POST_DELETE] reason=dedup folder=1 count=1 posts={removed[0]}" in caplog.text
