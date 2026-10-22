"""Где пост: в базе или удалён - когда и почему (#52).

    cd /root/bots/max_parser && venv/bin/python scripts/where_is_post.py 1817858
    cd /root/bots/max_parser && venv/bin/python scripts/where_is_post.py vk_-1_2

Номер поста (из логов: [POST_DELETE], [AI-фильтр], [REVIEW_TIMING]) или его
ключ из источника. Можно несколько через пробел.

Исключение из правила "весь SQL в database.py", сознательное: импорт
database.py создаёт Database() и запускает миграции на базе, а этот скрипт
гоняют на живой базе работающего бота и он должен только читать. Поэтому
соединение здесь своё, только на чтение (mode=ro), а таблицы - те же, что
описаны в database.py (posts, scheduled_posts, post_deletions).
"""
import pathlib
import sqlite3
import sys

DB_PATH = pathlib.Path(__file__).resolve().parent.parent / "data" / "news.db"


def find_post(db_path, key: str) -> dict | None:
    """{"where": "posts", ...}, {"where": "deleted", ...} или None - поста нет
    нигде (не было, или удалён раньше, чем журнал хранит удаления)."""
    by_id = key.isdigit()
    value = int(key) if by_id else key
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        # ai_reject_reason в живой базе есть, но код её не создаёт (#19)
        has_reject = any(c[1] == "ai_reject_reason" for c in conn.execute("PRAGMA table_info(posts)"))
        reject = "p.ai_reject_reason" if has_reject else "NULL"
        row = conn.execute(f"""
            SELECT p.id, p.post_id AS source_key, p.folder_id, p.source, p.parsed_at,
                   p.is_posted, p.ai_model, {reject} AS ai_reject_reason,
                   (SELECT MIN(s.scheduled_at) FROM scheduled_posts s
                     WHERE s.post_id = p.id AND s.status IN ('pending', 'sending')) AS slot
            FROM posts p WHERE {'p.id' if by_id else 'p.post_id'} = ?""", (value,)).fetchone()
        if row:
            return {"where": "posts", **dict(row)}
        row = conn.execute(f"""
            SELECT post_id AS id, source_key, folder_id, source, was_posted, reason, deleted_at
            FROM post_deletions WHERE {'post_id' if by_id else 'source_key'} = ?
            ORDER BY id DESC LIMIT 1""", (value,)).fetchone()
        return {"where": "deleted", **dict(row)} if row else None
    finally:
        conn.close()


def describe(key: str, found: dict | None) -> str:
    if found is None:
        return f"{key}: нет ни в базе, ни в журнале удалений (не было или удалён давно)"
    head = f"#{found['id']} {found['source_key']} folder={found['folder_id']} {found['source']}"
    if found["where"] == "posts":
        if found["is_posted"]:
            state = "опубликован"
        elif found["slot"]:
            state = f"в плане на {found['slot']}"
        elif found["ai_reject_reason"]:
            state = f"отклонён ИИ: {found['ai_reject_reason']}"
        elif found["ai_model"]:
            state = "одобрен ИИ, в пуле замен"
        else:
            state = "в базе, ИИ ещё не проверял"
        return f"{head}: {state}, получен {found['parsed_at']}"
    reason = found["reason"] or "не поставлена"
    unknown = " - НЕИЗВЕСТНЫЙ ПУТЬ: код бота его не отмечает" if found["reason"] in (None, "unknown") else ""
    posted = ", был опубликован" if found["was_posted"] else ""
    return f"{head}: удалён {found['deleted_at']} UTC, причина: {reason}{posted}{unknown}"


def main(argv: list) -> int:
    if not argv:
        print(__doc__)
        return 2
    for key in argv:
        print(describe(key, find_post(DB_PATH, key)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
