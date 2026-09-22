# handlers/parse_now.py
import asyncio
import logging
from datetime import datetime, timezone
from max_api import MaxDispatcher
from handlers._kb import is_admin, extract_mid
from scheduler.jobs import parse_vk_and_save, parse_rss_and_save, scheduler
from state import clear_state
from database import Database

log = logging.getLogger(__name__)
db = Database()

def _last_tg_parse_info() -> str:
    """Возвращает строку о последнем TG парсинге."""
    try:
        conn = db.get_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT MAX(parsed_at) FROM posts WHERE source = 'telegram'")
        row = cursor.fetchone()
        conn.close()
        if row and row[0]:
            last = datetime.fromisoformat(row[0])
            now = datetime.utcnow()
            diff = now - last
            minutes = int(diff.total_seconds() // 60)
            if minutes < 60:
                return f"📱 TG: последний парсинг {minutes} мин назад"
            else:
                hours = minutes // 60
                return f"📱 TG: последний парсинг {hours} ч назад"
        return "📱 TG: ещё не парсился"
    except Exception:
        return "📱 TG: нет данных"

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

        tg_info = _last_tg_parse_info()

        # Сообщение о начале парсинга
        resp = await bot.send_message(
            chat_id=chat_id,
            text=f"🔄 Запускаю парсинг VK и RSS...\n\n{tg_info}\n⏰ TG парсится автоматически каждый час в :30",
        )
        status_mid = extract_mid(resp)

        # Парсим VK и RSS параллельно (TG — только по расписанию)
        await asyncio.gather(
            parse_vk_and_save(),
            parse_rss_and_save(),
        )

        # Удаляем «запускаю...»
        if status_mid:
            try:
                await bot.delete_message(status_mid)
            except Exception:
                pass

        tg_info = _last_tg_parse_info()
        done_resp = await bot.send_message(
            chat_id=chat_id,
            text=f"✅ VK и RSS готово.\n\n{tg_info}\nИспользуйте /posts для просмотра новых постов.",
        )
        done_mid = extract_mid(done_resp)
        if done_mid:
            from utils.delete_utils import delete_message_later
            delete_message_later(bot, done_mid, delay=30)
