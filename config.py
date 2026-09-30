# config.py
"""
Конфигурация MAX News Parser.

Переменные окружения (.env):
    MAX_TOKEN   — токен бота MAX (обязательно)
    ADMIN_ID    — user_id администратора в MAX (можно несколько через запятую)
    VK_TOKEN    — сервисный ключ VK API
    VK_VIDEO_FOLDERS — для каких папок качать видео из VK через yt-dlp (#24):
                  "1,3" - эти папки, "*" - все, пусто - ни одной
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

# ==================== WEBHOOK ====================

WEBHOOK_URL = os.getenv("WEBHOOK_URL")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
WEBHOOK_HOST = "127.0.0.1"
WEBHOOK_PORT = 8443
