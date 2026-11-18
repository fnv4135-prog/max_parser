import sqlite3
import json
import os
import logging
import threading
import time
from contextlib import contextmanager

log = logging.getLogger(__name__)
from datetime import date, datetime, timedelta
from typing import List, NamedTuple, Optional, Dict
from pathlib import Path

from bots_core import prints
from utils import clock
from database_read import read_ai_settings
from utils.filter_settings import EXCLUDE, MARKER, MODEL_AD, MODEL_FOREIGN

# Время в базе - UTC строкой 'YYYY-MM-DD HH:MM:SS' (docs/time.md, #18). Явные
# адаптеры вместо стандартных, устаревших в Python 3.12: datetime с поясом
# (Telegram, RSS) переводится в UTC, а не пишется со смещением.
sqlite3.register_adapter(datetime, clock.to_db)
sqlite3.register_adapter(date, date.isoformat)

# Удаления постов (#52). Пост мог исчезнуть из posts без следа: из 11 пропаж в
# Казани 30.09 объяснить удалось две. Теперь каждое удаление пишет SQLite сам,
# триггером, в post_deletions; наш код в той же операции ставит причину.
# Строка без причины - удаление путём, о котором код не знает: часовая очистка
# сообщает о ней в лог (take_unknown_deletions). Хранится POST_DELETIONS_DAYS.
#
# Память о постах (#88): удалённый пост (журнал удалений) и отвергнутый на входе
# (rejected_posts) из источника обратно не берутся, отпечатки постов
# (post_prints) помнятся столько же. 14 дней -> 30 по решению владельца 07.10.
POST_MEMORY_DAYS = 30
# Частоты слов для похожести постов (bots_core.prints.Weights) - по отпечаткам
# всех городов; пересчёт задачей print_weights раз в сутки и при запуске.
PRINT_WEIGHTS_HOURS = 24
# Пока отпечатков по словам меньше (новая установка), частоты ещё ничего не
# говорят о редкости слова: при одном прошлом посте все слова весят одинаково,
# и два разных поста с общей фразой выглядят пересказом. Тогда ловится только
# точная копия, как до 18.11.2026, а частоты пересчитываются при каждой
# проверке (это сотни строк, не десятки тысяч). На сервере при переносе
# 18.11.2026 - около 10 тысяч отпечатков.
PRINT_WEIGHTS_STABLE_DOCS = 1000
POST_DELETIONS_DAYS = POST_MEMORY_DAYS
# Пул проверенных постов для "Заменить" (13.10). В пул идут только новости,
# опубликованные за последние POOL_FRESH_HOURS часов: за сутки пул полностью
# обновляется. Раньше пул считал любой одобренный пост (непубликованный живёт
# до 7 дней): в тихих городах пул был "полон" вчерашними и позавчерашними
# постами (Рязань 13.10: 23 из 31 старше суток), доливка стояла, а "Заменить"
# выдавал случайный из них - например, ДТП двухдневной давности.
POOL_FRESH_HOURS = 24
_FRESH = "COALESCE(published_at, parsed_at) >= ?"


def _fresh_since() -> datetime:
    """Граница окна пула для _FRESH. Время - из utils/clock (docs/time.md), а
    не datetime('now') в SQL: тест с подменёнными часами видит то же окно, что
    и код (04.11: тесты доставки с часами на 22.10 падали, когда окно в SQL
    ушло вперёд по настоящим часам)."""
    return clock.utc_now() - timedelta(hours=POOL_FRESH_HOURS)


# Короче этого пост в план и в "Заменить" не идёт и пулом не проверяется
# (15.10, решение владельца): в плане были тексты по 12-20 символов. Сам пост
# остаётся в базе - админ видит его в /posts.
MIN_POST_CHARS = 50
_LONG_ENOUGH = f"LENGTH(TRIM(text, ' ' || char(9) || char(10) || char(13))) >= {MIN_POST_CHARS}"
# Посты, которые убрал админ ("Заменить", "Удалить слот"), - с текстом и
# вердиктом ИИ, чтобы разбирать, что фильтр пропустил (15.10). Сам пост
# удаляется, как раньше; копия хранится REMOVED_BY_ADMIN_DAYS.
REMOVED_BY_ADMIN_DAYS = 14
ADMIN_REMOVAL_REASONS = ("replace", "slot_deleted")
VIDEO_RETRY_HOURS = 24      # видео не скачалось: ещё одна попытка через сутки, потом всё (#88)
_CHUNK = 500    # номеров в одном IN (...) - с большим запасом до лимита SQLite

# Слот - публикация с жизненным циклом (#81, 22.10; принцип 8 ядра, bots-core
# docs/architecture.md). Раньше было два состояния, и "отправлен" ставилось до
# отправки: сбой MAX или перезапуск посреди отправки терял слот без следа.
#   pending   - ждёт своего времени или повтора (next_try_at)
#   sending   - отправляется сейчас (sending_at); найденный после перезапуска -
#               сверяется с каналом (scheduler/delivery.py)
#   sent      - дошёл (outcome: 'partial ...', если не во все каналы; 'replaced' -
#               ушёл другой пост города, #112; 'found in channel' - найден сверкой)
#   failed    - не дошёл: ошибка, которую повтор не исправит, или кончились попытки
#   missed    - не отправлялся: опоздал дольше delivery.LATE_MINUTES (простой бота)
#   cancelled - убран админом или освобождён (пост вышел в другом месте, замены
#               нет); строка остаётся, чтобы план не занял это время снова
SLOT_PENDING, SLOT_SENDING, SLOT_SENT = 'pending', 'sending', 'sent'
SLOT_FAILED, SLOT_MISSED, SLOT_CANCELLED = 'failed', 'missed', 'cancelled'
# Слот держит свой пост: пост не предлагается в "Заменить" и план, не чистится
_HELD = "status IN ('pending', 'sending')"
# origin - кто поставил слот:
#   'plan'  - автопилот: план его пересобирает, битое фото меняет на другой
#             пост города (#112);
#   'admin' - админ на время: отложенный пост, реклама. План не трогает, но
#             время занято. До #81 их не отличали, и "Пересобрать план"
#             удалял отложенную рекламу города (ревью 22.10);
#   'now'   - "Опубликовать" (срочные, /posts, реклама "сейчас"): уходит сразу,
#             в план не входит.
ORIGIN_PLAN, ORIGIN_ADMIN, ORIGIN_NOW = 'plan', 'admin', 'now'
# Слово региона ИИ-фильтра: слово своего региона или фраза-исключение (#26).
AI_MARKER, AI_EXCLUDE = MARKER, EXCLUDE

_TIMED = "origin IN ('plan', 'admin')"     # слот занимает время в плане города

# Срочные (#81). Режим города: выключены / публикует админ. Версия 2 добавит
# сюда автопубликацию - тот же отбор, решение без админа.
URGENT_OFF, URGENT_MANUAL = 'off', 'manual'
URGENT_MODES = (URGENT_OFF, URGENT_MANUAL)
# Срочная ждёт решения (модели, загрузки медиа, админа). Старше
# URGENT_MAX_AGE_HOURS новость уже не срочная: не проверяется и не видна.
URGENT_ACTIVE = ('check', 'media', 'ready')
URGENT_MAX_AGE_HOURS = 3
_URGENT_ACTIVE_SQL = "(" + ", ".join(f"'{s}'" for s in URGENT_ACTIVE) + ")"
_URGENT_OPEN_SQL = "(" + ", ".join(f"'{s}'" for s in URGENT_ACTIVE + ('publishing',)) + ")"


def urgent_fresh_since(now: Optional[datetime] = None) -> datetime:
    return (now or clock.utc_now()) - timedelta(hours=URGENT_MAX_AGE_HOURS)


def _as_dt(value) -> datetime:
    """Время из базы (строка 'YYYY-MM-DD HH:MM:SS' или datetime) -> datetime UTC."""
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value)[:19])


def _chunks(items: list):
    for i in range(0, len(items), _CHUNK):
        yield items[i:i + _CHUNK]


def _mark_deleted(cursor, rows: list, reason: str) -> List[str]:
    """Ставит причину строкам post_deletions, которые триггер только что
    записал для rows = [(id поста, folder_id), ...]. Вызывается в той же
    операции, что и DELETE: строка без причины после фиксации значит, что
    удалял не наш код. Возвращает строки для лога, по одной на город; писать
    их после commit, чтобы лог не сообщал об удалении, которое откатилось."""
    ids = [r[0] for r in rows]
    for part in _chunks(ids):
        cursor.execute(
            f"UPDATE post_deletions SET reason = ? WHERE reason IS NULL "
            f"AND post_id IN ({','.join('?' * len(part))})",
            (reason, *part),
        )
    by_folder: Dict = {}
    for post_id, folder_id in rows:
        by_folder.setdefault(folder_id, []).append(post_id)
    return [f"[POST_DELETE] reason={reason} folder={folder_id} count={len(posts)} "
            f"posts={','.join(map(str, sorted(posts)))}"
            for folder_id, posts in by_folder.items()]


class Original(NamedTuple):
    """Пост, повтором которого оказался новый: номер в posts (None у отпечатков,
    перенесённых из старой таблицы) и начало его текста - пост живёт в базе
    3-7 дней, отпечаток 30, а разбор пар (scripts/repeats_review.py) должен
    видеть оба текста."""
    post_id: Optional[int]
    excerpt: Optional[str]


class RepeatCheck(NamedTuple):
    match: Optional[prints.Match]     # ключ - Original
    checked_to: int                   # наибольший просмотренный номер отпечатка папки


EXCERPT_CHARS = 150    # начало текста в отпечатке: оригинал для разбора пар


def _excerpt(text: str) -> str:
    return " / ".join(part.strip() for part in text.splitlines() if part.strip())[:EXCERPT_CHARS]


# Пост не берётся в папке (#88): reject_post и повтор при записи (add_post).
_REJECT_SQL = ("INSERT INTO rejected_posts (source_key, folder_id, reason, final, attempts, rejected_at) "
               "VALUES (?, ?, ?, ?, 1, ?) "
               "ON CONFLICT (source_key, folder_id) DO UPDATE SET "
               "reason = excluded.reason, final = 1, attempts = attempts + 1, rejected_at = excluded.rejected_at")


def log_repeat(folder_id: int, source_key: str, repeat, text: str, where: str) -> None:
    """Строка лога об отсеянном повторе. Пересказ (похожесть меньше 1) - INFO:
    по этим строкам scripts/repeats_review.py показывает пары - начало текста
    повтора (в базу он не попадает) и оригинала (из его отпечатка). Точная
    копия - DEBUG, как с #14: копий много, итог цикла их считает. where - вход
    сбора или запись поста."""
    original = repeat.key
    log.log(logging.INFO if repeat.score < 1 else logging.DEBUG,
            f"[DEDUP] folder={folder_id} post={source_key} like={original.post_id} score={repeat.score:.2f} "
            f"at={where} text={(text or '')[:120]!r} was={original.excerpt!r}")


