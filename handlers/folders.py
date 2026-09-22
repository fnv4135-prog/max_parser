# handlers/folders.py
"""
/cities — управление городами (папками).

FSM-состояния: FolderStates.waiting_name, FolderStates.waiting_edit_name
Временные данные: user_editing_folder[user_id] = folder_id
"""
import logging
from max_api import MaxDispatcher, btn_callback, inline_keyboard
from handlers._kb import is_admin, extract_mid, build_list_kb, btn_cancel, btn_back, btn_close, open_menu, show_main
from database import Database
from state import (
    FolderStates, set_state, clear_state, in_state,
    user_editing_folder,
)

log = logging.getLogger(__name__)
db = Database()


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def _cities_kb(folders: list) -> list:
    """Клавиатура списка городов."""
    items = [btn_callback(f['name'], f"city_{f['id']}") for f in folders]
    extra = [
        btn_callback("➕ Добавить город", "add_city"),
        btn_close("cancel_cities"),
    ]
    return build_list_kb(items, extra)


def _city_actions_kb(city_id: int) -> list:
    return build_list_kb([], [
        btn_callback("✏️ Переименовать", f"edit_city_{city_id}"),
        btn_callback("🗑 Удалить",        f"del_city_{city_id}"),
        btn_back("◀ Назад",              "back_to_cities_main"),
    ])


def _confirm_delete_kb(city_id: int) -> list:
    return [
        [btn_callback("✅ Да, удалить", f"confirm_del_city_{city_id}")],
        [btn_callback("❌ Нет",          f"city_{city_id}")],
    ]


def _cancel_kb(payload: str) -> list:
    return [[btn_cancel(payload)]]


# ---------------------------------------------------------------------------
# Регистрация хэндлеров
# ---------------------------------------------------------------------------

