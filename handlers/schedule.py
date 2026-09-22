# handlers/schedule.py
"""
/scheduled — просмотр отложенных постов по городам.

Действия с постом:
  - Изменить время (FSM: ScheduleEditStates.waiting_new_time)
  - Удалить из расписания

Время хранится в UTC, показывается и вводится в МСК (UTC+3).
"""
import logging
from datetime import datetime, timedelta

from max_api import MaxDispatcher, btn_callback, inline_keyboard
from handlers._kb import is_admin, extract_mid, build_list_kb, btn_back, btn_close, edit_or_send
from database import Database
from state import (
    ScheduleEditStates, set_state, clear_state, in_state,
    user_editing_scheduled_id,
)
from utils.delete_utils import delete_message_later

log = logging.getLogger(__name__)
db = Database()


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def _utc_to_msk(dt: datetime) -> datetime:
    return dt + timedelta(hours=3)


def _msk_to_utc(dt: datetime) -> datetime:
    return dt - timedelta(hours=3)


def _parse_dt(raw) -> datetime:
    """Строку или datetime приводит к datetime."""
    if isinstance(raw, str):
        return datetime.strptime(raw[:16], "%Y-%m-%d %H:%M")
    return raw


def _cities_kb(folder_counts: dict, folder_names: dict, total: int) -> list:
    items = [
        btn_callback(
            f"🏙 {folder_names.get(fid, f'Город #{fid}')} ({cnt})",
            f"sched_city|{fid}"
        )
        for fid, cnt in folder_counts.items()
    ]
    extra = [
        btn_callback(f"📋 Все ({total})", "sched_city|all"),
        btn_close("close_scheduled_list"),
    ]
    return build_list_kb(items, extra)


def _sched_list_kb(scheduled: list) -> list:
    items = []
    for sch in scheduled:
        sched_time = _utc_to_msk(_parse_dt(sch['scheduled_at']))
        time_str = sched_time.strftime("%H:%M")
        date_str = sched_time.strftime("%m-%d")
        if sch.get('is_ad'):
            preview = (sch.get('text') or '')[:20]
            label = f"📢 {date_str} {time_str} | {preview}..."
        else:
            post = db.get_post_by_id(sch['post_id']) if sch.get('post_id') else None
            preview = (post['text'][:20] if post and post.get('text') else "Пост")
            label = f"📰 {date_str} {time_str} | {preview}..."
        items.append(btn_callback(label, f"view_scheduled|{sch['id']}"))
    extra = [
        btn_back("◀ Назад", "sched_back_to_cities"),
        btn_close("close_scheduled_list"),
    ]
    return build_list_kb(items, extra)


def _sched_post_kb(sched_id: int) -> list:
    return build_list_kb([], [
        btn_callback("🕒 Изменить время", f"edit_sched_time|{sched_id}"),
        btn_callback("🗑 Удалить",         f"confirm_delete_sched|{sched_id}"),
        btn_back("◀ Назад",               "back_to_sched_list"),
    ])


async def _show_list(bot, mid, folder_id, user_id, chat_id: int = None):
    """Рендерит список отложенных постов. mid — редактирует, иначе отправляет (fallback при неудаче edit).
    Всегда обновляет user_main_msg_id[user_id] финальным mid. Возвращает финальный mid."""
    from state import user_main_msg_id
    if folder_id == "all":
        scheduled = db.get_all_scheduled()
        title = "Все города"
    else:
        scheduled = db.get_scheduled_by_folder(int(folder_id))
        folder = db.get_folder_by_id(int(folder_id))
        title = folder['name'] if folder else f"Город #{folder_id}"

    if not scheduled:
        text = "📭 Нет запланированных постов."
        atts = []
    else:
        text = f"📋 {title} — запланировано ({len(scheduled)}):\n\nНажмите на пост для управления."
        atts = [inline_keyboard(_sched_list_kb(scheduled))]

    edited = False
    if mid:
        try:
            await bot.edit_message(mid, text, attachments=atts if atts else [])
            edited = True
        except Exception:
            pass

    final_mid = mid if edited else None
    if not edited:
        target_chat = chat_id or user_id
        if target_chat:
            resp = await bot.send_message(chat_id=target_chat, text=text, attachments=atts or None)
            final_mid = extract_mid(resp)

    if final_mid:
        user_main_msg_id[user_id] = final_mid
    return final_mid


# ---------------------------------------------------------------------------
# Регистрация
# ---------------------------------------------------------------------------

