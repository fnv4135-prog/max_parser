# database_read.py
"""
Запросы к базе бота, которые нужны и боту, и скриптам. Скрипты не
импортируют database.py: при импорте он создаёт базу и запускает миграции
(`db = Database()`), а скрипт проверки должен только читать. Здесь - только
функции над готовым соединением: ни соединений, ни миграций, ни записи.
Это часть слоя базы, как database.py: SQL вне этих двух файлов нет
(tests/test_database_layer.py).
"""
from utils.filter_settings import EXCLUDE, MARKER, MODE_OFF, FilterSettings


def read_ai_settings(conn, folder_ids=None) -> dict:
    """{папка: FilterSettings} включённых городов из открытой базы бота (conn -
    соединение sqlite3). Один читатель для бота (database.Database.ai_settings)
    и для скриптов (scripts/ai_filter_check.py)."""
    where, params = "s.mode <> ?", [MODE_OFF]
    if folder_ids is not None:
        folder_ids = [int(f) for f in folder_ids]
        if not folder_ids:
            return {}
        where += f" AND s.folder_id IN ({','.join('?' * len(folder_ids))})"
        params += folder_ids
    cities = conn.execute(
        "SELECT s.folder_id, s.mode, s.city, r.name, s.region_id, "
        "s.version || '.' || COALESCE(r.version, 0) "
        "FROM folder_ai_settings s LEFT JOIN ai_regions r ON r.id = s.region_id WHERE " + where, params).fetchall()
    regions = sorted({c[4] for c in cities if c[4] is not None})
    words = conn.execute(
        f"SELECT region_id, kind, word FROM ai_region_words WHERE region_id IN ({','.join('?' * len(regions))}) "
        "ORDER BY word", regions).fetchall() if regions else []
    return {folder_id: FilterSettings(
                folder_id=folder_id, mode=mode, city=city or "", region=region or "",
                markers=tuple(w for r, k, w in words if r == region_id and k == MARKER),
                excludes=tuple(w for r, k, w in words if r == region_id and k == EXCLUDE),
                version=version)
            for folder_id, mode, city, region, region_id, version in cities}