def register(dp: MaxDispatcher) -> None:

    # ------------------------------------------------------------------
    # /cities — показать список
    # ------------------------------------------------------------------
    @dp.on_message("/cities")
    async def cmd_cities(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        folders = db.get_folders()
        text = "🏙 Список городов:" if folders else "📭 Нет добавленных городов.\n\nНажмите «➕ Добавить город»:"
        await open_menu(bot, update, user_id, text, _cities_kb(folders))

    # ------------------------------------------------------------------
    # Кнопка «➕ Добавить город»
    # ------------------------------------------------------------------
    @dp.on_callback("add_city")
    async def cb_add_city(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        chat_id = bot.extract_chat_id(update) or user_id
        cb_id = bot.extract_callback_id(update)

        set_state(user_id, FolderStates.waiting_name)

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    message_id=msg_mid,
                    text="✍️ Введите название нового города:",
                    attachments=[inline_keyboard(_cancel_kb("cancel_add_city"))],
                )
            except Exception:
                await bot.send_message(
                    chat_id=chat_id,
                    text="✍️ Введите название нового города:",
                    attachments=[inline_keyboard(_cancel_kb("cancel_add_city"))],
                )
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Кнопка «❌ Отмена» добавления города
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_add_city")
    async def cb_cancel_add_city(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        folders = db.get_folders()
        text = "🏙 Список городов:" if folders else "📭 Нет добавленных городов.\n\nНажмите «➕ Добавить город»:"
        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text, attachments=[inline_keyboard(_cities_kb(folders))])
            except Exception: pass
        try: await bot.answer_callback(bot.extract_callback_id(update))
        except Exception: pass

    # ------------------------------------------------------------------
    # Город — меню действий
    # ------------------------------------------------------------------
    @dp.on_callback("city_")
    async def cb_city_actions(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        city_id = int(payload.split("_")[1])

        city = db.get_folder_by_id(city_id)
        if not city:
            await bot.answer_callback(cb_id, "Город не найден", notification=True)
            return

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"🏙 Город: {city['name']}",
                    attachments=[inline_keyboard(_city_actions_kb(city_id))],
                )
            except Exception:
                pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Переименовать город
    # ------------------------------------------------------------------
    @dp.on_callback("edit_city_")
    async def cb_edit_city_prompt(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        city_id = int(payload.split("_")[2])

        user_editing_folder[user_id] = city_id
        set_state(user_id, FolderStates.waiting_edit_name)

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "✍️ Введите новое название города:",
                    attachments=[inline_keyboard(_cancel_kb("cancel_edit_city"))],
                )
            except Exception:
                pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Кнопка «❌ Отмена» переименования
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_edit_city")
    async def cb_cancel_edit_city(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        user_editing_folder.pop(user_id, None)
        folders = db.get_folders()
        text = "🏙 Список городов:" if folders else "📭 Нет добавленных городов.\n\nНажмите «➕ Добавить город»:"
        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text, attachments=[inline_keyboard(_cities_kb(folders))])
            except Exception: pass
        try: await bot.answer_callback(bot.extract_callback_id(update))
        except Exception: pass

    # ------------------------------------------------------------------
    # Удалить город — подтверждение
    # ------------------------------------------------------------------
    @dp.on_callback("del_city_")
    async def cb_del_city_confirm(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        city_id = int(payload.split("_")[2])

        city = db.get_folder_by_id(city_id)
        if not city:
            await bot.answer_callback(cb_id, "Город не найден", notification=True)
            return

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"⚠️ Удалить город «{city['name']}»?\n\n"
                    "Все его источники и каналы также будут удалены!",
                    attachments=[inline_keyboard(_confirm_delete_kb(city_id))],
                )
            except Exception:
                pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Удалить город — подтверждено
    # ------------------------------------------------------------------
    @dp.on_callback("confirm_del_city_")
    async def cb_del_city_confirmed(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        city_id = int(payload.split("_")[3])

        db.delete_folder(city_id)
        clear_state(user_id)

        msg_mid = bot.extract_message_id(update)
        folders = db.get_folders()
        text = "✅ Город удалён.\n\n🏙 Список городов:" if folders else "✅ Город удалён.\n\n📭 Нет добавленных городов."
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    text,
                    attachments=[inline_keyboard(_cities_kb(folders))],
                )
            except Exception:
                pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Назад к списку городов
    # ------------------------------------------------------------------
    @dp.on_callback("back_to_cities_main")
    async def cb_back_to_cities(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)

        folders = db.get_folders()
        text = "🏙 Список городов:" if folders else "📭 Нет добавленных городов."

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, text,
                    attachments=[inline_keyboard(_cities_kb(folders))],
                )
            except Exception:
                pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Закрыть список городов
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_cities")
    async def cb_cancel_cities(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        await show_main(bot, update, user_id)

    # ------------------------------------------------------------------
    # FSM: ввод названия нового города
    # ------------------------------------------------------------------
    @dp.on_message(None)   # fallback — фильтруем по состоянию внутри
    async def fsm_folder_text(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return

        # waiting_name — добавление города
        if in_state(user_id, FolderStates.waiting_name):
            text = bot.extract_text(update).strip()
            cmd_mid = bot.extract_message_id(update)
            chat_id = bot.extract_chat_id(update) or user_id

            if not text:
                await bot.send_message(chat_id=chat_id, text="❌ Название не может быть пустым. Попробуйте ещё раз:")
                return True

            clear_state(user_id)
            db.add_folder(text)

            if cmd_mid:
                try:
                    await bot.delete_message(cmd_mid)
                except Exception:
                    pass
            await bot.send_message(chat_id=chat_id, text=f"✅ Город «{text}» добавлен!")
            return True

        # waiting_edit_name — переименование
        if in_state(user_id, FolderStates.waiting_edit_name):
            text = bot.extract_text(update).strip()
            cmd_mid = bot.extract_message_id(update)
            chat_id = bot.extract_chat_id(update) or user_id

            if not text:
                await bot.send_message(chat_id=chat_id, text="❌ Название не может быть пустым. Попробуйте ещё раз:")
                return True

            city_id = user_editing_folder.pop(user_id, None)
            clear_state(user_id)

            if city_id:
                db.update_folder_name(city_id, text)

            if cmd_mid:
                try:
                    await bot.delete_message(cmd_mid)
                except Exception:
                    pass
            await bot.send_message(chat_id=chat_id, text=f"✅ Город переименован в «{text}»!")
            return True