async def _show_scheduled_for_user(bot, update: dict, user_id: int) -> None:
    """Общая логика показа отложенных — вызывается из cmd_scheduled и menu_scheduled."""
    from state import clear_state, user_main_msg_id
    from handlers._kb import open_menu, btn_callback
    clear_state(user_id)
    chat_id = bot.extract_chat_id(update) or user_id
    folder_counts = db.get_scheduled_count_by_folder()
    total = sum(folder_counts.values())
    if total == 0:
        await open_menu(bot, update, user_id,
            "📭 Нет запланированных постов.",
            [[btn_callback("◀ Главное меню", "back_to_main_menu")]])
        return
    if len(folder_counts) == 1:
        folder_id = list(folder_counts.keys())[0]
        msg_mid = bot.extract_message_id(update)
        old_mid = user_main_msg_id.get(user_id)
        target_mid = msg_mid or old_mid
        await _show_list(bot, target_mid, folder_id, user_id, chat_id=chat_id)
        return
    folders = db.get_folders()
    items = [
        btn_callback(
            f"{f['name']} ({folder_counts.get(f['id'], 0)})",
            f"sched_city|{f['id']}"
        )
        for f in folders if f['id'] in folder_counts
    ]
    kb = build_list_kb(items, [btn_callback("◀ Главное меню", "back_to_main_menu")])
    await open_menu(bot, update, user_id, "🏙 Выберите город:", kb)


