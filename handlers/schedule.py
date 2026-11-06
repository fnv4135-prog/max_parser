# handlers/schedule.py
"""
/scheduled — просмотр отложенных постов по городам.

Действия с постом:
  - Изменить время (FSM: ScheduleEditStates.waiting_new_time)
  - Удалить из расписания

Время хранится в UTC, показывается и вводится в МСК (UTC+3).
"""
import logging
from datetime import datetime

from max_api import Markup, MaxDispatcher, Update, btn_callback, inline_keyboard, message_id_of
from handlers._kb import (is_admin, open_menu, build_list_kb, btn_back, btn_close, city_button, city_kb, grid,
                          show_main, with_note)
from database import db
from state import (
    ScheduleEditStates, set_state, clear_state, in_state,
    user_editing_scheduled_id,
)
from utils import clock
from utils.message_text import render

log = logging.getLogger(__name__)
# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def _parse_dt(raw) -> datetime:
    """Строку или datetime приводит к datetime."""
    if isinstance(raw, str):
        return datetime.strptime(raw[:16], "%Y-%m-%d %H:%M")
    return raw


def _city_buttons(folder_counts: dict) -> list:
    """Города с отложенными постами, в общем порядке городов."""
    return [city_button(f, f"sched_city|{f['id']}", count=folder_counts[f['id']])
            for f in db.get_folders() if f['id'] in folder_counts]


def _cities_kb(folder_counts: dict, total: int) -> list:
    return city_kb(_city_buttons(folder_counts), [
        btn_callback(f"📋 Все ({total})", "sched_city|all"),
        btn_close("close_scheduled_list"),
    ])


def _sched_list_kb(scheduled: list) -> list:
    items = []
    for sch in scheduled:
        sched_time = clock.to_msk(_parse_dt(sch['scheduled_at']))
        time_str = sched_time.strftime("%H:%M")
        date_str = sched_time.strftime("%m-%d")
        if sch.get('is_ad'):
            preview = (sch.get('text') or '')[:20]
            label = f"📢 {date_str} {time_str} | {preview}..."
        else:
            post = db.get_post_by_id(sch['post_id']) if sch.get('post_id') else None
            text = sch.get('text') or (post.get('text') if post else None)    # уйдёт текст слота (правка админа)
            preview = text[:20] if text else "Пост"
            label = f"📰 {date_str} {time_str} | {preview}..."
        items.append(btn_callback(label, f"view_scheduled|{sch['id']}"))
    # Слотов бывает за 30 (план на сегодня и завтра, «Все»): больше столбцов,
    # а не отказ MAX (лимит - 30 рядов, 07.11).
    return grid(items, footer_rows=1, columns=1) + [[btn_back("◀ Назад", "sched_back_to_cities"),
                                                   btn_close("close_scheduled_list")]]


def _sched_post_kb(sched_id: int) -> list:
    return build_list_kb([], [
        btn_callback("🕒 Изменить время", f"edit_sched_time|{sched_id}"),
        btn_callback("🗑 Удалить",         f"confirm_delete_sched|{sched_id}"),
        btn_back("◀ Назад",               "back_to_sched_list"),
        btn_callback("◀ Главное меню", "back_to_main_menu"),
    ])


MENU = "back_to_main_menu"
CANCEL_TIME = "cancel_edit_sched_time"


def _cancel_kb() -> list:
    """Под приглашением ввести время и под ошибкой ввода: выход без /start (07.11)."""
    return [inline_keyboard([[btn_callback("❌ Отмена", CANCEL_TIME)]])]


def _slot_folder(sched_id) -> "int | str":
    sch = db.get_scheduled_by_id(sched_id) if sched_id else None
    return sch['folder_id'] if sch and sch.get('folder_id') else "all"


