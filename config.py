# config.py
"""
Конфигурация MAX News Parser.

Переменные окружения (.env):
    MAX_TOKEN   — токен бота MAX (обязательно)
    ADMIN_ID    — user_id администратора в MAX (можно несколько через запятую)
    OWNER_ID    — user_id владельца (можно несколько через запятую): только он
                  меняет настройки ИИ-фильтра в боте (#26). Должен быть и в
                  ADMIN_ID. Пусто - настройки видны, но менять их некому.
                  Ему же - мониторинг в MAX (#16): сводка в 09:00 по
                  Владивостоку и сигналы днём (scheduler/owner_report.py)
    OWNER_ALERTS — "0" выключает мониторинг владельцу; пусто - включён
    VK_TOKEN    — сервисный ключ VK API
    VIDEO_FOLDERS — для каких папок брать видео из VK и Telegram (#24, #96):
                  "1,3" - эти папки, "*" - все, пусто - ни одной. Правило -
                  utils/video_rule.py. Старое имя VK_VIDEO_FOLDERS читается,
                  пока VIDEO_FOLDERS нет (с предупреждением в логе)
    PHOTO_PRELOAD_FOLDERS — для каких папок загружать фото в MAX заранее (#60),
                  в том же формате. Пусто - токены фото не используются
                  вообще, даже уже сохранённые: фото уходят ссылкой.
"""
import os
from dotenv import load_dotenv

load_dotenv()

# ==================== MAX ====================

MAX_TOKEN = os.getenv("MAX_TOKEN")

# Поддержка нескольких администраторов через запятую в ADMIN_ID
_admin_raw = os.getenv("ADMIN_ID", "0")
ADMIN_IDS = [int(x.strip()) for x in _admin_raw.split(",") if x.strip().isdigit()]
ADMIN_ID = ADMIN_IDS[0] if ADMIN_IDS else 0   # первый админ для совместимости со старым кодом
OWNER_IDS = [int(x.strip()) for x in os.getenv("OWNER_ID", "").split(",") if x.strip().isdigit()]

# ==================== VK ====================

VK_TOKEN = os.getenv("VK_TOKEN")
VK_TOKEN_2 = os.getenv("VK_TOKEN_2")

# ==================== ПАРСИНГ ====================

PARSE_INTERVAL = 3600       # 60 минут в секундах
MAX_POSTS_PER_SOURCE = 10  # Максимум постов за один парсинг

# ==================== БАЗА ДАННЫХ ====================

DATABASE_PATH = "data/news.db"

# ==================== МЕДИА ====================

MEDIA_PATH = "media/telegram"   # Скачанные фото из Telegram-каналов
MEDIA_PATH_VK = "media/vk"      # Скачанные фото из VK
MEDIA_PATH_TG = "media/telegram_video"  # Скачанные видео из Telegram

# ==================== ПЕРЕКЛЮЧАТЕЛИ ПО ПАПКАМ ====================


def folder_switch(name: str) -> set | str:
    """Переключатель по папкам из .env: "*" - все папки, иначе набор номеров
    ("1,3" -> {1, 3}). Пусто, нет переменной или мусор - пустой набор.
    Читается при каждом вызове."""
    raw = (os.getenv(name) or "").strip()
    if raw == "*":
        return "*"
    return {int(part) for part in (p.strip() for p in raw.split(",")) if part.isdigit()}


def admin_notices_enabled() -> bool:
    """ADMIN_NOTICES=1 - сводка «План на сегодня» админам. Пусто - не
    отправляется и не правится (10.10: каждая правка сообщения приходит пушем,
    сводка правилась после каждого города). Читается при каждом вызове.
    Уведомление о срочных переключатель не трогает (04.11): оно раз в час, и
    каждый админ включает его сам на экране «Срочные»."""
    return (os.getenv("ADMIN_NOTICES") or "").strip() == "1"


def owner_alerts_on() -> bool:
    """OWNER_ALERTS=0 - мониторинг владельцу в MAX выключен (#16, 07.11).
    Пусто или любое другое значение - включён. Читается при каждом вызове."""
    return (os.getenv("OWNER_ALERTS") or "").strip() != "0"


def folder_enabled(name: str, folder_id) -> bool:
    switch = folder_switch(name)
    return switch == "*" or folder_id in switch


# ==================== WEBHOOK ====================

WEBHOOK_URL = os.getenv("WEBHOOK_URL")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
WEBHOOK_HOST = "127.0.0.1"
WEBHOOK_PORT = 8443
