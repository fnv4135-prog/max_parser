"""Схема базы одним текстом: таблицы с колонками, индексы, триггеры (#19).

    cd /root/bots/max_parser && venv/bin/python scripts/schema_snapshot.py

Снимок боевой схемы лежит в tests/data/schema.txt; tests/test_schema.py строит
базу с нуля кодом бота и сверяет её со снимком. Так видно, если схема в коде и
в боевой базе разошлась (03.10: колонку posts.ai_reject_reason код не создавал).

Схему меняют намеренно (новая таблица, колонка, индекс): в том же PR обновить
снимок - вывод этого скрипта на базе, построенной новым кодом. После выкатки
сверить с боевой базой: вывод на сервере должен совпасть со снимком.

Только читает (mode=ro) и не импортирует database.py: импорт запускает миграции.
Колонки отсортированы по имени: порядок зависит от истории миграций и на работу
бота не влияет.
"""
import pathlib
import sqlite3
import sys

DB_PATH = pathlib.Path(__file__).resolve().parent.parent / "data" / "news.db"


def snapshot(db_path) -> str:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        lines = []
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name <> 'sqlite_sequence' ORDER BY name")]
        for table in tables:
            columns = sorted(f"{c[1]}:{c[2]}" for c in conn.execute(f'PRAGMA table_info("{table}")'))
            lines.append(f"table {table} {','.join(columns)}")
        for kind, name, table in conn.execute(
                "SELECT type, name, tbl_name FROM sqlite_master WHERE type IN ('index', 'trigger') "
                "ORDER BY type, name"):
            lines.append(f"{kind} {name} {table}")
        return "\n".join(lines) + "\n"
    finally:
        conn.close()


if __name__ == "__main__":
    sys.stdout.write(snapshot(sys.argv[1] if len(sys.argv) > 1 else DB_PATH))