async def _show_list(bot, mid, folder_id, user_id, chat_id: int = None, note: str | None = None):
    """Рендерит список отложенных постов. mid — редактирует, иначе отправляет (fallback при неудаче edit).
    note - итог действия первой строкой («✅ Пост удалён из расписания»): после
    действия - экран, откуда пришли; ничего не исчезает само (07.11).
    Финальный mid становится рабочим экраном админа (set_screen). Возвращает его."""
    if folder_id == "all":
        scheduled = db.get_all_scheduled()
        title = "Все города"
    else:
        scheduled = db.get_scheduled_by_folder(int(folder_id))
        folder = db.get_folder_by_id(int(folder_id))
        title = folder['name'] if folder else f"Город #{folder_id}"

    if not scheduled:
        text = f"📭 {title}: запланированных постов нет."
        atts = [inline_keyboard([[btn_back("◀ К городам", "sched_back_to_cities")],
                                 [btn_callback("◀ Главное меню", MENU)]])]
    else:
        text = f"📋 {title} — запланировано ({len(scheduled)}):\n\nНажмите на пост для управления."
        atts = [inline_keyboard(_sched_list_kb(scheduled))]
    text = with_note(note, text)

    edited = False
    if mid:
        try:
            await bot.edit_message(mid, text, attachments=atts)
            edited = True
        except Exception:
            pass

    final_mid = mid if edited else None
    if not edited:
        target_chat = chat_id or user_id
        if target_chat:
            resp = await bot.send_message(chat_id=target_chat, text=text, attachments=atts)
            final_mid = message_id_of(resp)

    if final_mid:
        from handlers._kb import set_screen
        await set_screen(bot, user_id, final_mid)        # новое или кнопка на другом сообщении - прежний убрать
    return final_mid


# ---------------------------------------------------------------------------
# Регистрация
# ---------------------------------------------------------------------------

async def _show_scheduled_for_user(bot, update: Update, user_id: int) -> None:
    """Общая логика показа отложенных — вызывается из cmd_scheduled и menu_scheduled."""
    from state import clear_state
    from handlers._kb import open_menu, btn_callback
    clear_state(user_id)
    chat_id = update.chat_id or user_id
    folder_counts = db.get_scheduled_count_by_folder()
    total = sum(folder_counts.values())
    if total == 0:
        await open_menu(bot, update, user_id,
            "📭 Нет запланированных постов.",
            [[btn_callback("◀ Главное меню", "back_to_main_menu")]])
        return
    if len(folder_counts) == 1:
        folder_id = list(folder_counts.keys())[0]
        # Кнопка - правим её сообщение; команда - новый экран внизу чата (1.1).
        target_mid = update.message_id if update.callback_id else None
        await _show_list(bot, target_mid, folder_id, user_id, chat_id=chat_id)
        return
    kb = city_kb(_city_buttons(folder_counts), [btn_callback("◀ Главное меню", "back_to_main_menu")])
    await open_menu(bot, update, user_id, "🏙 Выберите город:", kb)


