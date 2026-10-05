# main.py
"""
Точка входа MAX News Parser.

Запуск:
    python main.py

Остановка:
    systemctl stop max_news_parser   (или Ctrl+C)

Порядок загрузки:
    1. Загружаем .env
    2. Настраиваем логирование
    3. Создаём MaxBot (старая обёртка для хэндлеров), сохраняем синглтон
    4. Регистрируем все хэндлеры
    5. Запускаем APScheduler (в нём используется новый upload через umaxbot)
    6. Запускаем webhook-сервер (если WEBHOOK_URL задан) или polling
    7. При остановке — отписываемся от вебхука, закрываем сессию
"""
import asyncio
import logging
import os
import sys
import time

from dotenv import load_dotenv

load_dotenv()

# Настраиваем логирование ДО импорта остальных модулей.
# Время в логе - UTC явно, а не "время сервера, которое случайно UTC" (#14,
# правило времени - docs/time.md): команды разбора лога режут его по UTC.
logging.Formatter.converter = time.gmtime
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
os.makedirs("logs", exist_ok=True)
_file_handler = logging.FileHandler("logs/bot_error.log", encoding="utf-8")
_file_handler.setLevel(logging.INFO)
_file_handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
))
logging.getLogger().addHandler(_file_handler)


class _DropNoisyLines(logging.Filter):
    """Убирает строки, которые лились построчно на каждое фото/видео и не
    несли диагностической ценности - топили в потоке редкие полезные строки
    того же логгера (например "TG видео слишком длинное"). Логгер при этом
    остаётся на INFO, вырезается только конкретный текст сообщения, а не
    весь источник целиком."""
    _NOISY = ("[TG] Фото загружено, token получен",)

    def filter(self, record):
        msg = record.getMessage()
        return not any(s in msg for s in self._NOISY)


logging.getLogger("parsers.tg_parser").addFilter(_DropNoisyLines())

# Построчный технический шум на каждую операцию (URL загрузки, чанки скачивания) -
# самостоятельной диагностической ценности не несёт, реальные ошибки идут отдельным
# уровнем ERROR и не гасятся. 20.08: до фикса эти два логгера вместе с построчным
# шумом tg_parser выше давали ~93% объёма logs/bot_error.log и logs/bot.log.
logging.getLogger("max_api").setLevel(logging.WARNING)
logging.getLogger("telethon.client.downloads").setLevel(logging.WARNING)

log = logging.getLogger(__name__)

from max_api import MaxBot, MaxDispatcher
from bot_instance import set_bot
from config import MAX_TOKEN, ADMIN_ID
from config import WEBHOOK_URL, WEBHOOK_SECRET, WEBHOOK_HOST, WEBHOOK_PORT
from scheduler.jobs import setup_scheduler
from utils.loop_watchdog import LoopWatchdog

# Хэндлеры — импортируем после логирования и конфига
import handlers.autopilot as autopilot
import handlers.urgent as urgent
import handlers.stopwords as stopwords
from handlers import (
    start,
    help,
    posts,
    post_edit,
    post_channels,
    publish_channels,
    ad,
    sources,
    schedule,
    parse_now,
    folders,
)


def _check_config() -> None:
    """Проверяет наличие обязательных переменных окружения."""
    errors = []
    if not MAX_TOKEN:
        errors.append("MAX_TOKEN не задан в .env")
    if not ADMIN_ID:
        errors.append("ADMIN_ID не задан в .env")
    if errors:
        for e in errors:
            log.critical(e)
        sys.exit(1)


def _build_dispatcher(bot: MaxBot) -> MaxDispatcher:
    """
    Создаёт диспетчер и регистрирует все хэндлеры.

    Порядок критически важен:

    FSM-модули (on_message None) — первыми:
      1. post_edit     — waiting_text, waiting_time, waiting_image, waiting_signature
      2. ad            — waiting_text, waiting_media
      3. schedule      — waiting_new_time

    Затем остальные команды и callback-хэндлеры:
      4. post_channels — choose_publish_city → pub_city → pub_ch → publish_now
      5. publish_channels, sources, folders — управление каналами/источниками
      6. parse_now, help, start

    Последним — posts: содержит единственный fallback on_message(None)
    который сбрасывает FSM если пользователь написал что-то неожиданное.
    """
    dp = MaxDispatcher(bot)

    # FSM-модули — первыми
    post_edit.register(dp)
    ad.register(dp)
    schedule.register(dp)

    # Callback-модули
    post_channels.register(dp)
    publish_channels.register(dp)
    sources.register(dp)
    folders.register(dp)
    parse_now.register(dp)
    urgent.register(dp)
    stopwords.register(dp)
    autopilot.register(dp)
    help.register(dp)
    start.register(dp)

    # posts — последним: fallback on_message + catch_stale_buttons
    posts.register(dp)

    return dp


async def main() -> None:
    _check_config()

    log.info("=== MAX News Parser запускается ===")
    log.info(f"ADMIN_ID={ADMIN_ID}")

    bot = MaxBot(token=MAX_TOKEN)
    await bot.start()
    set_bot(bot)

    # Сторож замираний цикла событий (#48): пишет [LOOP_LAG] со строкой-виновником.
    # Ссылка на задачу держится до конца main(), иначе её может собрать сборщик мусора.
    _watchdog_task = LoopWatchdog().start()

    # Проверяем связь с MAX API
    try:
        me = await bot.get_me()
        log.info(f"Бот авторизован: @{me.get('username')} (id={me.get('user_id')})")
    except Exception as e:
        log.critical(f"Не удалось подключиться к MAX API: {e}")
        await bot.close()
        sys.exit(1)

    # Запускаем планировщик задач (парсинг, отложенные посты)
    setup_scheduler()

    dp = _build_dispatcher(bot)

    _update_types = ["message_created", "message_callback", "bot_started"]

    use_webhook = False

    if WEBHOOK_URL:
        try:
            await bot.subscribe_webhook(
                url=WEBHOOK_URL,
                update_types=_update_types,
                secret=WEBHOOK_SECRET,
            )
            log.info(f"Webhook зарегистрирован: {WEBHOOK_URL}")
            use_webhook = True
        except Exception as e:
            log.error(
                f"Не удалось зарегистрировать webhook: {e}. "
                f"Переключаемся на polling."
            )
            try:
                await bot.send_message_to_user(
                    ADMIN_ID,
                    f"⚠️ Webhook не удался: {e}\nРаботаю на polling.",
                )
            except Exception:
                pass
    else:
        log.info("WEBHOOK_URL не задан, используем polling")

    try:
        if use_webhook:
            await dp.start_webhook(
                host=WEBHOOK_HOST,
                port=WEBHOOK_PORT,
                secret=WEBHOOK_SECRET,
            )
        else:
            await dp.start_polling(
                timeout=30,
                allowed_types=_update_types,
            )
    finally:
        if use_webhook:
            try:
                await bot.unsubscribe_webhook()
                log.info("Webhook отписан")
            except Exception:
                pass
        log.info("=== MAX News Parser останавливается ===")
        await bot.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Остановлен вручную (KeyboardInterrupt)")