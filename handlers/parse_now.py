# handlers/parse_now.py
import asyncio
import logging
from datetime import datetime
from max_api import MaxDispatcher, Update, btn_callback, inline_keyboard, message_id_of
from handlers._kb import is_admin, open_menu, set_screen
from scheduler.jobs import parse_vk_and_save, parse_rss_and_save
from state import clear_state
from database import db
from utils import clock

log = logging.getLogger(__name__)
def _last_tg_parse_info() -> str:
    """Возвращает строку о последнем TG парсинге."""
    try:
        last_parsed = db.get_last_parsed_at('telegram')
        if last_parsed:
            last = datetime.fromisoformat(last_parsed)
            now = clock.utc_now()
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
    async def cmd_parse_now(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        chat_id = update.chat_id or user_id
        log.info(f"/parse_now from user_id={user_id}")
        clear_state(user_id)

        tg_info = _last_tg_parse_info()
        from max_api.dispatcher import activity
        mark = activity(user_id)            # до отправки «Запускаю»: нажатие во время неё тоже в счёт

        # Сообщение о начале парсинга
        resp = await bot.send_message(
            chat_id=chat_id,
            text=f"🔄 Запускаю парсинг VK и RSS...\n\n{tg_info}\n⏰ TG парсится автоматически каждый час в :30",
        )
        status_mid = message_id_of(resp)

        # Парсим VK и RSS параллельно (TG — только по расписанию)
        await asyncio.gather(
            parse_vk_and_save(),
            parse_rss_and_save(),
        )

        # «Запускаю…» становится итоговым экраном с кнопками (07.11: раньше
        # итог приходил новым сообщением и пропадал через 30 с).
        tg_info = _last_tg_parse_info()
        text = f"✅ VK и RSS готово.\n\n{tg_info}"
        kb = [[btn_callback("📰 Посты", "menu_posts")], [btn_callback("◀ Главное меню", "back_to_main_menu")]]
        if status_mid:
            try:
                await bot.edit_message(status_mid, text, attachments=[inline_keyboard(kb)])
                # Пока шёл сбор (минуты), админ мог работать дальше - его экран не
                # трогаем: итог остаётся сообщением с кнопками, экран - прежний.
                if activity(user_id) == mark:
                    await set_screen(bot, user_id, status_mid)
                return
            except Exception as e:
                log.warning(f"[PARSE_NOW] итог не встал в «Запускаю»: {type(e).__name__}: {e}")
        await open_menu(bot, update, user_id, text, kb)
