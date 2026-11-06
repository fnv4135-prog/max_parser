"""Кнопки сообщения мониторинга владельца (#16): «Подробно» листает полный
отчёт daily_check в этом же сообщении, «К сводке» возвращает сводку."""
import asyncio
import logging

from handlers._kb import is_owner
from max_api import MaxDispatcher, Update, btn_callback, inline_keyboard
from scheduler import owner_report
from utils import clock

log = logging.getLogger(__name__)


def register(dp: MaxDispatcher) -> None:

    @dp.on_callback(owner_report.PAYLOAD)
    async def cb_owner_report(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_owner(user_id):
            await bot.answer_callback(update.callback_id)
            return
        page = (update.callback_data or "").split("|")[1:2]
        page = int(page[0]) if page and page[0].isdigit() else 0
        await bot.answer_callback(update.callback_id, "⏳ Собираю отчёт" if page else None)
        now = clock.utc_now()
        try:
            if page == 0:
                text, kb = owner_report.render(now)
            else:
                pages = await asyncio.get_running_loop().run_in_executor(None, owner_report.report_pages, now)
                page = min(page, len(pages))
                nav = []
                if page > 1:
                    nav.append(btn_callback("◀", f"{owner_report.PAYLOAD}{page - 1}"))
                if page < len(pages):
                    nav.append(btn_callback("▶", f"{owner_report.PAYLOAD}{page + 1}"))
                text = f"Полный отчёт, стр. {page}/{len(pages)}\n\n" + pages[page - 1]
                kb = inline_keyboard(([nav] if nav else []) + [[btn_callback("К сводке", f"{owner_report.PAYLOAD}0")]])
            await bot.edit_message(update.message_id, text, attachments=[kb])
        except Exception as e:
            log.error(f"[OWNER_REPORT] экран отчёта: {type(e).__name__}: {e}")
