# handlers/parse_now.py
import asyncio
import logging
from max_api import MaxDispatcher
from handlers._kb import is_admin, extract_mid
from scheduler.jobs import parse_vk_and_save, parse_telegram_and_save, parse_rss_and_save
from state import clear_state

log = logging.getLogger(__name__)


def register(dp: MaxDispatcher) -> None:

    @dp.on_message("/parse_now")
    async def cmd_parse_now(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        chat_id = bot.extract_chat_id(update) or user_id
        log.info(f"/parse_now from user_id={user_id}")

        clear_state(user_id)

        cmd_mid = bot.extract_message_id(update)
        if cmd_mid:
            try:
                await bot.delete_message(cmd_mid)
            except Exception:
                pass

        # Сообщение о начале парсинга
        resp = await bot.send_message(
            chat_id=chat_id,
            text="🔄 Запускаю парсинг VK, Telegram и RSS...",
        )
        status_mid = extract_mid(resp)

        # Парсим все источники параллельно
        await asyncio.gather(
            parse_vk_and_save(),
            parse_telegram_and_save(),
            parse_rss_and_save(),
        )

        # Удаляем «запускаю...»
        if status_mid:
            try:
                await bot.delete_message(status_mid)
            except Exception:
                pass

        # Финальное сообщение — автоудаление через 15 сек
        done_resp = await bot.send_message(
            chat_id=chat_id,
            text="✅ Парсинг завершён. Используйте /posts для просмотра новых постов.",
        )
        done_mid = extract_mid(done_resp)
        if done_mid:
            from utils.delete_utils import delete_message_later
            delete_message_later(bot, done_mid, delay=15)