def register(dp: MaxDispatcher) -> None:

    @dp.on_message("/scheduled")
    async def cmd_scheduled(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        await _show_scheduled_for_user(bot, update, user_id)

    @dp.on_callback("sched_city|")
    async def cb_sched_city(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        folder_id = payload.split("|")[1]
        msg_mid   = update.message_id
        await _show_list(bot, msg_mid, folder_id, user_id)
        await bot.answer_callback(cb_id)

    @dp.on_callback("view_scheduled|")
    async def cb_view_scheduled(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        sched_id = int(payload.split("|")[1])
        msg_mid  = update.message_id

        sch = db.get_scheduled_by_id(sched_id)
        if not sch:
            await bot.answer_callback(cb_id, "Пост не найден")
            return

        user_editing_scheduled_id[user_id] = sched_id

        sched_msk = clock.to_msk(_parse_dt(sch['scheduled_at']))

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    render(sch.get('text') or "Без текста", sch.get('text_markup') if sch.get('text') else None,
                           before=f"📋 Отложенный пост\n\n"
                                  f"📅 Время (МСК): {sched_msk.strftime('%Y-%m-%d %H:%M')}\n"
                                  f"📢 Каналов: {len(sch['channel_ids'])}\n\n"
                                  f"📝 Текст:\n",
                           max_visible=200),
                    attachments=[inline_keyboard(_sched_post_kb(sched_id))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("edit_sched_time|")
    async def cb_edit_sched_time(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        sched_id = int(payload.split("|")[1])
        msg_mid  = update.message_id

        user_editing_scheduled_id[user_id] = sched_id
        set_state(user_id, ScheduleEditStates.waiting_new_time)

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    Markup("⏰ Введите новое время публикации:\n\n"
                    "Формат: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>\n\n"
                    "Пример: <code>2026-05-01 15:30</code>\n\n"
                    "Время московское (UTC+3)."),
                    attachments=[inline_keyboard(
                        [[btn_callback("❌ Отмена", "cancel_edit_sched_time")]]
                    )],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("cancel_edit_sched_time")
    async def cb_cancel_edit_sched_time(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        msg_mid = update.message_id
        clear_state(user_id)
        folder_id = _slot_folder(user_editing_scheduled_id.pop(user_id, None))
        await bot.answer_callback(cb_id)
        await _show_list(bot, msg_mid, folder_id, user_id, chat_id=update.chat_id, note="❌ Время не изменено.")

    @dp.on_callback("confirm_delete_sched|")
    async def cb_confirm_delete(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        sched_id = int(payload.split("|")[1])
        msg_mid  = update.message_id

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
    async def cb_delete_scheduled(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        sched_id = int(payload.split("|")[1])
        msg_mid  = update.message_id

        folder_id = _slot_folder(sched_id)
        removed = db.cancel_scheduled(sched_id)
        user_editing_scheduled_id.pop(user_id, None)
        # Слот мог уйти, пока админ подтверждал: тогда пост уже в канале (#81).
        note = ("✅ Пост удалён из расписания." if removed
                else "⚠️ Пост уже отправлен или отправляется - из расписания не удалён.")
        await bot.answer_callback(cb_id, note)
        # Обратно к списку города (07.11, жалоба заказчика: сообщение исчезало
        # через 3 с, и приходилось нажимать /start).
        await _show_list(bot, msg_mid, folder_id, user_id, chat_id=update.chat_id, note=note)

    @dp.on_callback("back_to_sched_list")
    async def cb_back_to_sched_list(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        msg_mid = update.message_id
        await _show_list(bot, msg_mid, _slot_folder(user_editing_scheduled_id.get(user_id)), user_id)
        await bot.answer_callback(cb_id)

    @dp.on_callback("sched_back_to_cities")
    async def cb_sched_back_to_cities(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        msg_mid = update.message_id

        folder_counts = db.get_scheduled_count_by_folder()
        total = sum(folder_counts.values())

        if total == 0:
            await open_menu(bot, update, user_id, "📭 Нет запланированных постов.",
                            [[btn_callback("◀ Главное меню", MENU)]])
            return

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"📋 Запланированных: {total}\n\nВыберите город:",
                    attachments=[inline_keyboard(_cities_kb(folder_counts, total))],
                )
            except Exception as e:
                log.error(f"[SCHED] список городов: экран не обновился: {e}")
        await bot.answer_callback(cb_id)

    @dp.on_callback("close_scheduled_list")
    async def cb_close_sched(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        # «Закрыть» - в главное меню, как везде (07.11: сообщение удалялось, и
        # до меню было не добраться без /start).
        clear_state(user_id)
        await show_main(bot, update, user_id)

    # ------------------------------------------------------------------
    # FSM: приём нового времени
    # ------------------------------------------------------------------
    @dp.on_message(None)
    async def fsm_new_sched_time(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return

        if not in_state(user_id, ScheduleEditStates.waiting_new_time):
            return   # не наше — не возвращаем True, передаём следующему

        text    = update.text.strip()
        chat_id = update.chat_id or user_id

        try:
            new_time_msk = datetime.strptime(text, "%Y-%m-%d %H:%M")
        except ValueError:
            await bot.send_message(
                chat_id=chat_id,
                text=Markup("❌ Неверный формат. Используйте: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>\n\n"
                     "Пример: <code>2026-05-01 15:30</code>"),
                attachments=_cancel_kb(),
            )
            return True  # обработали (валидация не прошла) — дальше не передаём

        if new_time_msk <= clock.msk_now():
            await bot.send_message(
                chat_id=chat_id,
                text="❌ Время должно быть в будущем. Попробуйте ещё раз:",
                attachments=_cancel_kb(),
            )
            return True

        sched_id = user_editing_scheduled_id.pop(user_id, None)
        clear_state(user_id)

        folder_id = _slot_folder(sched_id)
        if sched_id and not db.update_scheduled_time(sched_id, clock.msk_to_utc(new_time_msk)):
            msg = "⚠️ Пост уже отправлен, отправляется или удалён - время не изменено."
        elif sched_id:
            msg = f"✅ Время изменено на {new_time_msk.strftime('%Y-%m-%d %H:%M')} (МСК)"
        else:
            msg = "❌ Ошибка: пост не найден в памяти"
        # Итог - на списке города новым сообщением внизу (ввод был сообщением);
        # прежний экран убирает set_screen (07.11).
        await _show_list(bot, None, folder_id, user_id, chat_id=chat_id, note=msg)

        return True
