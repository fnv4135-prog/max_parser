"""Настройки ИИ-фильтра для тестов (#26): те, что делает перенос из кода в
базу (database._migrate_ai_settings), на отдельной временной базе со всеми
городами 1-40. Тесты фильтра проверяют ровно то, что бот получит после
выкатки, а не копию констант."""
import functools
import sqlite3
import tempfile
from pathlib import Path


AI_TABLES = ("ai_regions", "ai_region_words", "folder_ai_settings")


@functools.lru_cache(maxsize=None)
def seed_db() -> str:
    """Путь к временной базе, на которой прошёл перенос."""
    from database import Database
    path = Path(tempfile.mkdtemp(prefix="ai_seed_")) / "news.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE folders (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany("INSERT INTO folders (id, name) VALUES (?, ?)", [(i, f"Город {i}") for i in range(1, 41)])
    conn.commit()
    conn.close()
    Database(str(path))
    return str(path)


@functools.lru_cache(maxsize=None)
def seed_settings() -> dict:
    """{папка: FilterSettings} всех включённых городов после переноса."""
    from database import Database
    seeded = Database(seed_db())
    return {f: seeded.ai_settings(f) for f in sorted(seeded.ai_filtered_folders())}


def copy_seed_into(conn) -> None:
    """Настройки после переноса - в базу теста (как у бота на сервере после
    выкатки: города 1-33 с фильтром)."""
    src = sqlite3.connect(seed_db())
    try:
        for table in AI_TABLES:
            rows = src.execute(f"SELECT * FROM {table}").fetchall()
            if rows:
                conn.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)
    finally:
        src.close()


def settings(folder_id: int):
    return seed_settings()[folder_id]