class Database:
    # Миграции реально нужно выполнить один раз за жизнь процесса, а не при
    # каждом создании Database() - 04.09: jobs.py, autopilot_jobs.py,
    # handlers/urgent.py и другие создают свой Database() на уровне модуля,
    # и при импорте всей цепочки на старте init_db() вызывался 13+ раз
    # подряд для одного и того же файла. Раньше незаметно (миграции -
    # мгновенная проверка "есть ли колонка"), но первая миграция с реальной
    # работой (склейка дублей по отпечатку, была до 18.11.2026) это вскрыла - лог показал
    # "досчитано 472 строк" тринадцать раз подряд. Ключ по абсолютному
    # пути - на случай, если что-то (тесты, скрипты) создаст Database()
    # с другим db_path в том же процессе.
    _migrated_paths: set = set()

    def __init__(self, db_path: str = "data/news.db"):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        abs_path = str(Path(db_path).resolve())
        if abs_path not in Database._migrated_paths:
            self.init_db()
            Database._migrated_paths.add(abs_path)

    def get_conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @contextmanager
    def connect(self):
        """Соединение, которое закрывается при любом исходе (#44).

        Раньше методы закрывали соединение последней строкой, и при ошибке оно
        оставалось открытым. Неудачная запись в SQLite держит замок на запись,
        пока соединение не закрыто, поэтому остальные писатели получали
        "database is locked", пока сборщик мусора его не подберёт. Здесь
        соединение закрывается всегда; закрытие само откатывает незавершённую
        запись и снимает замок. Фиксация (commit) по-прежнему явная, в методах.
        """
        conn = self.get_conn()
        try:
            yield conn
        finally:
            conn.close()

    def init_db(self):
        """Создаём таблицы и выполняем миграции"""
        with self.connect() as conn:
            cursor = conn.cursor()

            # Таблица папок (городов)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS folders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            # Таблица источников новостей (VK, Telegram, RSS)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    folder_id INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    value TEXT NOT NULL,
                    name TEXT,
                    is_active INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (folder_id) REFERENCES folders(id) ON DELETE CASCADE
                )
            ''')

            # Таблица каналов для публикации (привязана к папке)
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS publish_channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    folder_id INTEGER NOT NULL,
                    channel_id TEXT NOT NULL,
                    channel_name TEXT,
                    channel_username TEXT,
                    signature TEXT,
                    is_active INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (folder_id) REFERENCES folders(id) ON DELETE CASCADE
                )
            ''')

            # Таблица постов – folder_id добавим позже через миграцию
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    post_id TEXT UNIQUE,
                    source TEXT NOT NULL,
                    source_name TEXT,
                    title TEXT,
                    text TEXT,
                    url TEXT,
                    author TEXT,
                    image_url TEXT,
                    published_at TIMESTAMP,
                    parsed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    is_posted INTEGER DEFAULT 0
                )
            ''')

            # Таблица отложенных постов
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS scheduled_posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    post_id INTEGER,
                    channel_ids TEXT,
                    scheduled_at TIMESTAMP,
                    text TEXT,
                    image_url TEXT,
                    video_url TEXT,
                    signature TEXT,
                    is_ad INTEGER DEFAULT 0,
                    folder_id INTEGER,
                    status TEXT DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (post_id) REFERENCES posts(id),
                    FOREIGN KEY (folder_id) REFERENCES folders(id) ON DELETE SET NULL
                )
            ''')

            # История постинга
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS post_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    post_id INTEGER,
                    channel_id TEXT,
                    posted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    message_id INTEGER,
                    FOREIGN KEY (post_id) REFERENCES posts(id)
                )
            ''')

            # Индексы
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_posts_source ON posts(source)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_posts_posted ON posts(is_posted)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_scheduled_status ON scheduled_posts(status)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_sources_folder ON sources(folder_id)')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_publish_channels_folder ON publish_channels(folder_id)')

            conn.commit()

            # Миграции: добавляем недостающие колонки
            self._migrate_posts(cursor)
            self._migrate_scheduled_posts(cursor)
            self._migrate_sources(cursor)
            self._migrate_initial_data(cursor)
            self._migrate_stopwords(cursor)
            self._migrate_bot_messages(cursor)
            self._migrate_owner_alerts(cursor)
            self._migrate_urgent(cursor)
            self._migrate_autopilot(cursor)
            self._migrate_ai_model(cursor)
            self._migrate_ai_reject_reason(cursor)
            self._migrate_text_raw(cursor)
            self._migrate_text_markup(cursor)
            self._migrate_post_deletions(cursor)
            self._migrate_removed_by_admin(cursor)
            self._migrate_rejected_posts(cursor)
            self._migrate_prints(cursor)
            self._migrate_channel_cleanup(cursor)
            self._migrate_circuit_breaker(cursor)
            self._migrate_tg_invite_peers(cursor)
            self._migrate_urgent_posts(cursor)
            self._migrate_folder_position(cursor)
            self._migrate_ai_settings(cursor)
            # Срочные, которые публиковали в момент остановки бота (claim_urgent) -
            # после всех миграций: нужны колонки слотов (#81).
            self._resolve_urgent(cursor)

            # Индекс на posts.folder_id после миграции
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_posts_folder ON posts(folder_id)')

            conn.commit()

    def _migrate_posts(self, cursor):
        cursor.execute("PRAGMA table_info(posts)")
        columns = [col[1] for col in cursor.fetchall()]
        if 'folder_id' not in columns:
            cursor.execute("ALTER TABLE posts ADD COLUMN folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL")
        if 'media_urls' not in columns:
            cursor.execute("ALTER TABLE posts ADD COLUMN media_urls TEXT")
            # Мигрируем существующий image_url → media_urls = ["..."]
            cursor.execute("""
                UPDATE posts 
                SET media_urls = '["' || replace(image_url, '"', '\\"') || '"]'
                WHERE image_url IS NOT NULL AND image_url != '' AND media_urls IS NULL
            """)
        if 'telegraph_url' not in columns:
            cursor.execute("ALTER TABLE posts ADD COLUMN telegraph_url TEXT")

    def _migrate_sources(self, cursor):
        cursor.execute("PRAGMA table_info(sources)")
        columns = [col[1] for col in cursor.fetchall()]
        if 'error_count' not in columns:
            cursor.execute("ALTER TABLE sources ADD COLUMN error_count INTEGER DEFAULT 0")
        # 17.11 (#23, часть 2): очередь чтения и выключение с причиной
        #   last_read_at   - когда площадка последний раз ответила про источник;
        #                    сбор берёт в городе тех, кто ждёт дольше (NULL - первыми)
        #   last_error_on  - день (UTC) последнего отказа: error_count - дни с отказом
        #   disabled_at, disabled_reason - когда и почему бот выключил источник
        for column, kind in (("last_read_at", "TIMESTAMP"), ("last_error_on", "TEXT"),
                             ("disabled_at", "TIMESTAMP"), ("disabled_reason", "TEXT")):
            if column not in columns:
                cursor.execute(f"ALTER TABLE sources ADD COLUMN {column} {kind}")

    def _migrate_scheduled_posts(self, cursor):
        cursor.execute("PRAGMA table_info(scheduled_posts)")
        columns = [col[1] for col in cursor.fetchall()]
        if 'video_url' not in columns:
            cursor.execute("ALTER TABLE scheduled_posts ADD COLUMN video_url TEXT")
        if 'is_ad' not in columns:
            cursor.execute("ALTER TABLE scheduled_posts ADD COLUMN is_ad INTEGER DEFAULT 0")
        if 'folder_id' not in columns:
            cursor.execute(
                "ALTER TABLE scheduled_posts ADD COLUMN folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL")
        if 'media_list' not in columns:
            cursor.execute("ALTER TABLE scheduled_posts ADD COLUMN media_list TEXT")
        # Жизненный цикл слота (#81, 22.10)
        for column, ddl in (("origin", "TEXT DEFAULT 'plan'"), ("attempts", "INTEGER DEFAULT 0"),
                            ("next_try_at", "TIMESTAMP"), ("sending_at", "TIMESTAMP"),
                            ("sent_channels", "TEXT DEFAULT '[]'"), ("unknown_channels", "TEXT DEFAULT '[]'"),
                            ("finished_at", "TIMESTAMP"), ("outcome", "TEXT"),
                            # Выбор медиа админом (#81, 1.1): номера элементов медиа
                            # слота, JSON; NULL - все (utils/media_items.load_pick).
                            ("media_pick", "TEXT")):
            if column not in columns:
                cursor.execute(f"ALTER TABLE scheduled_posts ADD COLUMN {column} {ddl}")
        cursor.execute("UPDATE scheduled_posts SET status = 'sent' WHERE status = 'done'")
        # Реклама - всегда слот админа. Старые отложенные посты от слотов
        # автопилота не отличить: они остаются 'plan' (выкатка #81).
        cursor.execute("UPDATE scheduled_posts SET origin = 'admin' WHERE is_ad = 1 AND origin = 'plan'")
        # Состояние плана города - в базе, не в памяти процесса (#81, 22.10):
        # перезапуск днём не строит план заново и не повторяет сообщения.
        #   attempted_date - МСК-дата, за которую план уже пытались строить
        #   retry_at       - МСК-время "YYYY-MM-DD HH:MM:SS", раньше которого не
        #                    повторять недобранный план
        #   short          - последняя сборка не добрана: модели не ответили
        #   ai_down_told   - МСК-дата, когда админу сказали "ИИ-проверка недоступна"
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS plan_state (
                folder_id INTEGER PRIMARY KEY,
                attempted_date TEXT,
                retry_at TEXT,
                short INTEGER DEFAULT 0,
                ai_down_told TEXT
            )
        """)

    def _migrate_initial_data(self, cursor):
        """Перенос существующих источников и каналов из config.py (если есть)"""
        try:
            from config import VK_GROUPS, TG_CHANNELS, RSS_FEEDS
            # Создаём папку по умолчанию, если её нет
            cursor.execute("SELECT id FROM folders WHERE name = 'Великий Новгород'")
            row = cursor.fetchone()
            if not row:
                cursor.execute("INSERT INTO folders (name) VALUES ('Великий Новгород')")
                folder_id = cursor.lastrowid
            else:
                folder_id = row[0]

            # Переносим источники VK
            for group in VK_GROUPS:
                cursor.execute("SELECT id FROM sources WHERE type='vk' AND value=? AND folder_id=?", (group, folder_id))
                if not cursor.fetchone():
                    cursor.execute("INSERT INTO sources (folder_id, type, value, name) VALUES (?, 'vk', ?, ?)",
                                   (folder_id, group, group))

            # Переносим источники Telegram
            for ch in TG_CHANNELS:
                cursor.execute("SELECT id FROM sources WHERE type='telegram' AND value=? AND folder_id=?",
                               (ch, folder_id))
                if not cursor.fetchone():
                    cursor.execute("INSERT INTO sources (folder_id, type, value, name) VALUES (?, 'telegram', ?, ?)",
                                   (folder_id, ch, ch))

            # Переносим RSS-источники
            for feed in RSS_FEEDS:
                url = feed.get('url')
                name = feed.get('name', url)
                cursor.execute("SELECT id FROM sources WHERE type='rss' AND value=? AND folder_id=?", (url, folder_id))
                if not cursor.fetchone():
                    cursor.execute("INSERT INTO sources (folder_id, type, value, name) VALUES (?, 'rss', ?, ?)",
                                   (folder_id, url, name))

            # Переносим старые каналы публикации (таблица channels) в publish_channels
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='channels'")
            if cursor.fetchone():
                cursor.execute(
                    "SELECT channel_id, channel_name, channel_username, signature FROM channels WHERE is_active=1")
                old_channels = cursor.fetchall()
                for ch_id, ch_name, ch_username, signature in old_channels:
                    cursor.execute("SELECT id FROM publish_channels WHERE channel_id=? AND folder_id=?",
                                   (ch_id, folder_id))
                    if not cursor.fetchone():
                        cursor.execute('''
                            INSERT INTO publish_channels (folder_id, channel_id, channel_name, channel_username, signature)
                            VALUES (?, ?, ?, ?, ?)
                        ''', (folder_id, ch_id, ch_name, ch_username, signature))

            # Обновляем существующие посты: проставляем folder_id по источнику
            cursor.execute('''
                UPDATE posts SET folder_id = (
                    SELECT folder_id FROM sources WHERE sources.value = posts.source_name AND sources.type = posts.source
                    LIMIT 1
                )
                WHERE folder_id IS NULL
            ''')
        except ImportError:
            # Если config.py не содержит этих переменных, просто игнорируем
            pass

    # ==================== ПОСТЫ ====================
    def add_post(self, post_id: str, source: str, title: str, text: str,
                 url: str, author: str, image_url: str = None,
                 source_name: str = None, published_at: datetime = None,
                 folder_id: int = None, media_urls: List[str] = None,
                 text_raw: str = None, prints_checked_to: Optional[int] = None) -> bool:
        """Пост в пул. False - не записан: такой post_id уже есть, ошибка
        базы (в логе) или пост - повтор поста своей папки (отпечатки,
        18.11.2026): тогда он отвергнут в этой папке (rejected_posts,
        'duplicate', строка [DEDUP]). Вход сбора проверяет повтор раньше, до
        медиа (find_repeat), а здесь - окончательно: проверка и запись
        отпечатков - одна операция, и два пересказа из сборов Telegram и VK в
        одну минуту оба не пройдут. prints_checked_to - докуда проверил вход
        (RepeatCheck.checked_to): по словам сравнивается только с более
        поздними отпечатками, и замок базы держится миллисекунды; None -
        проверка целиком (запись не из сбора)."""
        try:
            exact = prints.exact(text) if folder_id is not None else None
            words = prints.words(text) if exact else None
            # Частоты слов - до открытия записи: если их надо пересчитать, это
            # чтение всей таблицы, а запись держит замок базы.
            weights = self.print_weights() if words else None
        except Exception as e:
            log.error(f"Ошибка добавления поста {post_id}: отпечатки не посчитаны: {type(e).__name__}: {e}")
            return False
        with self.connect() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE")
                if cursor.execute("SELECT 1 FROM posts WHERE post_id = ?", (post_id,)).fetchone():
                    return False             # уже записан: он сам себе не повтор
                if exact:
                    repeat = self._find_repeat(conn, folder_id, exact, words, weights, prints_checked_to or 0).match
                    if repeat:
                        cursor.execute(_REJECT_SQL, (post_id, folder_id, 'duplicate', 1, clock.utc_now()))
                        conn.commit()
                        log_repeat(folder_id, post_id, repeat, text, "запись")
                        return False
                # Обратная совместимость: если передан image_url, а media_urls нет — создаём
                if not media_urls and image_url:
                    media_urls = [image_url]
                # Если есть media_urls — первое пишем и в image_url (для старых мест кода)
                if media_urls and not image_url:
                    first = media_urls[0]
                    image_url = first.get('path') if isinstance(first, dict) else first
                media_urls_json = json.dumps(media_urls) if media_urls else None

                cursor.execute('''
                    INSERT OR IGNORE INTO posts
                    (post_id, source, source_name, title, text, url, author, image_url, media_urls, published_at,
                     folder_id, text_raw)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (post_id, source, source_name, title, text, url, author, image_url,
                      media_urls_json, published_at, folder_id, text_raw))
                added = cursor.rowcount > 0
                if added and exact:
                    cursor.execute(
                        "INSERT INTO post_prints (folder_id, post_id, exact, words, excerpt, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (folder_id, cursor.lastrowid, exact, prints.dumps(words), _excerpt(text), clock.utc_now()))
                conn.commit()
                return added
            except Exception as e:
                log.error(f"Ошибка добавления поста: {e}")
                return False

    def get_posts(self, folder_id: int = None, limit: int = 50, only_new: bool = False, source_filter: str = None) -> List[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            query = "SELECT * FROM posts WHERE 1=1"
            params = []
            if folder_id is not None:
                query += " AND folder_id = ?"
                params.append(folder_id)
            if only_new:
                query += " AND is_posted = 0"
            if source_filter and source_filter != 'all':
                query += " AND source = ?"
                params.append(source_filter)
            query += " ORDER BY parsed_at DESC LIMIT ?"
            params.append(limit)
            cursor.execute(query, params)
            columns = [desc[0] for desc in cursor.description]
            posts = [dict(zip(columns, row)) for row in cursor.fetchall()]
        return posts

    def get_post_by_id(self, id: int) -> Optional[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM posts WHERE id = ?", (id,))
            row = cursor.fetchone()
            if row:
                columns = [desc[0] for desc in cursor.description]
                post = dict(zip(columns, row))
            else:
                post = None
        return post

    def mark_as_posted(self, post_id: int):
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE posts SET is_posted = 1 WHERE id = ?", (post_id,))
            # Пост ушёл в канал (план, /posts, срочные) - срочная по нему решена.
            cursor.execute(f"UPDATE urgent_posts SET status = 'published', decided_at = ? "
                           f"WHERE post_id = ? AND status IN {_URGENT_ACTIVE_SQL}", (clock.utc_now(), post_id))
            # Срочная из очереди «Опубликовать все» ушла своим слотом (1.1).
            cursor.execute("UPDATE urgent_posts SET status = 'published', decided_at = ? "
                           "WHERE post_id = ? AND status = 'queued'", (clock.utc_now(), post_id))
            queued_sent = cursor.rowcount == 1
            conn.commit()
        if queued_sent:
            self.dismiss_duplicate_urgent(post_id)
        self.replace_scheduled_by_post(post_id)

    def replace_scheduled_by_post(self, post_id: int) -> int:
        """Пост опубликован (откуда угодно -- Срочные, /posts, автопилот) -- если
        он висел в чьём-то будущем pending-слоте, освобождаем слот и подставляем
        туда другого кандидата того же города. Если замены не нашлось -- слот
        убирается (cancelled), не остаётся ждущей записью с уже использованным
        постом. Возвращает число обработанных слотов.
        Только слоты автопилота, ещё не отправлявшиеся (#81): отложенный пост и
        рекламу ставил админ - их пост и текст не меняются (иначе отложенный на
        два канала пост после первого канала уходил во второй другим постом);
        слот, ждущий повтора, мог уже дойти в часть каналов."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, folder_id FROM scheduled_posts
                WHERE post_id = ? AND status = 'pending' AND origin = 'plan' AND attempts = 0
            """, (post_id,))
            rows = cursor.fetchall()

        # 13.10: в городе с ИИ-фильтром - только одобренные ИИ: здесь нельзя
        # проверить пост на лету, а непроверенный мог уйти в канал рекламой.
        # Свежих одобренных нет - слот удаляется, а не заполняется старой новостью.
        handled = 0
        filtered = self.ai_filtered_folders()
        for scheduled_id, folder_id in rows:
            candidates = self.get_posts_for_replacement(
                folder_id, limit=20, checked_only=folder_id in filtered)
            replacement = next((c for c in candidates if c.get('text')), None)
            if replacement:
                self.update_scheduled_post(
                    scheduled_id,
                    post_id=replacement['id'],
                    text=replacement.get('text'),
                    image_url=replacement.get('image_url'),
                    media_list=replacement.get('media_urls'),
                    text_markup=replacement.get('text_markup'),
                )
            else:
                self.cancel_scheduled(scheduled_id, reason="post published elsewhere, no replacement")
                log.warning(f"[AUTOPILOT] Слот {scheduled_id} города {folder_id}: "
                            f"пост {post_id} опубликован, замены не нашлось, слот убран")
            handled += 1
        return handled

    def update_post_media(self, post_id: int, media_urls: List[str]):
        """Обновляет список медиа поста (например, при замене фото)"""
        with self.connect() as conn:
            cursor = conn.cursor()
            image_url = media_urls[0] if media_urls else None
            cursor.execute(
                "UPDATE posts SET media_urls = ?, image_url = ? WHERE id = ?",
                (json.dumps(media_urls) if media_urls else None, image_url, post_id)
            )
            conn.commit()

    def get_posts_for_preload(self) -> List[Dict]:
        """Посты, медиа которых админ увидит в автопилоте (#48): сначала стоящие
        в плане (по времени слота), затем пул замен - одобренные ИИ, не
        опубликованные, не в плане, в городах с включённым автопилотом (новые
        первыми; только свежие - старше окна пула "Заменить" их не предложит).
        Только посты с медиа; media_urls - как в базе, строкой: по ней
        replace_post_media проверяет, что медиа не поменялись. folder_id - для
        переключателя фото по папкам (#60)."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT p.id, p.media_urls, p.folder_id FROM posts p
                JOIN (
                    SELECT post_id, MIN(scheduled_at) AS slot FROM scheduled_posts
                    WHERE """ + _HELD + """ AND post_id IS NOT NULL AND COALESCE(is_ad, 0) = 0
                    GROUP BY post_id
                ) s ON s.post_id = p.id
                WHERE p.media_urls IS NOT NULL AND p.media_urls <> ''
                ORDER BY s.slot
            """)
            planned = cursor.fetchall()
            cursor.execute("""
                SELECT p.id, p.media_urls, p.folder_id FROM posts p
                WHERE p.is_posted = 0
                  AND p.media_urls IS NOT NULL AND p.media_urls <> ''
                  AND p.ai_model IS NOT NULL
                  AND (p.ai_reject_reason IS NULL OR p.ai_reject_reason = '')
                  AND p.folder_id IN (SELECT folder_id FROM autopilot_settings WHERE is_enabled = 1)
                  AND """ + _FRESH + """
                  AND """ + _LONG_ENOUGH + """
                  AND p.id NOT IN (
                      SELECT post_id FROM scheduled_posts
                      WHERE """ + _HELD + """ AND post_id IS NOT NULL
                  )
                ORDER BY COALESCE(p.published_at, p.parsed_at) DESC, p.id DESC
            """, (_fresh_since(),))
            pool = cursor.fetchall()
        return [{'id': row[0], 'media_urls': row[1], 'folder_id': row[2]} for row in planned + pool]

    def replace_post_media(self, post_id: int, old_json: str, media: list) -> bool:
        """Меняет медиа поста и его ожидающих слотов плана на media (#48).

        Пишет, только если медиа поста в базе всё ещё old_json: пока фоновая
        загрузка работала, админ мог заменить фото в редакторе - его правка
        важнее. Слот меняется, только если в нём те же медиа, что и в посте:
        слот, медиа которого правили в плане, не трогается. image_url не
        меняется: по нему работают очистка файлов и их защита для плана.
        False - медиа поста уже другие, ничего не записано."""
        old_media = json.loads(old_json)
        new_json = json.dumps(media)
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("UPDATE posts SET media_urls = ? WHERE id = ? AND media_urls = ?",
                           (new_json, post_id, old_json))
            if cursor.rowcount == 0:
                conn.rollback()
                return False
            cursor.execute("""
                SELECT id, media_list FROM scheduled_posts
                WHERE post_id = ? AND status = 'pending' AND COALESCE(is_ad, 0) = 0
            """, (post_id,))
            for slot_id, raw in cursor.fetchall():
                try:
                    same = json.loads(raw) == old_media if raw else False
                except (json.JSONDecodeError, TypeError):
                    same = False
                if same:
                    cursor.execute("UPDATE scheduled_posts SET media_list = ? WHERE id = ? AND media_list = ?",
                                   (new_json, slot_id, raw))
            conn.commit()
        return True

    def post_exists(self, post_id: str) -> bool:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM posts WHERE post_id = ?", (post_id,))
            exists = cursor.fetchone() is not None
        return exists

    def cleanup_old_posts(self, days: int = 3) -> dict:
        """Удаляет ВСЕ посты старше N дней (и опубликованные, и нет).
        Возвращает dict со статистикой и списком image_url удалённых постов."""
        deleted_lines: List[str] = []
        with self.connect() as conn:
            cursor = conn.cursor()

            # Собираем image_url удаляемых постов (для очистки медиафайлов)
            cursor.execute("""
                SELECT image_url FROM posts
                WHERE parsed_at < datetime('now', ?)
                AND image_url IS NOT NULL AND image_url != ''
            """, (f'-{days} days',))
            deleted_images = [row[0] for row in cursor.fetchall()]

            # Удаляем опубликованные посты старше days дней
            rows = cursor.execute("""
                DELETE FROM posts
                WHERE is_posted = 1 AND parsed_at < datetime('now', ?)
                RETURNING id, folder_id
            """, (f'-{days} days',)).fetchall()
            deleted_lines += _mark_deleted(cursor, rows, f"cleanup:posted_{days}d")
            deleted_posted = len(rows)
            # Удаляем непрочитанные посты старше 7 дней (кроме тех, что ещё pending в плане)
            rows = cursor.execute("""
                DELETE FROM posts
                WHERE is_posted = 0 AND parsed_at < datetime('now', '-7 days')
                AND id NOT IN (
                    SELECT post_id FROM scheduled_posts
                    WHERE """ + _HELD + """ AND post_id IS NOT NULL
                )
                RETURNING id, folder_id
            """).fetchall()
            deleted_lines += _mark_deleted(cursor, rows, "cleanup:unposted_7d")
            deleted_unread = len(rows)
            deleted_posts = deleted_posted + deleted_unread

            # Удаляем завершённые слоты старше N дней (ждущие и отправляющиеся - нет)
            cursor.execute("""
                DELETE FROM scheduled_posts
                WHERE status NOT IN ('pending', 'sending')
                AND created_at < datetime('now', ?)
            """, (f'-{days} days',))
            deleted_scheduled = cursor.rowcount

            # Удаляем старую историю публикаций
            cursor.execute("""
                DELETE FROM post_history
                WHERE posted_at < datetime('now', ?)
            """, (f'-{days} days',))
            deleted_history = cursor.rowcount

            # Лимит 150 непрочитанных постов на город на каждый тип источника
            cursor.execute("SELECT DISTINCT folder_id, source FROM posts WHERE is_posted = 0 AND folder_id IS NOT NULL")
            folder_sources = [(row[0], row[1]) for row in cursor.fetchall()]
            deleted_over_limit = 0
            for folder_id, source in folder_sources:
                rows = cursor.execute("""
                    DELETE FROM posts
                    WHERE folder_id = ? AND source = ? AND is_posted = 0
                    AND id NOT IN (
                        SELECT id FROM posts
                        WHERE folder_id = ? AND source = ? AND is_posted = 0
                        ORDER BY COALESCE(published_at, parsed_at) DESC
                        LIMIT 150
                    )
                    AND id NOT IN (
                        SELECT post_id FROM scheduled_posts
                        WHERE """ + _HELD + """ AND post_id IS NOT NULL
                    )
                    RETURNING id, folder_id
                """, (folder_id, source, folder_id, source)).fetchall()
                deleted_lines += _mark_deleted(cursor, rows, f"cleanup:over_limit_{source}")
                deleted_over_limit += len(rows)

            # Отпечатки постов - свой срок (POST_MEMORY_DAYS), не зависит от
            # параметра days (тот регулирует хранение самих постов)
            cursor.execute(
                "DELETE FROM post_prints WHERE created_at < datetime('now', ?)",
                (f'-{POST_MEMORY_DAYS} days',),
            )
            deleted_prints = cursor.rowcount
            # Отвергнутые на входе (#88) - столько же: память о посте одна
            cursor.execute(
                "DELETE FROM rejected_posts WHERE rejected_at < datetime('now', ?)",
                (f'-{POST_MEMORY_DAYS} days',),
            )

            # Журнал удалений (#52) - своя ретеншен-политика, как у отпечатков
            cursor.execute(
                "DELETE FROM post_deletions WHERE deleted_at < datetime('now', ?)",
                (f'-{POST_DELETIONS_DAYS} days',),
            )
            cursor.execute(
                "DELETE FROM removed_by_admin WHERE removed_at < datetime('now', ?)",
                (f'-{REMOVED_BY_ADMIN_DAYS} days',),
            )

            conn.commit()
        for line in deleted_lines:
            log.info(line)
        return {
            'posts': deleted_posts + deleted_over_limit,
            'scheduled': deleted_scheduled,
            'history': deleted_history,
            'images': deleted_images,
            'prints': deleted_prints
        }

    def _migrate_stopwords(self, cursor):
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS stop_words (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                word TEXT UNIQUE NOT NULL
            )
        """)

    def _migrate_bot_messages(self, cursor):
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS bot_messages (
                key TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                message_id TEXT NOT NULL,
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)

    def _migrate_owner_alerts(self, cursor):
        """Мониторинг для владельца (#16, 07.11): сигналы с последней сводки
        (вид, сколько раз, первый и последний раз, последняя подробность) и
        мелкое состояние наблюдателя (когда кончился цикл сбора и т.п.)."""
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS owner_alerts (
                kind TEXT PRIMARY KEY,
                count INTEGER NOT NULL DEFAULT 0,
                first_at TIMESTAMP NOT NULL,
                last_at TIMESTAMP NOT NULL,
                detail TEXT
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS monitor_state (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

    def _migrate_urgent(self, cursor):
        """Срочные слова и исключения (#81, срочные 1.1): один список на все
        города, вид - слово или исключение (utils/urgent_words.py). До 1.1
        таблица была без вида, а 15 слов по умолчанию код клал при каждом
        показе экрана, если список пуст. Теперь они переносятся один раз -
        здесь, когда таблица создаётся или перестраивается: удалённые админами
        слова сами не возвращаются. Слова старой таблицы нормализуются
        («ё» -> «е»), как их теперь ищет отбор."""
        from utils.urgent_words import DEFAULT_WORDS, KIND_WORD, normalize
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(urgent_words)")}
        if "kind" in columns:
            return
        cursor.execute("""
            CREATE TABLE urgent_words_new (
                kind TEXT NOT NULL CHECK (kind IN ('word', 'exclude')),
                word TEXT NOT NULL,
                PRIMARY KEY (kind, word)
            )
        """)
        old = [row[0] for row in cursor.execute("SELECT word FROM urgent_words")] if columns else []
        words = [w for w in dict.fromkeys(normalize(w) for w in old) if w] or list(DEFAULT_WORDS)
        cursor.executemany("INSERT OR IGNORE INTO urgent_words_new (kind, word) VALUES (?, ?)",
                           [(KIND_WORD, w) for w in words])
        cursor.execute("DROP TABLE IF EXISTS urgent_words")
        cursor.execute("ALTER TABLE urgent_words_new RENAME TO urgent_words")
        log.info(f"[URGENT_WORDS] миграция: слов {len(words)} "
                 f"({'из старой таблицы' if old else 'по умолчанию'})")

    def _migrate_ai_model(self, cursor):
        """Отметка, каким ИИ-классификатором проверен пост - в отличие от
        ai_reject_reason (пишется только при отказе), это поле пишется при ЛЮБОМ
        вердикте модели, чтобы отличать "прошёл проверку" от "ещё не проверялся".
        14.08, часть работы над фоновой доклассификацией резерва для "Заменить"."""
        try:
            cursor.execute("ALTER TABLE posts ADD COLUMN ai_model TEXT DEFAULT NULL")
        except Exception:
            pass

    def _migrate_ai_reject_reason(self, cursor):
        """Причина отказа ИИ-фильтра; пусто - пост не отклонён. В боевой базе
        колонка была, а код её не создавал: на чистой базе падали пул замен и
        загрузка медиа заранее (#19). Схему сторожит tests/test_schema.py."""
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(posts)")}
        if "ai_reject_reason" not in columns:
            cursor.execute("ALTER TABLE posts ADD COLUMN ai_reject_reason TEXT")

    def _migrate_text_raw(self, cursor):
        """Текст поста как его отдал источник, до очистки (text - после).
        Нужен, чтобы проверять правки очистителя на настоящих постах: старый и
        новый очиститель на одном сыром тексте (#53, text_cleaner 2). Живёт
        столько же, сколько пост. Так же устроено в news_parser."""
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(posts)")}
        if "text_raw" not in columns:
            cursor.execute("ALTER TABLE posts ADD COLUMN text_raw TEXT")

    def _migrate_text_markup(self, cursor):
        """Форматирование админа к тексту поста: разметка MAX (JSON, отступы в
        UTF-16) - в posts (правка срочной) и scheduled_posts (правка в плане,
        реклама, отложенная публикация). Пусто - текст простой. HTML из текста
        и разметки собирает utils/message_text.py при отправке и показе (#92)."""
        for table in ("posts", "scheduled_posts"):
            columns = {row[1] for row in cursor.execute(f"PRAGMA table_info({table})")}
            if "text_markup" not in columns:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN text_markup TEXT")

    def _migrate_post_deletions(self, cursor):
        """Журнал удалений постов (#52), см. POST_DELETIONS_DAYS вверху файла.
        Триггер AFTER DELETE ловит любое удаление из posts, кем бы оно ни было
        сделано; причину ставит наш код (_mark_deleted). Идемпотентно."""
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS post_deletions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL,
                source_key TEXT,
                folder_id INTEGER,
                source TEXT,
                was_posted INTEGER,
                reason TEXT,
                deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_post_deletions_post ON post_deletions(post_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_post_deletions_key ON post_deletions(source_key)")
        cursor.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_posts_deleted AFTER DELETE ON posts
            BEGIN
                INSERT INTO post_deletions (post_id, source_key, folder_id, source, was_posted)
                VALUES (OLD.id, OLD.post_id, OLD.folder_id, OLD.source, OLD.is_posted);
            END
        """)

    def _migrate_removed_by_admin(self, cursor):
        """Копии постов, которые убрал админ (REMOVED_BY_ADMIN_DAYS вверху файла).
        Идемпотентно."""
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS removed_by_admin (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL,
                source_key TEXT,
                url TEXT,
                folder_id INTEGER,
                source_name TEXT,
                text TEXT,
                ai_model TEXT,
                ai_reject_reason TEXT,
                reason TEXT NOT NULL,
                removed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

    def _migrate_rejected_posts(self, cursor):
        """Посты, отвергнутые на входе (#88): стоп-слово, повтор, длина,
        реклама, видео не прикрепилось, пусто. Ключ - post_id источника и
        папка: повтор, видео (VIDEO_FOLDERS) и "пусто" решаются в папке, а один
        канал может стоять в нескольких папках. final=0 - только видео, которое
        не скачалось: одна попытка через сутки."""
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS rejected_posts (
                source_key TEXT NOT NULL,
                folder_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                final INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 1,
                rejected_at TIMESTAMP NOT NULL,
                PRIMARY KEY (source_key, folder_id)
            )
        """)

    def post_seen(self, source_key: str, folder_id: int) -> Optional[str]:
        """Видел ли бот этот пост источника (#88). Первая и самая дешёвая проверка
        входа: такой пост не проверяется заново, его медиа не трогаются.

        'stored' - лежит в базе; 'deleted' - удалён (журнал удалений,
        POST_MEMORY_DAYS); 'rejected' - отвергнут на входе (у видео, которое не
        скачалось впервые, - ещё сутки; в этой папке); None - новый."""
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM posts WHERE post_id = ?", (source_key,)).fetchone():
                return 'stored'
            if conn.execute("SELECT 1 FROM post_deletions WHERE source_key = ? LIMIT 1", (source_key,)).fetchone():
                return 'deleted'
            row = conn.execute("SELECT final, rejected_at FROM rejected_posts WHERE source_key = ? AND folder_id = ?",
                               (source_key, folder_id)).fetchone()
        if row is None:
            return None
        final, rejected_at = row
        if final or _as_dt(rejected_at) > clock.utc_now() - timedelta(hours=VIDEO_RETRY_HOURS):
            return 'rejected'
        return None                      # видео не скачалось сутки назад: последняя попытка

    def reject_post(self, source_key: str, folder_id: int, reason: str, final: bool = True) -> None:
        """Пост не берётся в этой папке (#88). final=False - видео не
        скачалось: при второй неудаче отказ становится окончательным. Одним
        запросом: "Спарсить сейчас" может идти одновременно с циклом."""
        with self.connect() as conn:
            conn.execute(_REJECT_SQL, (source_key, folder_id, reason, int(final), clock.utc_now()))
            conn.commit()

    def take_unknown_deletions(self) -> List[Dict]:
        """Удаления без причины - путь, которого код не знает (#52). Помечает их
        reason='unknown' и возвращает, чтобы о каждом сообщить в лог один раз."""
        with self.connect() as conn:
            rows = conn.execute(
                "UPDATE post_deletions SET reason = 'unknown' WHERE reason IS NULL "
                "RETURNING post_id, folder_id, source_key, deleted_at"
            ).fetchall()
            conn.commit()
        return [{"post_id": r[0], "folder_id": r[1], "source_key": r[2], "deleted_at": r[3]}
                for r in rows]

    def _migrate_prints(self, cursor):
        """Отпечатки постов (18.11.2026, bots-core v0.9.0): одна база повторов.

        У каждого записанного поста с текстом от bots_core.prints.MIN_WORDS слов -
        два отпечатка: точный (копия буква в букву) и по словам (пересказ).
        Пишутся, когда пост записан в базу (add_post), и хранятся
        POST_MEMORY_DAYS, что бы с постом ни стало. post_id - номер поста в
        posts, excerpt - начало его текста (пост живёт 3-7 дней, а разбор пар
        повторов должен видеть оригинал); у отпечатков, перенесённых из старой
        таблицы, нет ни того, ни другого, ни отпечатка по словам.

        До 18.11 повторы ловил только точный отпечаток: колонка posts.fingerprint
        с уникальным индексом (папка, отпечаток) и таблица post_fingerprints
        опубликованных и снятых постов. Один раз, если они есть: отпечатки
        постов из posts (с временем записи поста), старые точные отпечатки
        (со своим временем - точные копии ловятся весь месяц сразу), затем
        старые индекс, колонка и таблица удаляются. Повторов в пуле перенос не
        удаляет: пул обновляется за сутки (POOL_FRESH_HOURS)."""
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS post_prints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                folder_id INTEGER NOT NULL,
                post_id INTEGER,
                exact TEXT NOT NULL,
                words TEXT,
                excerpt TEXT,
                created_at TIMESTAMP NOT NULL
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_post_prints_folder ON post_prints(folder_id, created_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_post_prints_exact ON post_prints(exact)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_post_prints_post ON post_prints(post_id)")

        columns = {row[1] for row in cursor.execute("PRAGMA table_info(posts)")}
        old_table = cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'post_fingerprints'").fetchone()
        if 'fingerprint' not in columns and not old_table:
            return
        started = time.monotonic()
        moved_posts = 0
        rows = cursor.execute(
            "SELECT id, folder_id, text, parsed_at FROM posts WHERE folder_id IS NOT NULL AND text IS NOT NULL "
            "AND id NOT IN (SELECT post_id FROM post_prints WHERE post_id IS NOT NULL)").fetchall()
        for post_id, folder_id, text, parsed_at in rows:
            exact = prints.exact(text)
            if exact:
                cursor.execute(
                    "INSERT INTO post_prints (folder_id, post_id, exact, words, excerpt, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (folder_id, post_id, exact, prints.dumps(prints.words(text)), _excerpt(text),
                     parsed_at or clock.utc_now()))
                moved_posts += 1
        moved_old = 0
        if old_table:
            cursor.execute(
                "INSERT INTO post_prints (folder_id, exact, created_at) "
                "SELECT folder_id, fingerprint, posted_at FROM post_fingerprints")
            moved_old = cursor.rowcount
            cursor.execute("DROP TABLE post_fingerprints")
        if 'fingerprint' in columns:
            cursor.execute("DROP INDEX IF EXISTS idx_posts_folder_fingerprint_unique")
            cursor.execute("ALTER TABLE posts DROP COLUMN fingerprint")
        log.info(f"[MIGRATE] отпечатки постов: из posts {moved_posts}, из post_fingerprints {moved_old}, "
                 f"старые индекс, колонка и таблица удалены за {time.monotonic() - started:.1f} с")

    # --- повторы (отпечатки постов) ----------------------------------------------

    # Частоты слов - одни на процесс (Database() создаётся во многих модулях):
    # (время подсчёта по time.monotonic, Weights). Пересчитывает задача
    # print_weights в потоке планировщика; если её ещё не было или она не
    # прошла - первая проверка, тоже не в цикле событий (вход сбора проверяет в
    # потоке, запись поста - тоже). Пересчёт один: кто пришёл вторым, ждёт его.
    _weights: Optional[tuple] = None
    _weights_lock = threading.Lock()

    def refresh_print_weights(self) -> prints.Weights:
        """Пересчитать частоты слов по отпечаткам всех городов за
        POST_MEMORY_DAYS. Около секунды на 40 тысяч отпечатков."""
        with Database._weights_lock:
            return self._count_print_weights()

    def _count_print_weights(self) -> prints.Weights:
        since = clock.utc_now() - timedelta(days=POST_MEMORY_DAYS)
        with self.connect() as conn:
            weights = prints.count(prints.loads(row[0]) for row in conn.execute(
                "SELECT words FROM post_prints WHERE words IS NOT NULL AND created_at >= ?", (since,)))
        Database._weights = (time.monotonic(), weights)
        return weights

    @staticmethod
    def _fresh_weights() -> Optional[prints.Weights]:
        cached = Database._weights
        if (cached and time.monotonic() - cached[0] < PRINT_WEIGHTS_HOURS * 3600
                and cached[1].docs >= PRINT_WEIGHTS_STABLE_DOCS):
            return cached[1]
        return None

    def print_weights(self) -> prints.Weights:
        """Частоты слов, не старше PRINT_WEIGHTS_HOURS; нет, устарели или
        посчитаны по малому числу отпечатков (PRINT_WEIGHTS_STABLE_DOCS) -
        пересчёт здесь же, один на все потоки."""
        weights = self._fresh_weights()
        if weights is not None:
            return weights
        with Database._weights_lock:
            return self._fresh_weights() or self._count_print_weights()

    def _find_repeat(self, conn, folder_id: int, exact: str, words: Optional[dict],
                     weights: Optional[prints.Weights], after_print: int = 0) -> RepeatCheck:
        """Отпечаток папки за POST_MEMORY_DAYS, повтором которого будет пост с
        этими отпечатками: сначала точная копия (всегда), затем самый похожий
        по словам среди отпечатков с номером больше after_print (если
        отпечатков уже PRINT_WEIGHTS_STABLE_DOCS). checked_to - наибольший
        номер просмотренного отпечатка папки: отпечаток, записанный позже,
        получит номер больше (писатель у базы один, номера растут)."""
        since = clock.utc_now() - timedelta(days=POST_MEMORY_DAYS)
        row = conn.execute(
            "SELECT post_id, excerpt FROM post_prints WHERE folder_id = ? AND exact = ? AND created_at >= ? "
            "ORDER BY created_at LIMIT 1", (folder_id, exact, since)).fetchone()
        if row:
            return RepeatCheck(prints.Match(Original(*row), 1.0), after_print)
        if not words or weights is None or weights.docs < PRINT_WEIGHTS_STABLE_DOCS:
            return RepeatCheck(None, after_print)
        candidates = conn.execute(
            "SELECT id, post_id, excerpt, words FROM post_prints WHERE folder_id = ? AND id > ? "
            "AND words IS NOT NULL AND created_at >= ?", (folder_id, after_print, since)).fetchall()
        checked_to = max((c[0] for c in candidates), default=after_print)
        found = prints.best_match(words, ((Original(pid, excerpt), prints.loads(w)) for _, pid, excerpt, w in candidates),
                                  weights)
        return RepeatCheck(found, checked_to)

    def find_repeat(self, folder_id: int, text: str) -> RepeatCheck:
        """Повтор ли текст поста в этой папке - вход сбора, до медиа и ИИ.
        Около 50 мс при 1300 отпечатках города: вызывать не из цикла событий.
        match - пост-оригинал и похожесть, None - не повтор или текст короче
        bots_core.prints.MIN_WORDS слов; checked_to передаётся в add_post:
        окончательная проверка при записи сравнивает только с отпечатками,
        записанными после этой (за время скачивания медиа их единицы)."""
        exact = prints.exact(text)
        if not exact or folder_id is None:
            return RepeatCheck(None, 0)
        words = prints.words(text)
        weights = self.print_weights() if words else None
        with self.connect() as conn:
            return self._find_repeat(conn, folder_id, exact, words, weights)

    def _migrate_autopilot(self, cursor):
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS admin_chats (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL
            )
        """)
        # Таблица для хранения mid сообщений сводки
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS autopilot_summary_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                folder_id INTEGER NOT NULL,
                mid TEXT NOT NULL,
                UNIQUE(user_id, folder_id)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS autopilot_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                folder_id INTEGER UNIQUE NOT NULL,
                is_enabled INTEGER DEFAULT 0,
                posts_per_day INTEGER DEFAULT 5,
                slots TEXT DEFAULT '[]',
                plan_time TEXT DEFAULT '08:00',
                report_time TEXT DEFAULT '09:00',
                FOREIGN KEY (folder_id) REFERENCES folders(id) ON DELETE CASCADE
            )
        """)
        # Миграция: добавляем report_time если нет
        try:
            cursor.execute("ALTER TABLE autopilot_settings ADD COLUMN report_time TEXT DEFAULT '09:00'")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Автопилот
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Срочные новости
    # ------------------------------------------------------------------

    def get_post_by_source_id(self, post_id: str) -> Optional[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM posts WHERE post_id = ?", (post_id,))
            row = cursor.fetchone()
        if not row:
            return None
        columns = [desc[0] for desc in cursor.description]
        item = dict(zip(columns, row))
        if item.get('media_urls'):
            try:
                item['media_urls'] = json.loads(item['media_urls'])
            except Exception:
                pass
        return item

    def get_urgent_words(self, kind: str = "word") -> List[str]:
        """Срочные слова (kind="word") или исключения ("exclude"), по алфавиту."""
        with self.connect() as conn:
            return [r[0] for r in conn.execute("SELECT word FROM urgent_words WHERE kind = ? ORDER BY word",
                                               (kind,)).fetchall()]

    def add_urgent_words(self, words, kind: str = "word") -> List[str]:
        """Добавляет слова (уже нормализованные, utils/urgent_words.normalize);
        возвращает добавленные - кроме тех, что уже были."""
        added = []
        with self.connect() as conn:
            for word in words:
                cursor = conn.execute("INSERT OR IGNORE INTO urgent_words (kind, word) VALUES (?, ?)", (kind, word))
                if cursor.rowcount == 1:
                    added.append(word)
            conn.commit()
        return added

    def add_urgent_word(self, word: str, kind: str = "word") -> bool:
        from utils.urgent_words import normalize
        return bool(self.add_urgent_words([normalize(word)], kind))

    def remove_urgent_word(self, word: str, kind: str = "word") -> bool:
        with self.connect() as conn:
            cursor = conn.execute("DELETE FROM urgent_words WHERE kind = ? AND word = ?", (kind, word))
            conn.commit()
            return cursor.rowcount > 0

    def urgent_posts_for_measure(self, days: int) -> List[Dict]:
        """Посты за days дней (id, folder_id, text, approved - одобрен ли
        ИИ-фильтром) городов, где срочные включены, - для замера нового
        срочного слова или исключения перед сохранением."""
        since = clock.utc_now() - timedelta(days=days)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, folder_id, text, ai_model IS NOT NULL AND COALESCE(ai_reject_reason, '') = '' "
                "FROM posts WHERE parsed_at >= ? AND text IS NOT NULL AND folder_id IN "
                "(SELECT folder_id FROM urgent_cities WHERE mode <> ?) ORDER BY parsed_at DESC",
                (since, URGENT_OFF)).fetchall()
        return [{"id": r[0], "folder_id": r[1], "text": r[2], "approved": bool(r[3])} for r in rows]

    def set_ai_reject_reason(self, post_id: int, reason: str):
        """Отказ с причиной (для тестов и ручных правок); ответ модели
        (ai_model_says) - по меткам причины ("реклама:", "чужой регион:"), как
        у переноса старых отказов. Вердикт модели пишет save_ai_verdict."""
        says = ",".join(k for k, label in ((MODEL_AD, "реклама:"), (MODEL_FOREIGN, "чужой регион:"))
                        if label in (reason or "")) or None
        with self.connect() as conn:
            conn.execute("UPDATE posts SET ai_reject_reason = ?, ai_model_says = ? WHERE id = ?",
                         (reason, says, post_id))
            conn.commit()

    def set_ai_model(self, post_id: int, model: str):
        """Отмечает пост как проверенный ИИ-фильтром (успешно получен вердикт,
        независимо от того, какой) - отличает "проверен и прошёл" от "ещё не
        проверялся" (у обоих ai_reject_reason пуст)."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE posts SET ai_model=? WHERE id=?",
                (model, post_id)
            )
            conn.commit()

    # ------------------------------------------------------------------
    # Срочные (#81, версия 1). Срочная - своя строка urgent_posts с жизнью в
    # базе (принцип 8), а не поля поста: перезапуск ничего не теряет, и версия
    # 2 (автопубликация) добавит только переход ready -> published без админа.
    #
    #   check   - ждёт ИИ-фильтра            -> rejected | media | ready |
    #                                           unchecked (модель не ответила URGENT_CHECK_TRIES раз)
    #   media   - одобрена, медиа грузится   -> ready | no_media
    #   ready   - на экране у админов        -> publishing | queued | skipped | duplicate
    #   publishing -> published | ready (не ушла)
    #   queued  - «Опубликовать все» (1.1): ждёт своего слота в «Отложенных»
    #             -> published (слот ушёл) | skipped (слот удалили или в нём
    #             другой пост) | failed / missed (слот не ушёл). Срок 3 часа
    #             её не снимает: админ одобрил её свежей.
    #   check, media, ready -> expired (новости больше URGENT_MAX_AGE_HOURS),
    #                          published (пост ушёл в канал другим путём)
    # skipped - «Удалить» (до 1.1 - «Далее»). Правка текста и выбор медиа -
    # у срочной (text, text_markup, media_pick), пост не меняется.
    # Город: urgent_cities.mode (URGENT_MODES), нет строки - выключены. Бот
    # отбирает срочные во всех включённых городах (_URGENT_SELECTING), экран
    # и уведомление показывают города, где публикует админ (_URGENT_SHOWN):
    # в версии 2 город с автопубликацией админу не показывается.
    # Админ: urgent_admins.notify, нет строки - уведомления включены.
    # ------------------------------------------------------------------

    def match_urgent_word(self, text: str) -> Optional[str]:
        """Первое срочное слово текста по правилу utils/urgent_words.match:
        с начала слова (04.11: раньше искалась подстрока), фразы-исключения
        вырезаются до поиска (1.1)."""
        from utils.urgent_words import KIND_EXCLUDE, KIND_WORD, match
        if not text:
            return None
        return match(text, self.get_urgent_words(KIND_WORD), self.get_urgent_words(KIND_EXCLUDE))

    # --- города и админы ------------------------------------------------

    def urgent_modes(self) -> Dict[int, str]:
        """Режим срочных по городам; города без строки - URGENT_OFF."""
        with self.connect() as conn:
            return dict(conn.execute("SELECT folder_id, mode FROM urgent_cities").fetchall())

    def set_urgent_mode(self, folder_ids, mode: str) -> None:
        if mode not in URGENT_MODES:
            raise ValueError(f"неизвестный режим срочных: {mode!r}")
        with self.connect() as conn:
            conn.executemany(
                "INSERT INTO urgent_cities (folder_id, mode) VALUES (?, ?) "
                "ON CONFLICT(folder_id) DO UPDATE SET mode = excluded.mode",
                [(int(folder_id), mode) for folder_id in folder_ids])
            conn.commit()

    def urgent_admin(self, user_id: int) -> Dict:
        """{'notify': bool, 'last_notice_at': datetime | None}."""
        with self.connect() as conn:
            row = conn.execute("SELECT notify, last_notice_at FROM urgent_admins WHERE user_id = ?",
                               (user_id,)).fetchone()
        if row is None:
            return {"notify": True, "last_notice_at": None}
        return {"notify": bool(row[0]), "last_notice_at": _as_dt(row[1]) if row[1] else None}

    def set_urgent_notify(self, user_id: int, notify: bool) -> None:
        with self.connect() as conn:
            conn.execute("INSERT INTO urgent_admins (user_id, notify) VALUES (?, ?) "
                         "ON CONFLICT(user_id) DO UPDATE SET notify = excluded.notify",
                         (user_id, int(notify)))
            conn.commit()

    def set_urgent_notice_at(self, user_id: int, at: datetime) -> None:
        with self.connect() as conn:
            conn.execute("INSERT INTO urgent_admins (user_id, last_notice_at) VALUES (?, ?) "
                         "ON CONFLICT(user_id) DO UPDATE SET last_notice_at = excluded.last_notice_at",
                         (user_id, at))
            conn.commit()

    # --- отбор ----------------------------------------------------------
    # Включённый город - условие каждого запроса отбора и экрана: город
    # выключили - его срочные не проверяются и не видны, а через
    # URGENT_MAX_AGE_HOURS истекают.
    _URGENT_SELECTING = "u.folder_id IN (SELECT folder_id FROM urgent_cities WHERE mode <> '" + URGENT_OFF + "')"
    _URGENT_SHOWN = "u.folder_id IN (SELECT folder_id FROM urgent_cities WHERE mode = '" + URGENT_MANUAL + "')"

    def queue_urgent(self, post_id: int, word: str) -> bool:
        """Пост со срочным словом - в очередь проверки, если его город включён и
        новость не старше URGENT_MAX_AGE_HOURS. Время новости - публикация в
        источнике, иначе время сбора. Повторный вызов для того же поста ничего
        не меняет. True - поставлен."""
        with self.connect() as conn:
            cursor = conn.execute(
                "INSERT INTO urgent_posts (post_id, folder_id, word, status, news_at, queued_at) "
                "SELECT p.id, p.folder_id, ?, 'check', COALESCE(p.published_at, p.parsed_at), ? FROM posts p "
                "WHERE p.id = ? AND p.is_posted = 0 AND COALESCE(p.published_at, p.parsed_at) >= ? "
                "AND p.folder_id IN (SELECT folder_id FROM urgent_cities WHERE mode <> ?) "
                "ON CONFLICT(post_id) DO NOTHING",
                (word, clock.utc_now(), post_id, urgent_fresh_since(), URGENT_OFF))
            conn.commit()
            return cursor.rowcount == 1

    def expire_urgent(self, now: datetime) -> int:
        """Новости старше URGENT_MAX_AGE_HOURS - уже не срочные: expired."""
        with self.connect() as conn:
            cursor = conn.execute(
                f"UPDATE urgent_posts SET status = 'expired', decided_at = ? "
                f"WHERE status IN {_URGENT_ACTIVE_SQL} AND news_at < ?",
                (now, urgent_fresh_since(now)))
            conn.commit()
            return cursor.rowcount

    def urgent_turn(self, folder_ids) -> List[int]:
        """Включённые города из folder_ids, где срочные ждут модели, по кругу:
        первым - тот, кого модель дольше всех не проверяла (ещё ни разу -
        раньше всех). Так активный город не забирает всё время модели."""
        folder_ids = [int(f) for f in folder_ids]
        if not folder_ids:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT u.folder_id FROM urgent_posts u "
                "JOIN posts p ON p.id = u.post_id "
                "LEFT JOIN urgent_cities c ON c.folder_id = u.folder_id "
                f"WHERE u.status = 'check' AND p.is_posted = 0 AND {self._URGENT_SELECTING} "
                f"AND u.folder_id IN ({','.join('?' * len(folder_ids))}) "
                "GROUP BY u.folder_id "
                "ORDER BY MAX(c.last_check_at IS NOT NULL), MAX(c.last_check_at), u.folder_id",
                folder_ids).fetchall()
        return [row[0] for row in rows]

    def next_urgent_check(self, folder_id: int) -> Optional[Dict]:
        """Самая свежая срочная города, ждущая модели."""
        rows = self._urgent_rows(
            f"u.status = 'check' AND p.is_posted = 0 AND u.folder_id = ? AND {self._URGENT_SELECTING}",
            (folder_id,), limit=1)
        return rows[0] if rows else None

    def urgent_city_checked(self, folder_id: int, at: datetime) -> None:
        """Ход города в круге сделан (модель ответила)."""
        with self.connect() as conn:
            conn.execute("UPDATE urgent_cities SET last_check_at = ? WHERE folder_id = ?", (at, folder_id))
            conn.commit()

    def set_urgent_rejected(self, post_id: int, at: datetime) -> None:
        self._urgent_move(post_id, ('check',), 'rejected', decided_at=at)

    def urgent_no_verdict(self, post_id: int, folder_id: int, at: datetime, max_tries: int,
                          count: bool) -> str:
        """Модель не ответила по срочной. Ход города переходит к другим. count
        - засчитать попытку (модель отвечает другим, молчит именно по этому
        посту): после max_tries таких раз - unchecked, непроверенное не
        показываем. Сбой самой модели (count=False) попыток не тратит.
        Возвращает состояние срочной ('' - её уже нет)."""
        with self.connect() as conn:
            if count:
                conn.execute(
                    "UPDATE urgent_posts SET check_tries = check_tries + 1, "
                    "status = CASE WHEN check_tries + 1 >= ? THEN 'unchecked' ELSE status END, "
                    "decided_at = CASE WHEN check_tries + 1 >= ? THEN ? ELSE decided_at END "
                    "WHERE post_id = ? AND status = 'check'", (max_tries, max_tries, at, post_id))
            conn.execute("UPDATE urgent_cities SET last_check_at = ? WHERE folder_id = ?", (at, folder_id))
            conn.commit()
            row = conn.execute("SELECT status FROM urgent_posts WHERE post_id = ?", (post_id,)).fetchone()
        return row[0] if row else ''

    def set_urgent_approved(self, post_id: int, needs_media: bool, at: datetime) -> Optional[str]:
        """Модель одобрила: с медиа - загрузка (media), без медиа - на экран
        (ready). Возвращает новое состояние; None - пока модель думала,
        срочную решили иначе (пост ушёл в канал, дубль, срок)."""
        if needs_media:
            return 'media' if self._urgent_move(post_id, ('check',), 'media', retry_at=at) else None
        return 'ready' if self._urgent_move(post_id, ('check',), 'ready', ready_at=at) else None

    def urgent_media_due(self, now: datetime, limit: int) -> List[Dict]:
        """Срочные, чьё медиа пора загрузить (первая попытка или повтор)."""
        return self._urgent_rows(
            f"u.status = 'media' AND u.retry_at <= ? AND p.is_posted = 0 AND {self._URGENT_SELECTING}",
            (now,), limit=limit, order="u.retry_at, u.post_id")

    def urgent_media_loaded(self, post_id: int, at: datetime) -> bool:
        return self._urgent_move(post_id, ('media',), 'ready', ready_at=at, note=None)

    def urgent_media_failed(self, post_id: int, reason: str, now: datetime,
                            max_tries: int, retry_at: datetime) -> Optional[str]:
        """Медиа не загрузилось: повтор в retry_at, после max_tries попыток -
        no_media (такая срочная не нужна, решение владельца 04.11).
        Возвращает новое состояние; None - срочную уже решили иначе."""
        with self.connect() as conn:
            cursor = conn.execute(
                "UPDATE urgent_posts SET media_tries = media_tries + 1, note = ?, "
                "status = CASE WHEN media_tries + 1 >= ? THEN 'no_media' ELSE 'media' END, "
                "retry_at = CASE WHEN media_tries + 1 >= ? THEN NULL ELSE ? END, "
                "decided_at = CASE WHEN media_tries + 1 >= ? THEN ? ELSE NULL END "
                "WHERE post_id = ? AND status = 'media'",
                (reason[:300], max_tries, max_tries, retry_at, max_tries, now, post_id))
            conn.commit()
            if cursor.rowcount != 1:
                return None
            return conn.execute("SELECT status FROM urgent_posts WHERE post_id = ?", (post_id,)).fetchone()[0]

    # --- экран ----------------------------------------------------------

    def urgent_queue_counts(self) -> Dict[int, int]:
        """Срочных на экране по включённым городам (только свежие)."""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT u.folder_id, COUNT(*) FROM urgent_posts u WHERE u.status = 'ready' "
                f"AND u.news_at >= ? AND {self._URGENT_SHOWN} GROUP BY u.folder_id",
                (urgent_fresh_since(),)).fetchall()
        return dict(rows)

    # Срочные на экране: свежие ready в городах, где публикует админ. Порядок -
    # свежие первыми, по (news_at, post_id). Курсор листания - сама срочная, а
    # не место в списке: новые срочные, пришедшие между нажатиями, порядок не
    # сдвигают (27.07). Листание по кругу (1.1) - в handlers/urgent.py.
    _URGENT_ON_SCREEN = "u.status = 'ready' AND u.news_at >= ? AND " + _URGENT_SHOWN
    _NEWER = "(u.news_at > ? OR (u.news_at = ? AND u.post_id > ?))"
    _OLDER = "(u.news_at < ? OR (u.news_at = ? AND u.post_id < ?))"

    def next_urgent(self, after: Optional[Dict] = None) -> Optional[Dict]:
        """Самая свежая срочная на экране, а после after - первая строго
        старше неё."""
        where, params = self._URGENT_ON_SCREEN, [urgent_fresh_since()]
        if after is not None:
            where += " AND " + self._OLDER
            params += [after['news_at'], after['news_at'], after['id']]
        rows = self._urgent_rows(where, params, limit=1)
        return rows[0] if rows else None

    def prev_urgent(self, before: Optional[Dict] = None) -> Optional[Dict]:
        """Самая старая срочная на экране, а перед before - первая строго
        свежее неё."""
        where, params = self._URGENT_ON_SCREEN, [urgent_fresh_since()]
        if before is not None:
            where += " AND " + self._NEWER
            params += [before['news_at'], before['news_at'], before['id']]
        rows = self._urgent_rows(where, params, limit=1, order="u.news_at ASC, u.post_id ASC")
        return rows[0] if rows else None

    def urgent_position(self, post: Dict) -> tuple:
        """(k, N): место срочной в нынешнем списке экрана (1 - самая свежая) и
        сколько их всего."""
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM({self._NEWER}), 0) FROM urgent_posts u "
                f"WHERE {self._URGENT_ON_SCREEN}",
                (post['news_at'], post['news_at'], post['id'], urgent_fresh_since())).fetchone()
        return row[1] + 1, row[0]

    def urgent_on_screen(self) -> List[Dict]:
        """Все срочные на экране, свежие первыми («Опубликовать все»)."""
        return self._urgent_rows(self._URGENT_ON_SCREEN, [urgent_fresh_since()], limit=10_000)

    def set_urgent_text(self, post_id: int, text: str, text_markup: Optional[str]) -> bool:
        """Текст срочной для канала (правка админа). Пост не меняется. Только у
        срочной на экране; False - её уже публикуют, опубликовали или сняли."""
        with self.connect() as conn:
            cursor = conn.execute("UPDATE urgent_posts SET text = ?, text_markup = ? "
                                  "WHERE post_id = ? AND status = 'ready'", (text, text_markup, post_id))
            conn.commit()
            return cursor.rowcount == 1

    def set_urgent_media_pick(self, post_id: int, pick) -> bool:
        """Выбор медиа срочной (номера, None - все). Только у срочной на экране."""
        from utils.media_items import dump_pick
        with self.connect() as conn:
            cursor = conn.execute("UPDATE urgent_posts SET media_pick = ? WHERE post_id = ? AND status = 'ready'",
                                  (dump_pick(pick), post_id))
            conn.commit()
            return cursor.rowcount == 1

    QUEUE_TAKEN = "taken"            # срочную уже забрали или она истекла
    QUEUE_HELD = "held"              # пост уже опубликован, публикуется или стоит в отложенных

    def queue_urgent_slots(self, post_id: int, by: int, slots: List[Dict]):
        """«Опубликовать все» (1.1): срочная забирается (ready -> queued, только
        свежая) и получает свои слоты одной транзакцией - двойное нажатие и
        второй админ её второй раз не поставят, а остановка бота не оставит
        забранную срочную без слота. slots - channel_ids, scheduled_at,
        signature, folder_id, image_url, media_list. Текст, разметка и выбор
        медиа берутся из базы в этой же транзакции: правка админа, пришедшая
        до неё, уходит в канал, после - уже не принимается (срочная не 'ready').
        Слоты - отложенные админа (ORIGIN_ADMIN): план их не трогает, они видны
        в «Отложенных».
        Пост в слоте плана (ещё не отправлялся) - из слота плана он убирается
        (replace_scheduled_by_post), иначе ушёл бы дважды; пост опубликован,
        уходит или стоит в другом слоте - срочная не забирается.
        Возвращает номера слотов, QUEUE_TAKEN или QUEUE_HELD."""
        for attempt in range(2):
            outcome = self._queue_urgent_once(post_id, by, slots)
            if outcome != "plan":
                return outcome
            if attempt == 0:
                self.replace_scheduled_by_post(post_id)
        return self.QUEUE_HELD

    def _queue_urgent_once(self, post_id: int, by: int, slots: List[Dict]):
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("UPDATE urgent_posts SET status = 'queued', decided_by = ?, decided_at = ? "
                           "WHERE post_id = ? AND status = 'ready' AND news_at >= ?",
                           (by, clock.utc_now(), post_id, urgent_fresh_since()))
            if cursor.rowcount != 1:
                conn.rollback()
                return self.QUEUE_TAKEN
            held = cursor.execute(
                "SELECT origin = 'plan' AND status = 'pending' AND attempts = 0 FROM scheduled_posts "
                "WHERE post_id = ? AND " + _HELD, (post_id,)).fetchall()
            posted = cursor.execute("SELECT is_posted FROM posts WHERE id = ?", (post_id,)).fetchone()
            if (posted and posted[0]) or any(not plan for (plan,) in held):
                conn.rollback()
                return self.QUEUE_HELD
            if held:
                conn.rollback()
                return "plan"
            text, markup, pick, post_text, post_markup = cursor.execute(
                "SELECT u.text, u.text_markup, u.media_pick, p.text, p.text_markup FROM urgent_posts u "
                "JOIN posts p ON p.id = u.post_id WHERE u.post_id = ?", (post_id,)).fetchone()
            if not text:                     # не правили: текст поста со своей разметкой
                text, markup = post_text, post_markup
            ids = []
            for slot in slots:
                cursor.execute(
                    "INSERT INTO scheduled_posts (post_id, channel_ids, scheduled_at, text, image_url, signature, "
                    "folder_id, media_list, text_markup, origin, media_pick) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (post_id, json.dumps([str(c) for c in slot['channel_ids']]), slot['scheduled_at'],
                     text, slot.get('image_url'), slot.get('signature'), slot.get('folder_id'),
                     slot.get('media_list'), markup, ORIGIN_ADMIN, pick))
                ids.append(cursor.lastrowid)
            conn.commit()
        return ids

    def urgent_queue_end(self, folder_id: int, sent_since: datetime) -> Optional[datetime]:
        """Где кончается очередь «Опубликовать все» города: время последнего
        ждущего слота или отправки слота очереди после sent_since (None -
        очереди нет). Следующий заход встаёт за ней (1.1). Слоты очереди -
        слоты админа у срочных; «Опубликовать» по одной идёт слотом 'now'."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT MAX(CASE WHEN s.status = 'sent' THEN s.finished_at ELSE s.scheduled_at END) "
                "FROM scheduled_posts s JOIN urgent_posts u ON u.post_id = s.post_id "
                "WHERE s.folder_id = ? AND s.origin = ? AND ((s." + _HELD + " AND u.status = 'queued') "
                "OR (s.status = 'sent' AND u.status = 'published' AND s.finished_at >= ?))",
                (folder_id, ORIGIN_ADMIN, sent_since)).fetchone()
        return _as_dt(row[0]) if row and row[0] else None

    def cancel_post_slots(self, post_id: int, reason: str) -> int:
        """Убрать все ещё не отправлявшиеся слоты поста (его отвергли в одном из
        них: «Заменить», «Удалить слот») - иначе пост ушёл бы другим слотом
        (две подписи города, срочная из «Опубликовать все»). Сколько убрано."""
        with self.connect() as conn:
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM scheduled_posts WHERE post_id = ? AND status = 'pending' AND attempts = 0",
                (post_id,)).fetchall()]
        return sum(self.cancel_scheduled(sid, reason=reason) for sid in ids)

    @staticmethod
    def _settle_queued_urgent(cursor, post_id, status: str) -> None:
        """Срочная из очереди «Опубликовать все» живёт, пока у её поста есть
        ждущий или отправляющийся слот. Слотов не осталось, а пост не ушёл -
        срочная решена: status (skipped - слот удалили или в нём теперь другой
        пост, failed / missed - слот не ушёл). Зовётся той же транзакцией, что
        меняет слот."""
        if post_id is None:
            return
        cursor.execute(
            "UPDATE urgent_posts SET status = ?, decided_at = ? WHERE post_id = ? AND status = 'queued' "
            "AND NOT EXISTS (SELECT 1 FROM scheduled_posts WHERE post_id = ? AND status IN ('pending', 'sending')) "
            "AND NOT EXISTS (SELECT 1 FROM posts WHERE id = ? AND is_posted = 1)",
            (status, clock.utc_now(), post_id, post_id, post_id))

    def get_urgent(self, post_id: int) -> Optional[Dict]:
        """Срочная в любом состоянии (пост с полями срочной)."""
        rows = self._urgent_rows("u.post_id = ?", (post_id,), limit=1)
        return rows[0] if rows else None

    def new_urgent_between(self, since: datetime, upto: datetime) -> tuple:
        """(срочных, городов): появились на экране в (since, upto] и всё ещё
        ждут решения - для уведомления раз в час."""
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*), COUNT(DISTINCT u.folder_id) FROM urgent_posts u "
                f"WHERE u.status = 'ready' AND u.ready_at > ? AND u.ready_at <= ? AND u.news_at >= ? "
                f"AND {self._URGENT_SHOWN}",
                (since, upto, urgent_fresh_since())).fetchone()
        return row[0], row[1]

    def skip_urgent(self, post_id: int, by: int) -> bool:
        """"Далее": ready -> skipped. False - срочную уже публикуют,
        опубликовали или сняли: "Далее" со старого экрана её не трогает."""
        return self._urgent_move(post_id, ('ready',), 'skipped', decided_at=clock.utc_now(), decided_by=by)

    def claim_urgent(self, post_id: int) -> bool:
        """Срочная забирается на публикацию одной операцией: ready ->
        publishing. False - её уже публикуют, опубликовали или сняли: второй
        админ или запоздавшее нажатие не публикует её второй раз (23.10).
        Новость старше URGENT_MAX_AGE_HOURS не забирается, даже если обход
        ещё не снял её по сроку: экран мог висеть открытым."""
        return self._urgent_move(post_id, ('ready',), 'publishing', fresh=True)

    def release_urgent(self, post_id: int) -> None:
        """Публикация не удалась: publishing -> ready."""
        self._urgent_move(post_id, ('publishing',), 'ready')

    def set_urgent_published(self, post_id: int, by: Optional[int]) -> None:
        """publishing -> published. by - админ; None - без админа."""
        self._urgent_move(post_id, ('publishing',), 'published', decided_at=clock.utc_now(), decided_by=by)

    def resolve_urgent(self, post_id: int) -> None:
        with self.connect() as conn:
            self._resolve_urgent(conn.cursor(), post_id)
            conn.commit()

    _URGENT_DELIVERED = """EXISTS (SELECT 1 FROM posts p WHERE p.id = urgent_posts.post_id AND (p.is_posted = 1
        OR EXISTS (SELECT 1 FROM scheduled_posts s WHERE s.post_id = p.id AND s.origin = 'now'
                   AND s.status IN ('pending', 'sending'))))"""

    def _resolve_urgent(self, cursor, post_id: int = None) -> None:
        """Срочная в 'publishing' без того, кто её публикует (остановка бота,
        сбой обработчика): дошла хоть в один канал или её слот "сейчас" ещё
        доставляется - опубликована (доставка доведёт её сама), иначе - снова
        на экране. Иначе после перезапуска её можно было бы опубликовать
        второй раз, пока ждёт свой слот (ревью 23.10)."""
        where = "status = 'publishing'" + (" AND post_id = ?" if post_id is not None else "")
        cursor.execute(f"UPDATE urgent_posts SET status = CASE WHEN {self._URGENT_DELIVERED} "
                       f"THEN 'published' ELSE 'ready' END WHERE {where}",
                       (post_id,) if post_id is not None else ())

    def dismiss_duplicate_urgent(self, post_id: int) -> int:
        """Решение по одной срочной (публикация или "Далее") снимает её копии с
        тем же текстом в других городах: сеть городских порталов шлёт одну
        новость во все города (01.09). Только копия: тот же текст или тот же
        точный отпечаток (без регистра, знаков и эмодзи, 18.11.2026); похожие
        тексты разных городов не склеиваются (владелец 04.11 - можно слить не
        то; повторы внутри города отсеивает сбор). Возвращает число снятых."""
        with self.connect() as conn:
            cursor = conn.execute(
                f"UPDATE urgent_posts SET status = 'duplicate', decided_at = ? "
                f"WHERE status IN {_URGENT_ACTIVE_SQL} AND post_id <> ? AND ("
                f"post_id IN (SELECT id FROM posts WHERE text = (SELECT text FROM posts WHERE id = ?)) "
                f"OR post_id IN (SELECT post_id FROM post_prints WHERE exact IN "
                f"(SELECT exact FROM post_prints WHERE post_id = ?)))",
                (clock.utc_now(), post_id, post_id, post_id))
            conn.commit()
            return cursor.rowcount

    def urgent_status_counts(self) -> Dict[str, int]:
        """Сколько срочных сейчас в каждом незавершённом состоянии."""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT status, COUNT(*) FROM urgent_posts WHERE status IN {_URGENT_OPEN_SQL} "
                f"GROUP BY status").fetchall()
        return dict(rows)

    # --- общее ----------------------------------------------------------

    def _urgent_move(self, post_id: int, from_states: tuple, to_state: str, fresh: bool = False,
                     **fields) -> bool:
        """Переход срочной из одного из from_states в to_state одной операцией
        (с полями fields). fresh - только новость не старше
        URGENT_MAX_AGE_HOURS. False - срочная уже в другом состоянии."""
        sets = ", ".join(["status = ?"] + [f"{name} = ?" for name in fields])
        age = " AND news_at >= ?" if fresh else ""
        with self.connect() as conn:
            cursor = conn.execute(
                f"UPDATE urgent_posts SET {sets} WHERE post_id = ? "
                f"AND status IN ({','.join('?' * len(from_states))}){age}",
                (to_state, *fields.values(), post_id, *from_states, *([urgent_fresh_since()] if fresh else [])))
            conn.commit()
            return cursor.rowcount == 1

    def _urgent_rows(self, where: str, params, limit: int, order: str = "u.news_at DESC, u.post_id DESC") -> List[Dict]:
        """Посты с полями срочной: word, urgent_status, news_at (datetime),
        ready_at, media_tries, check_tries, urgent_text и urgent_text_markup
        (правка админа, None - текст поста), urgent_media_pick (выбор медиа,
        JSON, None - все); media_urls - список, media_raw - как в базе (по нему
        replace_post_media проверяет, что медиа не меняли)."""
        with self.connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT p.*, p.media_urls AS media_raw, u.word, u.status AS urgent_status, u.news_at, u.ready_at, "
                "u.media_tries, u.check_tries, u.text AS urgent_text, u.text_markup AS urgent_text_markup, "
                "u.media_pick AS urgent_media_pick "
                "FROM urgent_posts u JOIN posts p ON p.id = u.post_id "
                f"WHERE {where} ORDER BY {order} LIMIT ?", (*params, limit)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item['news_at'] = _as_dt(item['news_at'])
            if item.get('media_urls'):
                try:
                    item['media_urls'] = json.loads(item['media_urls'])
                except (json.JSONDecodeError, TypeError):
                    pass
            result.append(item)
        return result

    # ------------------------------------------------------------------
    # Стоп-слова
    # ------------------------------------------------------------------

    def get_stop_words(self) -> List[str]:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT word FROM stop_words ORDER BY word")
            rows = cursor.fetchall()
        return [r[0] for r in rows]

    def add_stop_word(self, word: str) -> bool:
        with self.connect() as conn:
            try:
                conn.execute("INSERT INTO stop_words (word) VALUES (?)", (word.lower().strip(),))
                conn.commit()
                return True
            except Exception:
                return False

    def remove_stop_word(self, word: str) -> bool:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM stop_words WHERE word = ?", (word.lower().strip(),))
            deleted = cursor.rowcount > 0
            # Посты, отвергнутые только из-за этого слова, снова могут прийти (#88)
            cursor.execute("DELETE FROM rejected_posts WHERE reason = ?", (f"stop_word:{word.lower().strip()}",))
            conn.commit()
        return deleted

    def post_has_stop_words(self, text: str) -> Optional[str]:
        if not text:
            return None
        words = self.get_stop_words()
        text_lower = text.lower()
        for word in words:
            if word in text_lower:
                return word
        return None

    def save_bot_message(self, key: str, chat_id: int, message_id: str):
        with self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO bot_messages (key, chat_id, message_id) VALUES (?, ?, ?)",
                (key, chat_id, message_id)
            )
            conn.commit()

    def get_bot_message(self, key: str) -> Optional[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT chat_id, message_id FROM bot_messages WHERE key=?", (key,))
            row = cursor.fetchone()
        return {'chat_id': row[0], 'message_id': row[1]} if row else None

    def delete_bot_message(self, key: str):
        with self.connect() as conn:
            conn.execute("DELETE FROM bot_messages WHERE key=?", (key,))
            conn.commit()

    # --- мониторинг владельца (#16) ---

    def note_owner_alerts(self, items: List[tuple]) -> None:
        """Сигналы (вид, время, подробность) - одной транзакцией: счётчик
        растёт, подробность - последняя."""
        if not items:
            return
        with self.connect() as conn:
            for kind, at, detail in items:
                conn.execute(
                    "INSERT INTO owner_alerts (kind, count, first_at, last_at, detail) VALUES (?, 1, ?, ?, ?) "
                    "ON CONFLICT(kind) DO UPDATE SET count = count + 1, last_at = excluded.last_at, "
                    "detail = COALESCE(excluded.detail, detail)", (kind, at, at, detail))
            conn.commit()

    def owner_alerts(self) -> Dict[str, Dict]:
        with self.connect() as conn:
            conn.row_factory = sqlite3.Row
            return {r["kind"]: {**dict(r), "first_at": _as_dt(r["first_at"]), "last_at": _as_dt(r["last_at"])}
                    for r in conn.execute("SELECT * FROM owner_alerts")}

    def reset_owner_alerts(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM owner_alerts")
            conn.commit()

    def get_monitor_state(self, key: str) -> Optional[str]:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM monitor_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_monitor_state(self, key: str, value: Optional[str]) -> None:
        with self.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO monitor_state (key, value) VALUES (?, ?)", (key, value))
            conn.commit()

    def plan_empty_folders(self, day_start, day_end) -> List[Dict]:
        """Города с автопилотом, у которых на сутки [day_start, day_end) нет ни
        одного ждущего слота плана (#16: «план на завтра пуст»)."""
        with self.connect() as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(
                "SELECT f.id, f.name FROM folders f JOIN autopilot_settings a ON a.folder_id = f.id "
                "WHERE a.is_enabled = 1 AND NOT EXISTS (SELECT 1 FROM scheduled_posts s WHERE s.folder_id = f.id "
                "AND s.origin = 'plan' AND s.status = 'pending' AND s.scheduled_at >= ? AND s.scheduled_at < ?) "
                "ORDER BY f.id", (day_start, day_end))]

    def bot_message_owners(self, prefix: str) -> List[int]:
        """Чьи сообщения с ключом prefix<число> хранятся (рабочие экраны админов)."""
        with self.connect() as conn:
            keys = [r[0] for r in conn.execute("SELECT key FROM bot_messages WHERE key LIKE ?", (prefix + "%",))]
        return [int(k[len(prefix):]) for k in keys if k[len(prefix):].lstrip("-").isdigit()]

    def save_admin_chat(self, user_id: int, chat_id: int):
        with self.connect() as conn:
            conn.execute("""
                INSERT INTO admin_chats (user_id, chat_id)
                VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id
            """, (user_id, chat_id))
            conn.commit()

    def get_admin_chat(self, user_id: int) -> Optional[int]:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT chat_id FROM admin_chats WHERE user_id=?", (user_id,))
            row = cursor.fetchone()
        return row[0] if row else None

    def get_autopilot_settings(self, folder_id: int) -> Optional[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM autopilot_settings WHERE folder_id = ?", (folder_id,)
            )
            row = cursor.fetchone()
        if not row:
            return None
        columns = [desc[0] for desc in cursor.description]
        result = dict(zip(columns, row))
        result['slots'] = json.loads(result['slots'])
        return result

    def save_autopilot_settings(self, folder_id: int, is_enabled: int = None,
                                 posts_per_day: int = None, slots: list = None,
                                 plan_time: str = None, report_time: str = None):
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id FROM autopilot_settings WHERE folder_id = ?", (folder_id,)
            )
            exists = cursor.fetchone()
            if not exists:
                cursor.execute(
                    "INSERT INTO autopilot_settings (folder_id) VALUES (?)", (folder_id,)
                )
                conn.commit()
            updates = []
            values = []
            if is_enabled is not None:
                updates.append("is_enabled = ?"); values.append(is_enabled)
            if posts_per_day is not None:
                updates.append("posts_per_day = ?"); values.append(posts_per_day)
            if slots is not None:
                updates.append("slots = ?"); values.append(json.dumps(slots))
            if plan_time is not None:
                updates.append("plan_time = ?"); values.append(plan_time)
            if report_time is not None:
                updates.append("report_time = ?"); values.append(report_time)
            if updates:
                values.append(folder_id)
                cursor.execute(
                    f"UPDATE autopilot_settings SET {', '.join(updates)} WHERE folder_id = ?",
                    values
                )
                conn.commit()

    def get_all_autopilot_settings(self) -> List[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM autopilot_settings WHERE is_enabled = 1")
            columns = [desc[0] for desc in cursor.description]
            rows = cursor.fetchall()
        result = []
        for row in rows:
            item = dict(zip(columns, row))
            item['slots'] = json.loads(item['slots'])
            result.append(item)
        return result

    def get_ai_pool_count(self, folder_id: int) -> int:
        """Сколько уже проверенных ИИ-фильтром и одобренных постов доступно для
        этого города прямо сейчас (свежие, не в плане, не отклонены) - размер
        готового пула, из которого мгновенно берут "Заменить"."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT COUNT(*) FROM posts
                WHERE folder_id = ? AND is_posted = 0
                  AND ai_model IS NOT NULL
                  AND (ai_reject_reason IS NULL OR ai_reject_reason = '')
                  AND """ + _FRESH + """
                  AND """ + _LONG_ENOUGH + """
                  AND id NOT IN (
                      SELECT post_id FROM scheduled_posts
                      WHERE """ + _HELD + """ AND post_id IS NOT NULL AND folder_id = ?
                  )
            """, (folder_id, _fresh_since(), folder_id))
            count = cursor.fetchone()[0]
        return count

    # Свежие посты города, которые ИИ-фильтр ещё не видел: кандидаты доливки пула.
    # Старше окна пула их проверять незачем - в пул они уже не попадут.
    _UNCLASSIFIED_WHERE = """
                WHERE folder_id = ? AND is_posted = 0
                  AND """ + _FRESH + """
                  AND ai_model IS NULL
                  AND text IS NOT NULL
                  AND """ + _LONG_ENOUGH + """
                  AND (ai_reject_reason IS NULL OR ai_reject_reason = '')
                  AND id NOT IN (
                      SELECT post_id FROM scheduled_posts
                      WHERE """ + _HELD + """ AND post_id IS NOT NULL
                  )"""

    def count_unclassified_posts_for_autopilot(self, folder_id: int) -> int:
        """Сколько постов города ждёт проверки ИИ - для строки [AI_POOL]."""
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM posts" + self._UNCLASSIFIED_WHERE,
                               (folder_id, _fresh_since())).fetchone()
        return row[0]

    def get_unclassified_posts_for_autopilot(self, folder_id: int, limit: int = 50) -> List[Dict]:
        """Посты, которые ИИ-фильтр ещё вообще не видел (ai_model IS NULL) -
        отдельно от get_posts_for_autopilot, чтобы фоновая доливка пула
        (ai_pool_worker) не тратила выборку на уже одобренные посты,
        которые и так уже учтены в get_ai_pool_count. Первыми - посты плана
        без вердикта, ближайший слот первым (#26: правка настроек сбросила
        вердикт, а без него пост плана не уйдёт), потом новые."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT p.* FROM posts p JOIN scheduled_posts s ON s.post_id = p.id "
                "WHERE s.folder_id = ? AND s.status = 'pending' AND s.origin = ? AND COALESCE(s.is_ad, 0) = 0 "
                "AND p.ai_model IS NULL AND p.is_posted = 0 AND p.text IS NOT NULL "
                "ORDER BY s.scheduled_at LIMIT ?", (folder_id, ORIGIN_PLAN, limit))
            columns = [desc[0] for desc in cursor.description]
            rows = cursor.fetchall()
            cursor.execute("SELECT * FROM posts" + self._UNCLASSIFIED_WHERE +
                           " ORDER BY COALESCE(published_at, parsed_at) DESC LIMIT ?",
                           (folder_id, _fresh_since(), limit))
            planned = {r[0] for r in rows}
            rows += [r for r in cursor.fetchall() if r[0] not in planned][:max(0, limit - len(rows))]
        result = []
        for row in rows:
            item = dict(zip(columns, row))
            if item.get('media_urls'):
                try:
                    item['media_urls'] = json.loads(item['media_urls'])
                except Exception:
                    pass
            result.append(item)
        return result

    def get_posts_for_autopilot(self, folder_id: int, limit: int = 50) -> List[Dict]:
        """Свежие непрочитанные посты для автопилота."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT * FROM posts
                WHERE folder_id = ? AND is_posted = 0
                  AND text IS NOT NULL
                  AND """ + _LONG_ENOUGH + """
                  AND (ai_reject_reason IS NULL OR ai_reject_reason = '')
                  AND id NOT IN (
                      SELECT post_id FROM scheduled_posts
                      WHERE """ + _HELD + """ AND post_id IS NOT NULL AND folder_id = ?
                  )
                ORDER BY parsed_at DESC
                LIMIT ?
            """, (folder_id, folder_id, limit))
            columns = [desc[0] for desc in cursor.description]
            rows = cursor.fetchall()
        result = []
        for row in rows:
            item = dict(zip(columns, row))
            if item.get('media_urls'):
                try:
                    item['media_urls'] = json.loads(item['media_urls'])
                except Exception:
                    pass
            result.append(item)
        return result

    def is_post_publishing_now(self, post_id: int) -> bool:
        """Пост уходит по кнопке прямо сейчас или ждёт повтора (слот 'now'),
        или стоит в очереди «Опубликовать все» (срочная 'queued', 1.1)."""
        with self.connect() as conn:
            row = conn.execute("SELECT 1 FROM scheduled_posts WHERE post_id = ? AND origin = 'now' AND "
                               + _HELD + " UNION ALL SELECT 1 FROM urgent_posts WHERE post_id = ? "
                               "AND status = 'queued' LIMIT 1", (post_id, post_id)).fetchone()
        return row is not None

    def is_post_scheduled(self, post_id: int) -> bool:
        """Пост держит слот: ждёт отправки или отправляется."""
        with self.connect() as conn:
            row = conn.execute("SELECT 1 FROM scheduled_posts WHERE post_id = ? AND " + _HELD + " LIMIT 1",
                               (post_id,)).fetchone()
        return row is not None

    def get_posts_for_replacement(self, folder_id: int, limit: int = 100,
                                  checked_only: bool = False) -> List[Dict]:
        """Кандидаты для "Заменить": свежие посты города (окно пула), сначала
        уже проверенные и одобренные, внутри - самые новые первыми. 13.10:
        раньше внутри был RANDOM() по всем непубликованным постам до 7 дней.
        checked_only - только одобренные ИИ (где проверить на лету нельзя)."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT * FROM posts
                WHERE folder_id = ?
                  AND is_posted = 0
                  AND text IS NOT NULL
                  AND """ + _LONG_ENOUGH + """
                  AND (ai_reject_reason IS NULL OR ai_reject_reason = '')
                  AND """ + _FRESH + """
                  AND (? = 0 OR ai_model IS NOT NULL)
                  AND id NOT IN (
                      SELECT post_id FROM scheduled_posts
                      WHERE """ + _HELD + """ AND post_id IS NOT NULL AND folder_id = ?
                  )
                ORDER BY (ai_model IS NULL) ASC, COALESCE(published_at, parsed_at) DESC
                LIMIT ?
            """, (folder_id, _fresh_since(), int(checked_only), folder_id, limit))
            columns = [desc[0] for desc in cursor.description]
            rows = cursor.fetchall()
        result = []
        for row in rows:
            item = dict(zip(columns, row))
            if item.get('media_urls'):
                try:
                    item['media_urls'] = json.loads(item['media_urls'])
                except Exception:
                    pass
            result.append(item)
        return result

    def swap_slot_post(self, scheduled_id: int, expected_post_id, post_id: int, text: str, image_url: str,
                       media_list, text_markup: str = None) -> bool:
        """"Заменить": другой пост в слоте, только если в слоте всё ещё
        expected_post_id и слот ждёт. Два админа, нажавшие "Заменить" на одном
        слоте, не удалят друг другу посты (23.10). False - слот изменили или он
        уже отправляется."""
        import json as _json
        with self.connect() as conn:
            # Выбор медиа - про медиа прошлого поста: у нового свои (1.1).
            cursor = conn.execute("""
                UPDATE scheduled_posts
                SET post_id = ?, text = ?, image_url = ?, media_list = ?, text_markup = ?, media_pick = NULL
                WHERE id = ? AND post_id IS ? AND status = 'pending' AND attempts = 0
            """, (post_id, text, image_url,
                  _json.dumps(media_list) if isinstance(media_list, list) else media_list,
                  text_markup, scheduled_id, expected_post_id))
            swapped = cursor.rowcount == 1
            if swapped and expected_post_id != post_id:
                self._settle_queued_urgent(cursor, expected_post_id, 'skipped')
            conn.commit()
            return swapped

    def update_scheduled_post(self, scheduled_id: int, post_id: int,
                               text: str, image_url: str, media_list, text_markup: str = None,
                               media_pick: str = None):
        """Другой пост в слоте плана: текст и его разметка (#92) - вместе, выбор
        медиа (1.1) - тоже: у другого поста свои медиа, по умолчанию все.
        Состояние не проверяется: зовут "Заменить" (после проверки, что слот
        ждёт) и замена битого фото при отправке (#112, слот в sending)."""
        import json as _json
        with self.connect() as conn:
            cursor = conn.cursor()
            old = cursor.execute("SELECT post_id FROM scheduled_posts WHERE id = ?", (scheduled_id,)).fetchone()
            cursor.execute("""
                UPDATE scheduled_posts
                SET post_id = ?, text = ?, image_url = ?, media_list = ?, text_markup = ?, media_pick = ?
                WHERE id = ?
            """, (
                post_id,
                text,
                image_url,
                _json.dumps(media_list) if isinstance(media_list, list) else media_list,
                text_markup,
                media_pick,
                scheduled_id
            ))
            if old and old[0] != post_id:
                self._settle_queued_urgent(cursor, old[0], 'skipped')
            conn.commit()

    @staticmethod
    def _msk_day(target_date: Optional[str]) -> tuple:
        """Московская дата 'YYYY-MM-DD' (по умолчанию сегодня) -> границы
        [начало, конец) в UTC для условия datetime(scheduled_at) >= ? AND < ?."""
        day = date.fromisoformat(target_date) if target_date else clock.msk_today()
        return clock.msk_day_bounds_utc(day)

    def get_scheduled_slots_today(self, folder_id: int, target_date: str = None) -> List[str]:
        """Занятые слоты (МСК) города на дату (по умолчанию сегодня). Занят любой
        слот плана этого дня, в каком бы состоянии он ни был: отправленный,
        убранный админом, пропущенный (#81, 22.10). Раньше считались только
        ждущие, и после перезапуска днём план заполнял снова и отправленные, и
        удалённые админом слоты."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT scheduled_at FROM scheduled_posts
                WHERE folder_id = ? AND """ + _TIMED + """
                AND datetime(scheduled_at) >= ? AND datetime(scheduled_at) < ?
            """, (folder_id, *self._msk_day(target_date)))
            rows = cursor.fetchall()
        slots = []
        for row in rows:
            try:
                dt_utc = datetime.strptime(row[0][:16], "%Y-%m-%d %H:%M")
                slots.append(clock.to_msk(dt_utc).strftime("%H:%M"))
            except Exception:
                pass
        return slots

    def get_scheduled_times_today(self, folder_id: int, target_date: str = None) -> list:
        """Полные datetime UTC занятых слотов плана города на дату (как
        get_scheduled_slots_today: любое состояние)."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT scheduled_at FROM scheduled_posts
                WHERE folder_id = ? AND """ + _TIMED + """
                AND datetime(scheduled_at) >= ? AND datetime(scheduled_at) < ?
            """, (folder_id, *self._msk_day(target_date)))
            rows = cursor.fetchall()
        result = []
        for row in rows:
            if not row[0]:
                continue
            try:
                dt = datetime.strptime(row[0][:16], "%Y-%m-%d %H:%M")
                result.append(dt)
            except Exception:
                pass
        return result

    def vacuum(self):
        """Сжимает БД — освобождает место на диске после удалений."""
        with self.connect() as conn:
            conn.execute("VACUUM")

    def get_posts_by_source_count(self, folder_id: int) -> Dict[str, int]:
        """Возвращает количество новых постов по источникам для папки"""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT COALESCE(source, 'unknown') as src, COUNT(*) as cnt 
                FROM posts 
                WHERE folder_id = ? AND is_posted = 0
                GROUP BY source
            """, (folder_id,))
            result = {row[0]: row[1] for row in cursor.fetchall()}
        return result

    # ==================== ПАПКИ (ГОРОДА) ====================
    def add_folder(self, name: str) -> int:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("INSERT INTO folders (name) VALUES (?)", (name,))
            folder_id = cursor.lastrowid
            conn.commit()
        return folder_id

    def get_folders(self) -> List[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            # Порядок кнопок городов во всех списках бота (handlers/_kb.city_kb)
            cursor.execute("SELECT * FROM folders ORDER BY position IS NULL, position, id")
            columns = [desc[0] for desc in cursor.description]
            folders = [dict(zip(columns, row)) for row in cursor.fetchall()]
        return folders

    def get_folder_by_id(self, folder_id: int) -> Optional[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM folders WHERE id = ?", (folder_id,))
            row = cursor.fetchone()
            if row:
                columns = [desc[0] for desc in cursor.description]
                folder = dict(zip(columns, row))
            else:
                folder = None
        return folder

    def update_folder_name(self, folder_id: int, new_name: str):
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE folders SET name = ? WHERE id = ?", (new_name, folder_id))
            conn.commit()

    def delete_folder(self, folder_id: int):
        with self.connect() as conn:
            cursor = conn.cursor()
            rows = cursor.execute("DELETE FROM posts WHERE folder_id = ? RETURNING id, folder_id",
                                  (folder_id,)).fetchall()
            deleted_lines = _mark_deleted(cursor, rows, "folder_deleted")
            cursor.execute("DELETE FROM sources WHERE folder_id = ?", (folder_id,))
            cursor.execute("DELETE FROM autopilot_settings WHERE folder_id = ?", (folder_id,))
            cursor.execute("DELETE FROM autopilot_summary_messages WHERE folder_id = ?", (folder_id,))
            cursor.execute("DELETE FROM publish_channels WHERE folder_id = ?", (folder_id,))
            cursor.execute("DELETE FROM scheduled_posts WHERE folder_id = ?", (folder_id,))
            cursor.execute("DELETE FROM urgent_cities WHERE folder_id = ?", (folder_id,))
            cursor.execute("DELETE FROM folder_ai_settings WHERE folder_id = ?", (folder_id,))
            cursor.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
            conn.commit()
        for line in deleted_lines:
            log.info(line)

    # ==================== ИИ-ФИЛЬТР (#26) ====================
    # Настройки фильтра по городам. Регион - то, что модель знает о месте
    # (название в промпте), его слова и фразы-исключения; несколько городов
    # могут ссылаться на один регион (Ростов и Ростов-на-Дону): слово,
    # добавленное региону, работает во всех его городах. Город - режим
    # (utils/filter_settings.MODES), регион, название для модели. Нет строки -
    # фильтр выключен. Меняет владелец (handlers/ai_filter.py), каждая правка -
    # строка ai_settings_log. Читается один раз на операцию (проверка поста,
    # сборка плана, обход срочных): кеша нет, таблицы маленькие.

    def ai_settings(self, folder_id: int):
        """FilterSettings города или None - фильтр выключен."""
        if folder_id is None:
            return None
        with self.connect() as conn:
            return read_ai_settings(conn, [folder_id]).get(folder_id)

    def save_ai_verdict(self, post_id: int, settings, result: dict) -> bool:
        """Вердикт модели - в пост (ai_model, причина отказа, что ответила
        модель - ai_model_says), одной
        операцией и только если (1) пост ещё не проверен - иначе его тем
        временем проверил другой путь (доливка, "Заменить", срочные), и его
        вердикт главный; (2) настройки города не менялись с тех пор, как их
        прочитали (settings.version): вердикт по старому промпту или старым
        словам не нужен - пост проверится заново. False - не записано."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = read_ai_settings(conn, [settings.folder_id]).get(settings.folder_id)
            if current is None or current.version != settings.version:
                conn.rollback()
                return False
            rejected = not result['passed']
            cursor = conn.execute(
                "UPDATE posts SET ai_model = ?, ai_reject_reason = ?, ai_model_says = ? "
                "WHERE id = ? AND ai_model IS NULL",
                (result['model'], result['reason'] if rejected else None, ",".join(result['says']), post_id))
            conn.commit()
            return cursor.rowcount == 1

    def ai_filtered_folders(self) -> set:
        """Города, где фильтр включён (в любом режиме, кроме выключенного)."""
        from utils.filter_settings import MODE_OFF
        with self.connect() as conn:
            return {r[0] for r in conn.execute("SELECT folder_id FROM folder_ai_settings WHERE mode <> ?",
                                               (MODE_OFF,))}

    def is_ai_filtered(self, folder_id) -> bool:
        return folder_id is not None and folder_id in self.ai_filtered_folders()

    def ai_city(self, folder_id: int) -> Dict:
        """Настройка города для экрана: mode, region_id, city, version."""
        from utils.filter_settings import MODE_OFF
        with self.connect() as conn:
            return self._ai_city(conn, folder_id, MODE_OFF)

    @staticmethod
    def _ai_city(conn, folder_id: int, mode_off: str) -> Dict:
        row = conn.execute("SELECT mode, region_id, city, version FROM folder_ai_settings WHERE folder_id = ?",
                           (folder_id,)).fetchone()
        if row is None:
            return {"mode": mode_off, "region_id": None, "city": "", "version": 0}
        return {"mode": row[0], "region_id": row[1], "city": row[2] or "", "version": row[3]}

    def set_ai_city(self, folder_id: int, by: int, **changes) -> tuple:
        """Меняет режим, регион или название города (changes: mode, region_id,
        city). Возвращает (как было, сколько вердиктов сброшено).

        Одной транзакцией с правкой - и это главное - сбрасываются вердикты
        модели всех неотправленных постов города, если поменялся вопрос к
        модели: режим, а в режиме "регион" - регион или название (у "только
        реклама" они в промпт не входят). Посты плана тоже: правило при
        отправке (scheduler/delivery) не пустит в канал пост без вердикта.
        Не трогаются только посты, которые прямо сейчас отправляются. Номер
        правки (version) растёт всегда: вердикт, который модель считала по
        старым настройкам, не запишется (save_ai_verdict).

        Сочетание проверяет база: у режима "регион" должны быть регион и
        название (CHECK) - иначе ValueError, ничего не записано. TypeError -
        вызов с чужим полем."""
        from utils.filter_settings import MODE_OFF, MODE_REGION
        allowed = {"mode", "region_id", "city"}
        if not changes or set(changes) - allowed:
            raise TypeError(f"нечего менять или чужое поле: {sorted(changes)}")
        now = clock.utc_now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = self._ai_city(conn, folder_id, MODE_OFF)
            new = {k: old[k] for k in allowed} | changes
            try:
                conn.execute(
                    "INSERT INTO folder_ai_settings (folder_id, mode, region_id, city, version, updated_at, updated_by) "
                    "VALUES (?, ?, ?, ?, 1, ?, ?) ON CONFLICT(folder_id) DO UPDATE SET mode = excluded.mode, "
                    "region_id = excluded.region_id, city = excluded.city, version = version + 1, "
                    "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
                    (folder_id, new["mode"], new["region_id"], new["city"], now, by))
            except sqlite3.IntegrityError as e:
                conn.rollback()
                raise ValueError(f"город {folder_id}: {new} не годится ({e})") from None
            question_changed = new["mode"] != old["mode"] or (
                new["mode"] == MODE_REGION and (new["region_id"], new["city"]) != (old["region_id"], old["city"]))
            reset = 0
            if question_changed:
                ids = [r[0] for r in conn.execute(
                    "UPDATE posts SET ai_model = NULL, ai_reject_reason = NULL, ai_model_says = NULL "
                    "WHERE folder_id = ? AND ai_model IS NOT NULL AND " + self._AI_UNSENT + " RETURNING id",
                    (folder_id,)).fetchall()]
                reset = len(ids)
                self._urgent_recheck(conn, ids)
            self._ai_log(conn, now, by, f"city:{folder_id}", "set",
                         json.dumps({k: old[k] for k in changes}, ensure_ascii=False),
                         json.dumps(changes | ({"reset": reset} if reset else {}), ensure_ascii=False))
            conn.commit()
        return {k: old[k] for k in ("mode", "region_id", "city")}, reset

    def ai_regions(self) -> List[Dict]:
        """Регионы по названию: id, name, folders - города, которые на него ссылаются."""
        with self.connect() as conn:
            regions = conn.execute("SELECT id, name FROM ai_regions ORDER BY name").fetchall()
            links = conn.execute("SELECT region_id, folder_id FROM folder_ai_settings "
                                 "WHERE region_id IS NOT NULL ORDER BY folder_id").fetchall()
        return [{"id": rid, "name": name, "folders": [f for r, f in links if r == rid]} for rid, name in regions]

    def ai_region(self, region_id: int) -> Optional[Dict]:
        """Регион для экрана: name, note, markers, excludes, folders, version."""
        with self.connect() as conn:
            row = conn.execute("SELECT name, note, version FROM ai_regions WHERE id = ?", (region_id,)).fetchone()
            if row is None:
                return None
            words = conn.execute("SELECT kind, word FROM ai_region_words WHERE region_id = ? ORDER BY word",
                                 (region_id,)).fetchall()
            folders = [r[0] for r in conn.execute(
                "SELECT folder_id FROM folder_ai_settings WHERE region_id = ? ORDER BY folder_id", (region_id,))]
        return {"id": region_id, "name": row[0], "note": row[1], "version": row[2], "folders": folders,
                "markers": [w for k, w in words if k == AI_MARKER],
                "excludes": [w for k, w in words if k == AI_EXCLUDE]}

    def add_ai_region(self, name: str, by: int) -> int:
        """Новый регион без слов. ValueError - такой уже есть."""
        now = clock.utc_now()
        with self.connect() as conn:
            try:
                cursor = conn.execute("INSERT INTO ai_regions (name, updated_at, updated_by) VALUES (?, ?, ?)",
                                      (name, now, by))
            except sqlite3.IntegrityError:
                raise ValueError(f"регион «{name}» уже есть") from None
            self._ai_log(conn, now, by, f"region:{cursor.lastrowid}", "add", None, name)
            conn.commit()
            return cursor.lastrowid

    def set_ai_region_words(self, region_id: int, kind: str, words: List[str], present: bool, by: int,
                            version: int = None) -> Optional[Dict]:
        """Добавляет (present=True) или убирает слова региона (kind AI_MARKER)
        или исключения (AI_EXCLUDE) и пересчитывает вердикты неотправленных
        постов его городов в режиме "регион". Слова уже нормализованы и
        проверены (utils/filter_settings). version - номер правки региона,
        который видел владелец: изменился (или настройки его городов
        поменялись во время пересчёта) - ничего не записано, None.

        Пересчёт - без модели: её ответ о посте хранится (ai_model_says), что
        меняет правка - utils/filter_settings.review_verdict. Слово добавили -
        отказ "чужой регион" снимается, если слово теперь находится; убрали
        (или добавили исключение) - одобрение, которое держалось только на
        слове, становится отказом, пост плана в канал не уйдёт (правило при
        отправке). Одобренные до #26 (ответ модели не известен), которые
        держались на слове, - на перепроверку моделью. Срочные этих постов
        возвращаются на проверку (_urgent_recheck).

        Долгая часть (поиск слов по постам недели - секунды на большом
        регионе) идёт без блокировки базы; под блокировкой - короткая запись,
        и посты, вердикт которых поменялся за это время, пересчитываются там
        же. Вызывать не из цикла событий (экран - через executor).

        Возвращает {"changed": [слова], "lifted": n, "revoked": n,
        "recheck": n}."""
        from dataclasses import replace

        from utils.filter_settings import LIFT, MODE_REGION, RECHECK, REVOKE, review_verdict, says_from
        if kind not in (AI_MARKER, AI_EXCLUDE):
            raise ValueError(f"неизвестный вид слова: {kind!r}")
        words = list(dict.fromkeys(words))
        result = {"changed": [], "lifted": 0, "revoked": 0, "recheck": 0}

        def state(conn):
            row = conn.execute("SELECT version FROM ai_regions WHERE id = ?", (region_id,)).fetchone()
            folders = [r[0] for r in conn.execute(
                "SELECT folder_id FROM folder_ai_settings WHERE region_id = ? AND mode = ? ORDER BY folder_id",
                (region_id, MODE_REGION))]
            return (row[0] if row else None), read_ai_settings(conn, folders)

        def verdicts(conn, folders) -> dict:
            """{пост: (город, причина отказа, ответ модели)} - проверенные неотправленные."""
            if not folders:
                return {}
            return {r[0]: r[1:] for r in conn.execute(
                "SELECT id, folder_id, ai_reject_reason, ai_model_says FROM posts WHERE folder_id IN "
                f"({','.join('?' * len(folders))}) AND ai_model IS NOT NULL AND " + self._AI_UNSENT, folders)}

        def decide_all(conn, rows: dict, before: dict, after: dict) -> dict:
            texts = {}
            for part in _chunks(list(rows)):
                texts.update(conn.execute(f"SELECT id, text FROM posts WHERE id IN ({','.join('?' * len(part))})",
                                          part).fetchall())
            actions = {}
            for post_id, (folder_id, reason, says) in rows.items():
                action = review_verdict(texts.get(post_id) or "", bool(reason), None if says is None
                                        else says_from(says), before[folder_id], after[folder_id])
                if action:
                    actions[post_id] = action
            return actions

        # 1. Без блокировки: что изменится и что это делает с вердиктами.
        with self.connect() as conn:
            seen, before = state(conn)
            if seen is None or (version is not None and seen != version):
                return None
            have = {r[0] for r in conn.execute("SELECT word FROM ai_region_words WHERE region_id = ? AND kind = ?",
                                               (region_id, kind))}
            changed = [w for w in words if (w in have) != present]
            if not changed:
                return result
            new_words = (have | set(changed)) if present else (have - set(changed))
            field = "markers" if kind == AI_MARKER else "excludes"
            after = {f: replace(st, **{field: tuple(sorted(new_words))}) for f, st in before.items()}
            rows = verdicts(conn, list(before))
            actions = decide_all(conn, rows, before, after)

        # 2. Короткая запись под блокировкой.
        now = clock.utc_now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            seen_now, before_now = state(conn)
            if seen_now != seen or before_now.keys() != before.keys() or any(
                    before_now[f].version != before[f].version for f in before):
                conn.rollback()
                return None
            for word in changed:
                if present:
                    conn.execute("INSERT INTO ai_region_words (region_id, kind, word) VALUES (?, ?, ?)",
                                 (region_id, kind, word))
                else:
                    conn.execute("DELETE FROM ai_region_words WHERE region_id = ? AND kind = ? AND word = ?",
                                 (region_id, kind, word))
                self._ai_log(conn, now, by, f"region:{region_id}", ("add_" if present else "remove_") + kind,
                             None if present else word, word if present else None)
            conn.execute("UPDATE ai_regions SET version = version + 1, updated_at = ?, updated_by = ? WHERE id = ?",
                         (now, by, region_id))
            rows_now = verdicts(conn, list(before))
            moved = {pid: row for pid, row in rows_now.items() if rows.get(pid) != row}
            actions = {pid: a for pid, a in actions.items() if pid in rows_now and pid not in moved}
            actions.update(decide_all(conn, moved, before, after))       # проверенные за время пересчёта
            for action, sql in ((LIFT, "UPDATE posts SET ai_reject_reason = NULL WHERE id IN ({})"),
                                (REVOKE, "UPDATE posts SET ai_reject_reason = ? WHERE id IN ({})"),
                                (RECHECK, "UPDATE posts SET ai_model = NULL WHERE id IN ({})")):
                ids = [pid for pid, a in actions.items() if a == action]
                for part in _chunks(ids):
                    args = ([f"чужой регион: модель - чужой, слова своего региона в тексте больше нет "
                             f"(правка слов {now:%d.%m %H:%M} UTC)"] if action == REVOKE else []) + part
                    conn.execute(sql.format(",".join("?" * len(part))), args)
                result[{LIFT: "lifted", REVOKE: "revoked", RECHECK: "recheck"}[action]] = len(ids)
            self._urgent_recheck(conn, list(actions))
            conn.commit()
        result["changed"] = changed
        if actions:
            log.info(f"[AI_SETTINGS] регион {region_id}: пересчёт вердиктов городов {sorted(before)}: снят отказ "
                     f"{result['lifted']}, отказ {result['revoked']}, на перепроверку {result['recheck']}")
        return result

    @staticmethod
    def _urgent_recheck(conn, post_ids: List[int]) -> None:
        """Вердикт поста поменялся из-за правки настроек фильтра: его срочная,
        если ещё ждёт (или отклонена фильтром), - снова на проверку. Обход
        срочных (scheduler/urgent) решит по новому вердикту поста, а сброшенный
        спросит у модели."""
        for part in _chunks(list(post_ids)):
            conn.execute(
                "UPDATE urgent_posts SET status = 'check', check_tries = 0, retry_at = NULL, ready_at = NULL, "
                "decided_at = NULL, note = 'ИИ-фильтр: настройки изменились' "
                f"WHERE status IN ('media', 'ready', 'rejected') AND post_id IN ({','.join('?' * len(part))})", part)

    def ai_word_regions(self, word: str, kind: str = None) -> List[int]:
        """В каких регионах уже есть это слово."""
        kind = kind or AI_MARKER
        with self.connect() as conn:
            return [r[0] for r in conn.execute(
                "SELECT region_id FROM ai_region_words WHERE word = ? AND kind = ?", (word, kind))]

    def ai_settings_log(self, limit: int = 20) -> List[Dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT at, by_user, target, action, old, new FROM ai_settings_log "
                                "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(zip(("at", "by", "target", "action", "old", "new"), r)) for r in rows]

    def _ai_log(self, conn, at, by, target: str, action: str, old, new) -> None:
        conn.execute("INSERT INTO ai_settings_log (at, by_user, target, action, old, new) VALUES (?, ?, ?, ?, ?, ?)",
                     (at, by, target, action, old, new))

    # Посты, чей вердикт пересматривается после правки настроек (set_ai_city,
    # set_ai_region_words): не опубликованы и не отправляются прямо сейчас.
    # Окна пула нет: пост плана или старый пост, которого нет в пуле, тоже
    # может уйти в канал (сборка плана берёт и их).
    _AI_UNSENT = ("is_posted = 0 AND id NOT IN (SELECT post_id FROM scheduled_posts "
                  "WHERE status = 'sending' AND post_id IS NOT NULL)")

    def ai_posts_for_measure(self, days: int) -> List[Dict]:
        """Посты за days дней (id, folder_id, text) городов, где фильтр
        проверяет регион, - для замера нового слова: где оно сработало бы.
        Посты других городов слово региона не трогает."""
        from utils.filter_settings import MODE_REGION
        since = clock.utc_now() - timedelta(days=days)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, folder_id, text FROM posts WHERE parsed_at >= ? AND text IS NOT NULL AND folder_id IN "
                "(SELECT folder_id FROM folder_ai_settings WHERE mode = ?)", (since, MODE_REGION)).fetchall()
        return [{"id": r[0], "folder_id": r[1], "text": r[2]} for r in rows]

    # ==================== ИСТОЧНИКИ ====================
    def add_source(self, folder_id: int, source_type: str, value: str, name: str = None) -> int:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO sources (folder_id, type, value, name)
                VALUES (?, ?, ?, ?)
            ''', (folder_id, source_type, value, name or value))
            source_id = cursor.lastrowid
            conn.commit()
        return source_id

    def get_sources_by_folder(self, folder_id: int, active_only: bool = True) -> List[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            query = "SELECT * FROM sources WHERE folder_id = ?"
            params = [folder_id]
            if active_only:
                query += " AND is_active = 1"
            query += " ORDER BY id"          # по времени добавления: номера в списке источников (08.11)
            cursor.execute(query, params)
            columns = [desc[0] for desc in cursor.description]
            sources = [dict(zip(columns, row)) for row in cursor.fetchall()]
        return sources

    def get_all_active_sources(self) -> List[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM sources WHERE is_active = 1")
            columns = [desc[0] for desc in cursor.description]
            sources = [dict(zip(columns, row)) for row in cursor.fetchall()]
        return sources

    def sources_to_read(self, source_type: str, per_city: int) -> List[Dict]:
        """Очередь чтения на цикл (#23, часть 2; 17.11): в каждом городе не больше
        per_city включённых источников типа - те, кого площадка дольше всех не
        видела (новые - первыми, при равенстве - по порядку добавления).
        Города чередуются: первый каждого, второй каждого и т.д. Не дочитанный
        за цикл остаётся старым и идёт первым в следующем; добавление и
        удаление очередь не сбивают."""
        with self.connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("""
                SELECT * FROM (
                    SELECT s.*, ROW_NUMBER() OVER (
                        PARTITION BY folder_id
                        ORDER BY last_read_at IS NOT NULL, last_read_at, id) AS queue_place
                    FROM sources s WHERE is_active = 1 AND type = ?)
                WHERE queue_place <= ? ORDER BY queue_place, folder_id
            """, (source_type, per_city)).fetchall()
        return [dict(r) for r in rows]

    def mark_source_read(self, source_id: int) -> None:
        """Площадка ответила про источник (посты, пусто или отказ): в очереди
        города он уходит в конец."""
        with self.connect() as conn:
            conn.execute("UPDATE sources SET last_read_at = ? WHERE id = ?", (clock.utc_now(), source_id))
            conn.commit()

    def get_source(self, source_id: int) -> Optional[Dict]:
        """Источник по номеру, в том числе отключённый."""
        with self.connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        return dict(row) if row else None

    def get_disabled_sources(self, folder_id: int) -> List[Dict]:
        """Выключенные источники города: в общем списке их нет, номера включённых
        от них не зависят."""
        with self.connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM sources WHERE folder_id = ? AND is_active = 0 ORDER BY id",
                                (folder_id,)).fetchall()
        return [dict(r) for r in rows]

    def delete_source(self, source_id: int):
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM sources WHERE id = ?", (source_id,))
            conn.commit()

    def source_refused(self, source_id: int, reason: str, days: int) -> tuple:
        """Площадка отказала по источнику (VK 15, 100). Считаются дни с отказом,
        а не отказы: разовый сбой площадки в один день не выключает источник
        (17.11: 09.11 VK за 18 минут отказал по трём открытым группам). На
        days-й день - выключен с причиной. Возвращает (дней с отказом, выключен ли)."""
        today = clock.utc_now().date().isoformat()
        with self.connect() as conn:
            conn.execute("""UPDATE sources SET error_count = COALESCE(error_count, 0) + 1, last_error_on = ?
                            WHERE id = ? AND COALESCE(last_error_on, '') <> ?""", (today, source_id, today))
            row = conn.execute("SELECT COALESCE(error_count, 0), is_active FROM sources WHERE id = ?",
                               (source_id,)).fetchone()
            if not row:
                return 0, False
            disabled = row[0] >= days and row[1] == 1
            if disabled:
                conn.execute("UPDATE sources SET is_active = 0, disabled_at = ?, disabled_reason = ? WHERE id = ?",
                             (clock.utc_now(), reason, source_id))
            conn.commit()
        return row[0], disabled

    def source_answered(self, source_id: int) -> None:
        """Источник прочитан без отказа: дни с отказом обнуляются."""
        with self.connect() as conn:
            conn.execute("UPDATE sources SET error_count = 0, last_error_on = NULL "
                         "WHERE id = ? AND (error_count <> 0 OR last_error_on IS NOT NULL)", (source_id,))
            conn.commit()

    def enable_source(self, source_id: int) -> bool:
        """Включить выключенный источник (кнопка админа): счёт отказов с нуля,
        в очереди города - первым. False - его нет или он уже включён."""
        with self.connect() as conn:
            changed = conn.execute("""UPDATE sources SET is_active = 1, error_count = 0, last_error_on = NULL,
                                      disabled_at = NULL, disabled_reason = NULL, last_read_at = NULL
                                      WHERE id = ? AND is_active = 0""", (source_id,)).rowcount
            conn.commit()
        return changed == 1

    def increment_source_error(self, source_id: int, max_errors: int = 5):
        """RSS (сбор выключен с 14.08): ошибка ленты; после max_errors подряд -
        выключена с причиной."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE sources SET error_count = error_count + 1 WHERE id = ?", (source_id,))
            cursor.execute("SELECT error_count, value FROM sources WHERE id = ?", (source_id,))
            row = cursor.fetchone()
            if row and row[0] >= max_errors:
                cursor.execute("UPDATE sources SET is_active = 0, disabled_at = ?, disabled_reason = ? WHERE id = ?",
                               (clock.utc_now(), f"RSS: {row[0]} ошибок подряд", source_id))
                logging.getLogger(__name__).warning(
                    f"[RSS] Источник {row[1]} деактивирован после {row[0]} ошибок"
                )
            conn.commit()

    def reset_source_errors(self, source_id: int):
        """Сбрасывает счётчик ошибок при успешном парсинге."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE sources SET error_count = 0 WHERE id = ?", (source_id,))
            conn.commit()

    def get_rss_sources_count(self, folder_id: int) -> int:
        """Возвращает количество активных RSS источников для города."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM sources WHERE folder_id = ? AND type = 'rss' AND is_active = 1",
                (folder_id,)
            )
            count = cursor.fetchone()[0]
        return count

    # ==================== КАНАЛЫ ПУБЛИКАЦИИ ====================
    def add_publish_channel(self, folder_id: int, channel_id: str, channel_name: str = None,
                            channel_username: str = None, signature: str = None) -> int:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO publish_channels (folder_id, channel_id, channel_name, channel_username, signature)
                VALUES (?, ?, ?, ?, ?)
            ''', (folder_id, channel_id, channel_name, channel_username, signature))
            channel_db_id = cursor.lastrowid
            conn.commit()
        return channel_db_id

    def get_publish_channels_by_folder(self, folder_id: int, active_only: bool = True) -> List[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            query = "SELECT * FROM publish_channels WHERE folder_id = ?"
            params = [folder_id]
            if active_only:
                query += " AND is_active = 1"
            cursor.execute(query, params)
            columns = [desc[0] for desc in cursor.description]
            channels = [dict(zip(columns, row)) for row in cursor.fetchall()]
        return channels

    def delete_publish_channel(self, channel_db_id: int):
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM publish_channels WHERE id = ?", (channel_db_id,))
            conn.commit()

    def update_publish_channel_signature(self, channel_db_id: int, signature: str):
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE publish_channels SET signature = ? WHERE id = ?", (signature, channel_db_id))
            conn.commit()

    def get_publish_channel_signature(self, channel_id: str) -> Optional[str]:
        """Возвращает подпись канала публикации по его channel_id (Telegram chat id)"""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT signature FROM publish_channels WHERE channel_id = ?", (channel_id,))
            row = cursor.fetchone()
        return row[0] if row else None

    def get_publish_channel_by_channel_id(self, channel_id: str) -> Optional[Dict]:
        """Возвращает полную информацию о канале публикации по его channel_id"""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM publish_channels WHERE channel_id = ?", (channel_id,))
            row = cursor.fetchone()
            if row:
                columns = [desc[0] for desc in cursor.description]
                channel = dict(zip(columns, row))
            else:
                channel = None
        return channel

    # ==================== ОТЛОЖЕННЫЕ ПОСТЫ (слоты) ====================
    def add_scheduled_post(self, post_id: int, channel_ids: List[str],
                           scheduled_at: datetime, text: str = None,
                           image_url: str = None, video_url: str = None,
                           signature: str = None, is_ad: int = 0,
                           folder_id: int = None, media_list: str = None,
                           text_markup: str = None, origin: str = ORIGIN_PLAN, media_pick=None) -> int:
        """text - простой текст, text_markup - разметка MAX к нему (JSON) или
        None; HTML собирается при отправке (utils/message_text.py, #92).
        origin - см. ORIGIN_PLAN / ORIGIN_NOW. media_pick - выбор медиа админом
        (номера, None - все; utils/media_items.load_pick)."""
        from utils.media_items import dump_pick, load_pick
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO scheduled_posts
                (post_id, channel_ids, scheduled_at, text, image_url, video_url, signature, is_ad, folder_id,
                 media_list, text_markup, origin, media_pick)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (post_id, json.dumps(channel_ids), scheduled_at, text, image_url, video_url, signature, is_ad,
                  folder_id, media_list, text_markup, origin, dump_pick(load_pick(media_pick))))
            scheduled_id = cursor.lastrowid
            conn.commit()
        return scheduled_id

    @staticmethod
    def _slot_rows(cursor) -> List[Dict]:
        columns = [desc[0] for desc in cursor.description]
        slots = []
        for row in cursor.fetchall():
            slot = dict(zip(columns, row))
            slot['channel_ids'] = json.loads(slot['channel_ids'])
            for key in ('sent_channels', 'unknown_channels'):
                if key in slot:
                    slot[key] = json.loads(slot[key] or '[]')
            slots.append(slot)
        return slots

    def get_due_slots(self, now: datetime) -> List[Dict]:
        """Слоты, которым пора уходить: время наступило, повтор (next_try_at) тоже."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT * FROM scheduled_posts
                WHERE status = 'pending' AND scheduled_at <= ?
                  AND (next_try_at IS NULL OR next_try_at <= ?)
                ORDER BY scheduled_at ASC, id ASC
            ''', (now, now))
            return self._slot_rows(cursor)

    def get_sending_slots(self) -> List[Dict]:
        """Слоты в состоянии "отправляется" (в том числе брошенные прошлым процессом)."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM scheduled_posts WHERE status = 'sending' ORDER BY id")
            return self._slot_rows(cursor)

    def claim_slot(self, scheduled_id: int, now: datetime) -> bool:
        """Слот забирается на отправку одной операцией: pending -> sending.
        False - слот уже не ждёт (отправляется, отправлен или убран): не слать.
        Список слотов доставка читает заранее, а шлёт по одному с await между
        ними: за это время админ может нажать "Заменить" или "Удалить" (13.10)."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE scheduled_posts SET status = 'sending', sending_at = ? "
                           "WHERE id = ? AND status = 'pending'", (now, scheduled_id))
            conn.commit()
            return cursor.rowcount == 1

    def mark_slot_channel(self, scheduled_id: int, channel_id: str) -> None:
        """Пост дошёл в канал слота: повтор пойдёт только в остальные."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            row = cursor.execute("SELECT sent_channels FROM scheduled_posts WHERE id = ?",
                                 (scheduled_id,)).fetchone()
            sent = json.loads(row[0] or '[]') if row else []
            if str(channel_id) not in sent:
                sent.append(str(channel_id))
            cursor.execute("UPDATE scheduled_posts SET sent_channels = ? WHERE id = ?",
                           (json.dumps(sent), scheduled_id))
            conn.commit()

    def finish_slot(self, scheduled_id: int, status: str, outcome: str = "") -> bool:
        """sending -> sent / failed / cancelled: итог отправки."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE scheduled_posts SET status = ?, outcome = ?, finished_at = ? "
                           "WHERE id = ? AND status = 'sending'",
                           (status, outcome or None, clock.utc_now(), scheduled_id))
            done = cursor.rowcount == 1
            if done and status != 'sent':
                self._settle_slot_urgent(cursor, scheduled_id, 'skipped' if status == 'cancelled' else 'failed')
            conn.commit()
            return done

    def _settle_slot_urgent(self, cursor, scheduled_id: int, status: str) -> None:
        row = cursor.execute("SELECT post_id FROM scheduled_posts WHERE id = ?", (scheduled_id,)).fetchone()
        if row:
            self._settle_queued_urgent(cursor, row[0], status)

    def retry_slot(self, scheduled_id: int, next_try_at: datetime, outcome: str,
                   unknown_channels: list = ()) -> bool:
        """sending -> pending: попытка не удалась, следующая - в next_try_at.
        unknown_channels - каналы, где исход неизвестен (срок, обрыв, 5xx: MAX
        мог создать сообщение) - перед повтором их сверяют с каналом."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE scheduled_posts SET status = 'pending', attempts = attempts + 1, "
                           "next_try_at = ?, outcome = ?, unknown_channels = ? WHERE id = ? AND status = 'sending'",
                           (next_try_at, outcome, json.dumps([str(c) for c in unknown_channels]), scheduled_id))
            conn.commit()
            return cursor.rowcount == 1

    def defer_slot(self, scheduled_id: int, next_try_at: datetime, outcome: str) -> bool:
        """sending -> pending до next_try_at, без попытки: слот ничего не
        отправлял, он ждёт (вердикта ИИ-фильтра). attempts не растёт - для
        остального кода attempts > 0 значит "пост, возможно, уже в каналах", и
        запас повторов при сбоях сети остаётся целым."""
        with self.connect() as conn:
            cursor = conn.execute("UPDATE scheduled_posts SET status = 'pending', next_try_at = ?, outcome = ? "
                                  "WHERE id = ? AND status = 'sending'", (next_try_at, outcome, scheduled_id))
            conn.commit()
            return cursor.rowcount == 1

    def miss_slot(self, scheduled_id: int, outcome: str) -> bool:
        """pending -> missed: слот опоздал (простой бота) и не отправляется."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE scheduled_posts SET status = 'missed', outcome = ?, finished_at = ? "
                           "WHERE id = ? AND status = 'pending'", (outcome, clock.utc_now(), scheduled_id))
            done = cursor.rowcount == 1
            if done:
                self._settle_slot_urgent(cursor, scheduled_id, 'missed')
            conn.commit()
            return done

    def cancel_scheduled(self, scheduled_id: int, reason: str = "admin") -> bool:
        """pending -> cancelled: слот убран. Строка остаётся - план не займёт это
        время снова (#81, 22.10). False - слот уже не ждёт: отправляется, ушёл
        или ждёт повтора (attempts > 0: пост мог уже дойти в часть каналов)."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE scheduled_posts SET status = 'cancelled', outcome = ?, finished_at = ? "
                           "WHERE id = ? AND status = 'pending' AND attempts = 0",
                           (reason, clock.utc_now(), scheduled_id))
            done = cursor.rowcount == 1
            if done:
                self._settle_slot_urgent(cursor, scheduled_id, 'skipped')
            conn.commit()
            return done

    def get_all_scheduled(self) -> List[Dict]:
        """Ждущие слоты плана всех городов (для показа админу)."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT * FROM scheduled_posts
                WHERE status = 'pending' AND ''' + _TIMED + '''
                ORDER BY scheduled_at ASC
            ''')
            return self._slot_rows(cursor)

    def get_scheduled_by_folder(self, folder_id: int, target_date: str = None) -> List[Dict]:
        """Ждущие слоты плана города, опционально за дату (МСК)."""
        with self.connect() as conn:
            cursor = conn.cursor()
            if target_date:
                cursor.execute('''
                    SELECT * FROM scheduled_posts
                    WHERE status = 'pending' AND ''' + _TIMED + ''' AND folder_id = ?
                    AND datetime(scheduled_at) >= ? AND datetime(scheduled_at) < ?
                    ORDER BY scheduled_at ASC
                ''', (folder_id, *self._msk_day(target_date)))
            else:
                cursor.execute('''
                    SELECT * FROM scheduled_posts
                    WHERE status = 'pending' AND ''' + _TIMED + ''' AND folder_id = ?
                    ORDER BY scheduled_at ASC
                ''', (folder_id,))
            return self._slot_rows(cursor)

    def get_scheduled_count_by_folder(self) -> Dict[int, int]:
        """Сколько ждущих слотов плана у каждого города."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT folder_id, COUNT(*) as cnt
                FROM scheduled_posts
                WHERE status = 'pending' AND ''' + _TIMED + '''
                GROUP BY folder_id
            ''')
            result = {row[0]: row[1] for row in cursor.fetchall()}
        return result

    # ==================== СОСТОЯНИЕ ПЛАНА ====================
    def get_plan_state(self, folder_id: int) -> Dict:
        """Состояние плана города (см. _migrate_scheduled_posts, plan_state)."""
        with self.connect() as conn:
            row = conn.execute("SELECT attempted_date, retry_at, short, ai_down_told FROM plan_state "
                               "WHERE folder_id = ?", (folder_id,)).fetchone()
        keys = ("attempted_date", "retry_at", "short", "ai_down_told")
        return dict(zip(keys, row)) if row else dict.fromkeys(keys)

    def set_plan_state(self, folder_id: int, **fields) -> None:
        """Пишет переданные поля состояния плана города (None стирает поле)."""
        allowed = {"attempted_date", "retry_at", "short", "ai_down_told"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"plan_state: нет полей {sorted(unknown)}")
        with self.connect() as conn:
            conn.execute("INSERT OR IGNORE INTO plan_state (folder_id) VALUES (?)", (folder_id,))
            for name, value in fields.items():
                conn.execute(f"UPDATE plan_state SET {name} = ? WHERE folder_id = ?", (value, folder_id))
            conn.commit()

    def delete_post(self, post_id: int, *, reason: str) -> None:
        """Удаляет пост целиком - строку в posts и, если среди медиа реальный
        файл на диске (TG-видео, item['type']=='video' с path), сам файл тоже.
        VK/TG-фото и MAX video-токены - ссылки/id на чужой сервер, физически
        удалять нечего, трогаем только запись в БД.
        16.08: используется в cb_replace - пост, с которого сняли "Заменить",
        удаляется сразу, а не остаётся висеть в posts до часовой cleanup_old_posts.
        Тот же текст и его пересказ от другого источника не придут: отпечатки
        поста записаны вместе с ним и живут POST_MEMORY_DAYS (post_prints,
        18.11.2026; с 01.09 до того отпечаток писался здесь, перед удалением).
        reason обязателен (#52): попадает в журнал post_deletions и в лог."""
        import os
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT folder_id, text, media_urls, source_name, ai_model, ai_reject_reason, "
                           "post_id, url FROM posts WHERE id = ?", (post_id,))
            row = cursor.fetchone()
            if row and reason in ADMIN_REMOVAL_REASONS:
                # Текст - тот, что видел ИИ-фильтр; post_id источника и ссылка -
                # чтобы найти, откуда пришёл пост.
                cursor.execute(
                    "INSERT INTO removed_by_admin (post_id, source_key, url, folder_id, source_name, text, "
                    "ai_model, ai_reject_reason, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (post_id, row[6], row[7], row[0], row[3], row[1], row[4], row[5], reason))
            if row and row[2]:
                try:
                    media_urls = json.loads(row[2]) if isinstance(row[2], str) else row[2]
                except (json.JSONDecodeError, TypeError):
                    media_urls = []
                if isinstance(media_urls, list):
                    for item in media_urls:
                        if isinstance(item, dict) and item.get('type') == 'video':
                            path = item.get('path', '')
                            if path and os.path.isfile(path):
                                try:
                                    os.remove(path)
                                except OSError as e:
                                    log.warning(f"delete_post: не удалось удалить файл {path}: {e}")
            cursor.execute("DELETE FROM posts WHERE id = ?", (post_id,))
            deleted_lines = _mark_deleted(cursor, [(post_id, row[0])], reason) if row else []
            conn.commit()
        for line in deleted_lines:
            log.info(line)

    def get_scheduled_by_id(self, scheduled_id: int) -> Optional[Dict]:
        """Получить отложенный пост по ID"""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM scheduled_posts WHERE id = ?", (scheduled_id,))
            row = cursor.fetchone()
        if row:
            columns = [desc[0] for desc in cursor.description]
            post = dict(zip(columns, row))
            post['channel_ids'] = json.loads(post['channel_ids'])
            post['sent_channels'] = json.loads(post.get('sent_channels') or '[]')
            post['unknown_channels'] = json.loads(post.get('unknown_channels') or '[]')
            return post
        return None

    def update_scheduled_time(self, scheduled_id: int, new_time: datetime) -> bool:
        """Новое время отложенного поста. Только у ждущего: у отправляющегося по
        времени слота сверка ищет пост в канале (#81). False - слот уже не ждёт."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE scheduled_posts SET scheduled_at = ? WHERE id = ? AND status = 'pending' AND attempts = 0",
                (new_time, scheduled_id)
            )
            conn.commit()
            return cursor.rowcount == 1

    # ==================== ИСТОРИЯ ====================
    def add_to_history(self, post_id: int, channel_id: str, message_id: int = None):
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO post_history (post_id, channel_id, message_id)
                VALUES (?, ?, ?)
            ''', (post_id, channel_id, message_id))
            conn.commit()

    def _migrate_channel_cleanup(self, cursor):
        """04.09: журнал попыток удаления сообщений ИЗ КАНАЛА (не записей в
        БД) старше двух недель - см. scheduler.jobs.cleanup_channel_messages.
        Не участвует в логике самого удаления (у неё нет своей памяти о
        прогрессе - каждый прогон заново спрашивает у MAX актуальный список,
        и само удаление и есть память), это чисто журнал на случай, если
        что-то пойдёт не так - что и когда реально стёрлось или было бы
        стёрто в сухом прогоне."""
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS channel_cleanup_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id TEXT NOT NULL,
                folder_id INTEGER,
                message_id TEXT NOT NULL,
                message_timestamp INTEGER,
                text_preview TEXT,
                is_dry_run INTEGER NOT NULL,
                result TEXT NOT NULL,
                error_detail TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_channel_cleanup_log_channel "
            "ON channel_cleanup_log(channel_id)"
        )

    def _migrate_circuit_breaker(self, cursor):
        """16.09: таблица состояния circuit breaker для защиты от
        бесконечных запросов при блокировке API (VK Flood Control и т.п.).
        Хранит состояние (closed/open/half_open), счётчик ошибок подряд,
        время паузы и время возобновления."""
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS circuit_breaker_state (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_type TEXT UNIQUE NOT NULL,
                state TEXT NOT NULL DEFAULT 'closed',
                consecutive_errors INTEGER DEFAULT 0,
                opened_at TIMESTAMP,
                pause_seconds INTEGER DEFAULT 10800,
                resume_at TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

    def get_all_active_publish_channels(self) -> List[Dict]:
        """Все настроенные каналы публикации across все города - нужно
        cleanup_channel_messages, которая работает по всем городам разом,
        а не по одному folder_id, как get_publish_channels_by_folder."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, folder_id, channel_id, channel_name, channel_username, signature
                FROM publish_channels WHERE is_active = 1
            """)
            columns = [desc[0] for desc in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        return rows

    def log_cleanup_attempt(self, channel_id: str, folder_id: int, message_id: str,
                             message_timestamp: int, text_preview: str,
                             is_dry_run: bool, result: str, error_detail: str = None) -> None:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO channel_cleanup_log
                (channel_id, folder_id, message_id, message_timestamp, text_preview, is_dry_run, result, error_detail)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (channel_id, folder_id, message_id, message_timestamp, text_preview,
                  1 if is_dry_run else 0, result, error_detail))
            conn.commit()

    def get_cleanup_message_status(self, message_id: str) -> dict:
        """11.09: история попыток удаления ОДНОГО конкретного сообщения -
        нужно, чтобы не долбить бесконечно то, что стабильно не удаляется
        (сетевой сбой сам по себе не причина сдаваться - это может быть
        разово, но если проваливается день за днём - что-то системно не так
        с этим конкретным сообщением, и дальнейшие попытки только копят шум).
        already_gave_up=True - решение "сдаться" уже было принято раньше,
        не пытаемся снова и не логируем повторно каждый день."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT MIN(CASE WHEN result='error' THEN created_at END) AS first_error,
                       SUM(CASE WHEN result='error' THEN 1 ELSE 0 END) AS error_count,
                       SUM(CASE WHEN result='gave_up' THEN 1 ELSE 0 END) AS gave_up_count
                FROM channel_cleanup_log
                WHERE message_id = ?
            """, (message_id,))
            row = cursor.fetchone()
        return {
            "first_error_at": row[0],
            "error_count": row[1] or 0,
            "already_gave_up": bool(row[2]),
        }

    # ─── Circuit Breaker ────────────────────────────────────────────

    def get_circuit_breaker_state(self, source_type: str) -> Dict:
        """Получить текущее состояние circuit breaker для типа источника."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT state, consecutive_errors, opened_at, pause_seconds, resume_at "
                "FROM circuit_breaker_state WHERE source_type = ?",
                (source_type,)
            )
            row = cursor.fetchone()
        if not row:
            return {
                "state": "closed",
                "consecutive_errors": 0,
                "opened_at": None,
                "pause_seconds": 10800,
                "resume_at": None,
            }
        return {
            "state": row[0],
            "consecutive_errors": row[1],
            "opened_at": row[2],
            "pause_seconds": row[3],
            "resume_at": row[4],
        }

    def update_circuit_breaker(self, source_type: str, state: str,
                                consecutive_errors: int, pause_seconds: int,
                                opened_at: str = None, resume_at: str = None) -> None:
        """Обновить состояние circuit breaker (INSERT OR REPLACE)."""
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO circuit_breaker_state
                    (source_type, state, consecutive_errors, pause_seconds, opened_at, resume_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(source_type) DO UPDATE SET
                    state = excluded.state,
                    consecutive_errors = excluded.consecutive_errors,
                    pause_seconds = excluded.pause_seconds,
                    opened_at = excluded.opened_at,
                    resume_at = excluded.resume_at,
                    updated_at = CURRENT_TIMESTAMP
            """, (source_type, state, consecutive_errors, pause_seconds, opened_at, resume_at))
            conn.commit()

    # ==================== ТОЧЕЧНЫЕ ЗАПРОСЫ ОБРАБОТЧИКОВ ====================
    # Раньше эти запросы жили прямо в обработчиках (свой sqlite3 или
    # db.get_conn() мимо слоя базы). Перенесены сюда без изменений SQL (#19).

    def delete_pending_scheduled(self, folder_id: int) -> None:
        """Пересборка плана: удаляет ждущие слоты автопилота города и его будущие
        убранные - админ просит новый план, и время, которое он раньше убрал,
        снова свободно. Не трогаются: слоты админа (отложенные, реклама),
        отправляющиеся, ждущие повтора (пост мог дойти в часть каналов) и
        прошедшие."""
        with self.connect() as conn:
            conn.execute("DELETE FROM scheduled_posts WHERE folder_id = ? AND origin = 'plan' AND "
                         "((status = 'pending' AND attempts = 0) OR (status = 'cancelled' AND scheduled_at > ?))",
                         (folder_id, clock.utc_now()))
            conn.commit()

    def referenced_media_files(self) -> set:
        """Имена файлов (basename) медиа, на которые ещё ссылается пост в базе
        или слот плана. Очистка диска их не трогает, сколько бы им ни было
        дней: пост из плана не должен уйти без своего видео (#96)."""
        names = set()

        def collect(value):
            if isinstance(value, dict):
                collect(value.get("path"))
            elif isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, str) and value:
                if value.startswith(("[", "{")):
                    try:
                        collect(json.loads(value))
                    except ValueError:
                        pass
                elif "://" not in value:
                    names.add(os.path.basename(value))

        with self.connect() as conn:
            for query in ("SELECT image_url, media_urls FROM posts",
                          "SELECT image_url, media_list FROM scheduled_posts WHERE " + _HELD):
                for row in conn.execute(query):
                    for value in row:
                        collect(value)
        names.discard("")
        return names

    def update_scheduled_text(self, scheduled_id: int, text: str, text_markup: str = None) -> None:
        """Новый текст слота. Разметка пишется всегда вместе с текстом: старая
        к новому тексту не относится (#92)."""
        with self.connect() as conn:
            conn.execute("UPDATE scheduled_posts SET text = ?, text_markup = ? WHERE id = ?",
                         (text, text_markup, scheduled_id))
            conn.commit()

    def set_slot_media_pick(self, scheduled_id: int, pick) -> bool:
        """Выбор медиа слота (номера, None - все; 1.1). Только у ждущего слота,
        который ещё не отправлялся; False - слот уже отправляется или ушёл."""
        from utils.media_items import dump_pick
        with self.connect() as conn:
            cursor = conn.execute("UPDATE scheduled_posts SET media_pick = ? "
                                  "WHERE id = ? AND status = 'pending' AND attempts = 0",
                                  (dump_pick(pick), scheduled_id))
            conn.commit()
            return cursor.rowcount == 1

    def update_post_text(self, post_id: int, text: str, text_markup: str = None) -> None:
        """Новый текст поста с его разметкой (или без, тогда старая стирается)."""
        with self.connect() as conn:
            conn.execute("UPDATE posts SET text = ?, text_markup = ? WHERE id = ?", (text, text_markup, post_id))
            conn.commit()

    def get_publish_channel(self, channel_db_id: int) -> Optional[Dict]:
        """Строка канала публикации по id записи."""
        with self.connect() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM publish_channels WHERE id = ?", (channel_db_id,))
            row = cur.fetchone()
            cols = [d[0] for d in cur.description]
        return dict(zip(cols, row)) if row else None

    def get_last_parsed_at(self, source: str) -> Optional[str]:
        """Время последнего сохранённого поста источника ('telegram', 'vk', ...)."""
        with self.connect() as conn:
            row = conn.execute("SELECT MAX(parsed_at) FROM posts WHERE source = ?", (source,)).fetchone()
        return row[0] if row else None

    # --- Каналы Telegram по ссылкам-приглашениям (#38) -----------------------

    def _migrate_folder_position(self, cursor):
        """Место города в списках кнопок (06.10): сначала по position, города
        без позиции (новые) - внизу, в порядке создания. Только порядок показа:
        везде, где город что-то значит, используется его id."""
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(folders)")}
        if "position" not in columns:
            cursor.execute("ALTER TABLE folders ADD COLUMN position INTEGER")

    def _migrate_urgent_posts(self, cursor):
        """Срочные (#81, 04.11): своя таблица с жизнью срочной, режим городов,
        настройки админов. До 04.11 состояние лежало в полях поста
        (is_urgent, urgent_status, urgent_word), а заходы в города - в
        urgent_city_rounds (час на город, #82). Незавершённые срочные
        переносятся, старые поля и таблица удаляются. Идемпотентно."""
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS urgent_posts (
                post_id INTEGER PRIMARY KEY,
                folder_id INTEGER NOT NULL,
                word TEXT NOT NULL,
                status TEXT NOT NULL,
                news_at TIMESTAMP NOT NULL,
                queued_at TIMESTAMP NOT NULL,
                ready_at TIMESTAMP,
                media_tries INTEGER NOT NULL DEFAULT 0,
                check_tries INTEGER NOT NULL DEFAULT 0,
                retry_at TIMESTAMP,
                decided_at TIMESTAMP,
                decided_by INTEGER,
                note TEXT
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_urgent_posts_status ON urgent_posts(status, folder_id, news_at)")
        # Срочные 1.1 (06.11): правка админа хранится у срочной, а не в посте -
        # по тексту поста сравнивают отпечатки, и тот же текст из другого
        # источника иначе пришёл бы как новый. text NULL - текст поста;
        # media_pick - номера выбранных медиа (JSON), NULL - все.
        urgent_columns = {row[1] for row in cursor.execute("PRAGMA table_info(urgent_posts)")}
        for column in ("text", "text_markup", "media_pick"):
            if column not in urgent_columns:
                cursor.execute(f"ALTER TABLE urgent_posts ADD COLUMN {column} TEXT")
        # Пост удалён (очистка, админ) - его срочная тоже: одна правда, без сирот.
        cursor.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_posts_deleted_urgent AFTER DELETE ON posts
            BEGIN
                DELETE FROM urgent_posts WHERE post_id = OLD.id;
            END
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS urgent_cities (
                folder_id INTEGER PRIMARY KEY,
                mode TEXT NOT NULL DEFAULT 'off',
                last_check_at TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS urgent_admins (
                user_id INTEGER PRIMARY KEY,
                notify INTEGER NOT NULL DEFAULT 1,
                last_notice_at TIMESTAMP
            )
        """)
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(posts)")}
        if "urgent_status" in columns:
            cursor.execute("""
                INSERT OR IGNORE INTO urgent_posts (post_id, folder_id, word, status, news_at, queued_at, ready_at)
                SELECT id, folder_id, COALESCE(urgent_word, ''),
                       CASE urgent_status WHEN 'pending' THEN 'check' WHEN 'new' THEN 'ready' ELSE 'publishing' END,
                       COALESCE(published_at, parsed_at), parsed_at,
                       CASE WHEN urgent_status <> 'pending' THEN parsed_at END
                FROM posts
                WHERE urgent_status IN ('pending', 'new', 'publishing') AND folder_id IS NOT NULL
            """)
            moved = cursor.rowcount
            for column in ("is_urgent", "urgent_status", "urgent_word"):
                cursor.execute(f"ALTER TABLE posts DROP COLUMN {column}")
            log.info(f"[URGENT] миграция: перенесено незавершённых срочных {moved}, старые поля поста удалены")
        cursor.execute("DROP TABLE IF EXISTS urgent_city_rounds")

    def _migrate_ai_settings(self, cursor):
        """Настройки ИИ-фильтра в базе (#26, 04.11). Таблицы создаются всегда;
        перенос настроек из кода (utils/ai_filter_seed.py) - один раз, в
        пустые таблицы и только для городов, которые есть в базе: на новой
        установке городов ещё нет, и все они начинают с выключенным фильтром.
        Слова при переносе нормализуются (utils/filter_settings): "ё" -> "е",
        повторы убираются, фраза из нескольких слов не переносится (в тексте
        она не находилась никогда) - что изменилось, пишется в лог."""
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ai_regions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                note TEXT NOT NULL DEFAULT '',
                version INTEGER NOT NULL DEFAULT 1,
                updated_at TIMESTAMP,
                updated_by INTEGER
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ai_region_words (
                region_id INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('marker', 'exclude')),
                word TEXT NOT NULL,
                PRIMARY KEY (region_id, kind, word)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS folder_ai_settings (
                folder_id INTEGER PRIMARY KEY,
                mode TEXT NOT NULL CHECK (mode IN ('off', 'region', 'ad_only')),
                region_id INTEGER,
                city TEXT NOT NULL DEFAULT '',
                version INTEGER NOT NULL DEFAULT 1,
                updated_at TIMESTAMP,
                updated_by INTEGER,
                CHECK (mode <> 'region' OR (region_id IS NOT NULL AND city <> ''))
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ai_settings_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TIMESTAMP NOT NULL,
                by_user INTEGER,
                target TEXT NOT NULL,
                action TEXT NOT NULL,
                old TEXT,
                new TEXT
            )
        """)
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(posts)")}
        if "ai_model_says" not in columns:
            # Что ответила модель (реклама, чужой регион) до поправки словами
            # региона: правка слов пересчитывает по нему вердикт без модели.
            # У старых отказов - по меткам причины; у старых одобренных не
            # известно (NULL): поправка словами могла быть, а могла не быть.
            cursor.execute("ALTER TABLE posts ADD COLUMN ai_model_says TEXT")
        # Каждый старт, а не только вместе с колонкой: старт, прерванный между
        # ними, не оставит старые отказы без ответа модели. Новые вердикты
        # пишут ответ всегда - находятся только старые.
        cursor.execute("""
            UPDATE posts SET ai_model_says = CASE
                WHEN ai_reject_reason LIKE '%реклама:%' AND ai_reject_reason LIKE '%чужой регион:%'
                    THEN '{MODEL_AD},{MODEL_FOREIGN}'
                WHEN ai_reject_reason LIKE '%реклама:%' THEN '{MODEL_AD}'
                WHEN ai_reject_reason LIKE '%чужой регион:%' THEN '{MODEL_FOREIGN}' END
            WHERE ai_model IS NOT NULL AND ai_model_says IS NULL AND ai_reject_reason IS NOT NULL
              AND ai_reject_reason <> '' AND (ai_reject_reason LIKE '%реклама:%'
                                              OR ai_reject_reason LIKE '%чужой регион:%')
        """.format(MODEL_AD=MODEL_AD, MODEL_FOREIGN=MODEL_FOREIGN))
        if cursor.execute("SELECT EXISTS (SELECT 1 FROM ai_regions) OR EXISTS (SELECT 1 FROM folder_ai_settings)"
                          ).fetchone()[0]:
            return
        from utils import ai_filter_seed as seed
        from utils.filter_settings import normalize_phrase, normalize_word
        now = clock.utc_now()
        region_ids, changed = {}, []
        for name, markers, excludes, note in seed.REGIONS:
            cursor.execute("INSERT INTO ai_regions (name, note, updated_at) VALUES (?, ?, ?)", (name, note, now))
            region_ids[name] = cursor.lastrowid
            words = []
            for raw in markers:
                word = normalize_word(raw)
                if " " in word:
                    changed.append(f"{name}: «{raw}» не перенесено (из нескольких слов не находилось)")
                    continue
                if word != raw:
                    changed.append(f"{name}: «{raw}» -> «{word}»")
                words.append((AI_MARKER, word))
            words += [(AI_EXCLUDE, normalize_phrase(p)) for p in excludes]
            cursor.executemany("INSERT OR IGNORE INTO ai_region_words (region_id, kind, word) VALUES (?, ?, ?)",
                               [(cursor.lastrowid, k, w) for k, w in words])
        existing = {r[0] for r in cursor.execute("SELECT id FROM folders")}
        moved = 0
        for folder_id, (mode, region, city) in seed.FOLDERS.items():
            if folder_id not in existing:
                continue
            cursor.execute("INSERT INTO folder_ai_settings (folder_id, mode, region_id, city, updated_at) "
                           "VALUES (?, ?, ?, ?, ?)", (folder_id, mode, region_ids.get(region), city, now))
            moved += 1
        cursor.execute("INSERT INTO ai_settings_log (at, target, action, new) VALUES (?, 'all', 'seed', ?)",
                       (now, json.dumps({"regions": len(region_ids), "cities": moved, "changed": changed},
                                        ensure_ascii=False)))
        log.info(f"[AI_SETTINGS] перенос из кода: регионов {len(region_ids)}, городов {moved}; "
                 f"слова: {'; '.join(changed) or 'без изменений'}")

    def _migrate_tg_invite_peers(self, cursor):
        """Канал по приглашению, однажды найденный, читается напрямую, без
        CheckChatInviteRequest: у этого запроса общий на аккаунт лимит, и
        проверки при каждом перезапуске его выжигали. Строка с failed_at -
        приглашение не сработало (не подписаны, истекло, не найдено): такое
        перепроверяется не чаще раза в сутки."""
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS tg_invite_peers (
                invite_hash TEXT PRIMARY KEY,
                peer_id INTEGER,
                access_hash INTEGER,
                title TEXT,
                resolved_at TIMESTAMP,
                failed_at TIMESTAMP,
                error TEXT
            )
        """)

    def get_tg_invite(self, invite_hash: str) -> Optional[Dict]:
        with self.connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT peer_id, access_hash, title, resolved_at, failed_at, error "
                           "FROM tg_invite_peers WHERE invite_hash = ?", (invite_hash,))
            row = cursor.fetchone()
        if not row:
            return None
        return dict(zip(("peer_id", "access_hash", "title", "resolved_at", "failed_at", "error"), row))

    def save_tg_invite(self, invite_hash: str, peer_id: int, access_hash: int, title: str) -> None:
        with self.connect() as conn:
            conn.execute("""
                INSERT INTO tg_invite_peers (invite_hash, peer_id, access_hash, title, resolved_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(invite_hash) DO UPDATE SET peer_id = excluded.peer_id,
                    access_hash = excluded.access_hash, title = excluded.title,
                    resolved_at = excluded.resolved_at, failed_at = NULL, error = NULL
            """, (invite_hash, peer_id, access_hash, title, clock.utc_now()))
            conn.commit()

    def mark_tg_invite_failed(self, invite_hash: str, error: str) -> None:
        with self.connect() as conn:
            conn.execute("""
                INSERT INTO tg_invite_peers (invite_hash, failed_at, error) VALUES (?, ?, ?)
                ON CONFLICT(invite_hash) DO UPDATE SET peer_id = NULL, access_hash = NULL,
                    failed_at = excluded.failed_at, error = excluded.error
            """, (invite_hash, clock.utc_now(), error[:300]))
            conn.commit()

    def forget_tg_invite(self, invite_hash: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM tg_invite_peers WHERE invite_hash = ?", (invite_hash,))
            conn.commit()


# Один экземпляр на весь бот (#19): модули берут его через `from database import db`,
# а не создают свой Database(). Раньше их было 22 - по одному на модуль и в обработчиках.
db = Database()