def register(dp: MaxDispatcher) -> None:

    @dp.on_message("/scheduled")
    async def cmd_scheduled(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        chat_id = bot.extract_chat_id(update) or user_id
        clear_state(user_id)

        cmd_mid = bot.extract_message_id(update)
        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        folder_counts = db.get_scheduled_count_by_folder()
        total = sum(folder_counts.values())

        if total == 0:
            resp = await bot.send_message(
                chat_id=chat_id, text="📭 Нет запланированных постов."
            )
            mid = extract_mid(resp)
            if mid:
                delete_message_later(bot, mid, delay=30)
            return

        if len(folder_counts) == 1:
            folder_id = list(folder_counts.keys())[0]
            await _show_list(bot, None, folder_id, user_id, chat_id=chat_id)
            return

        folders = db.get_folders()
        folder_names = {f['id']: f['name'] for f in folders}
        await bot.send_message(
            chat_id=chat_id,
            text=f"📋 Запланированных постов: {total}\n\nВыберите город:",
            attachments=[inline_keyboard(_cities_kb(folder_counts, folder_names, total))],
        )

    @dp.on_callback("sched_city|")
    async def cb_sched_city(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        folder_id = payload.split("|")[1]
        msg_mid   = bot.extract_message_id(update)
        await _show_list(bot, msg_mid, folder_id, user_id)
        await bot.answer_callback(cb_id)

    @dp.on_callback("view_scheduled|")
    async def cb_view_scheduled(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        sched_id = int(payload.split("|")[1])
        msg_mid  = bot.extract_message_id(update)

        sch = db.get_scheduled_by_id(sched_id)
        if not sch:
            await bot.answer_callback(cb_id, "Пост не найден", notification=True)
            return

        user_editing_scheduled_id[user_id] = sched_id

        sched_msk = _utc_to_msk(_parse_dt(sch['scheduled_at']))
        text_prev = (sch.get('text') or "Без текста")[:200]
        suffix    = "..." if len(sch.get('text') or '') > 200 else ""

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"📋 Отложенный пост\n\n"
                    f"📅 Время (МСК): {sched_msk.strftime('%Y-%m-%d %H:%M')}\n"
                    f"📢 Каналов: {len(sch['channel_ids'])}\n\n"
                    f"📝 Текст:\n{text_prev}{suffix}",
                    attachments=[inline_keyboard(_sched_post_kb(sched_id))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("edit_sched_time|")
    async def cb_edit_sched_time(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        sched_id = int(payload.split("|")[1])
        msg_mid  = bot.extract_message_id(update)

        user_editing_scheduled_id[user_id] = sched_id
        set_state(user_id, ScheduleEditStates.waiting_new_time)

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "⏰ Введите новое время публикации:\n\n"
                    "Формат: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>\n\n"
                    "Пример: <code>2026-05-01 15:30</code>\n\n"
                    "Время московское (UTC+3).",
                    attachments=[inline_keyboard(
                        [[btn_callback("❌ Отмена", "cancel_edit_sched_time")]]
                    )],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("cancel_edit_sched_time")
    async def cb_cancel_edit_sched_time(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)
        clear_state(user_id)
        user_editing_scheduled_id.pop(user_id, None)
        chat_id = bot.extract_chat_id(update) or user_id

        final_mid = await edit_or_send(bot, msg_mid, chat_id, "❌ Редактирование отменено.")
        if final_mid:
            delete_message_later(bot, final_mid, delay=3)
        await bot.answer_callback(cb_id)

    @dp.on_callback("confirm_delete_sched|")
    async def cb_confirm_delete(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        sched_id = int(payload.split("|")[1])
        msg_mid  = bot.extract_message_id(update)

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "⚠️ Удалить этот пост из расписания?",
                    attachments=[inline_keyboard([
                        [btn_callback("✅ Да, удалить", f"delete_scheduled|{sched_id}")],
                        [btn_callback("❌ Отмена",       "back_to_sched_list")],
                    ])],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("delete_scheduled|")
    async def cb_delete_scheduled(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        sched_id = int(payload.split("|")[1])
        msg_mid  = bot.extract_message_id(update)

        db.cancel_scheduled(sched_id)
        user_editing_scheduled_id.pop(user_id, None)

        if msg_mid:
            try: await bot.edit_message(msg_mid, "✅ Пост удалён из расписания.")
            except Exception: pass
            delete_message_later(bot, msg_mid, delay=3)
        await bot.answer_callback(cb_id)

    @dp.on_callback("back_to_sched_list")
    async def cb_back_to_sched_list(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)
        sched_id = user_editing_scheduled_id.get(user_id)
        folder_id = "all"
        if sched_id:
            sch = db.get_scheduled_by_id(sched_id)
            if sch and sch.get('folder_id'):
                folder_id = sch['folder_id']
        await _show_list(bot, msg_mid, folder_id, user_id)
        await bot.answer_callback(cb_id)

    @dp.on_callback("sched_back_to_cities")
    async def cb_sched_back_to_cities(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        folder_counts = db.get_scheduled_count_by_folder()
        total = sum(folder_counts.values())

        if total == 0:
            if msg_mid:
                try: await bot.edit_message(msg_mid, "📭 Нет запланированных постов.")
                except Exception: pass
            await bot.answer_callback(cb_id)
            return

        folders = db.get_folders()
        folder_names = {f['id']: f['name'] for f in folders}
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"📋 Запланированных: {total}\n\nВыберите город:",
                    attachments=[inline_keyboard(
                        _cities_kb(folder_counts, folder_names, total)
                    )],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("close_scheduled_list")
    async def cb_close_sched(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try: await bot.delete_message(msg_mid)
            except Exception: pass
        from state import user_main_msg_id
        user_main_msg_id.pop(user_id, None)
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # FSM: приём нового времени
    # ------------------------------------------------------------------
    @dp.on_message(None)
    async def fsm_new_sched_time(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return

        if not in_state(user_id, ScheduleEditStates.waiting_new_time):
            return   # не наше — не возвращаем True, передаём следующему

        text    = bot.extract_text(update).strip()
        cmd_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        try:
            new_time_msk = datetime.strptime(text, "%Y-%m-%d %H:%M")
        except ValueError:
            await bot.send_message(
                chat_id=chat_id,
                text="❌ Неверный формат. Используйте: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>\n\n"
                     "Пример: <code>2026-05-01 15:30</code>",
                format="html",
            )
            return True  # обработали (валидация не прошла) — дальше не передаём

        now_msk = datetime.utcnow() + timedelta(hours=3)
        if new_time_msk <= now_msk:
            await bot.send_message(
                chat_id=chat_id,
                text="❌ Время должно быть в будущем. Попробуйте ещё раз:",
            )
            return True

        sched_id = user_editing_scheduled_id.pop(user_id, None)
        clear_state(user_id)

        if sched_id:
            db.update_scheduled_time(sched_id, _msk_to_utc(new_time_msk))
            msg = f"✅ Время изменено на {new_time_msk.strftime('%Y-%m-%d %H:%M')} (МСК)"
        else:
            msg = "❌ Ошибка: пост не найден в памяти"

        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        resp = await bot.send_message(chat_id=chat_id, text=msg)
        done_mid = extract_mid(resp)
        if done_mid:
            delete_message_later(bot, done_mid, delay=10)

        return True
