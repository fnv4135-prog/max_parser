# handlers/publish_channels.py
"""
/channels    — просмотр каналов публикации и их подписей.
/add_channel — добавление канала (FSM: ChannelStates).

Важное отличие от TG-версии:
  В Telegram бот мог получить chat.id через get_chat() или по пересланному
  сообщению. В MAX такого нет — администратор вводит числовой chat_id
  канала напрямую. Бот должен быть добавлен в канал как администратор.
"""
import asyncio
import logging
from max_api import MaxDispatcher, btn_callback, inline_keyboard
from handlers._kb import is_admin, extract_mid, build_list_kb, btn_cancel, btn_back, open_menu, show_main
from database import Database
from state import (
    ChannelStates, set_state, clear_state, in_state,
    user_target_folder, user_editing_channel,
)
from utils.delete_utils import delete_message_later

log = logging.getLogger(__name__)
db = Database()


# ---------------------------------------------------------------------------
# Вспомогательные клавиатуры
# ---------------------------------------------------------------------------

def _folders_kb(folders: list, cb_prefix: str, cancel_payload: str) -> list:
    items = [btn_callback(f['name'], f"{cb_prefix}{f['id']}") for f in folders]
    return build_list_kb(items, [btn_cancel(cancel_payload)])


def _channels_list_kb(channels: list, folder_id: int) -> list:
    items = [
        btn_callback(
            f"{ch['channel_name']} ({ch.get('channel_username', '')})",
            f"ch_action_{ch['id']}"
        )
        for ch in channels
    ]
    extra = [
        btn_callback("➕ Добавить канал", f"addch_city_{folder_id}"),
        btn_back("◀ Назад", "back_to_cities_channels"),
    ]
    return build_list_kb(items, extra)


def _ch_action_kb(ch_id: int, folder_id: int) -> list:
    return build_list_kb([], [
        btn_callback("✏️ Изменить подпись", f"ch_sig_{ch_id}"),
        btn_callback("🗑 Удалить канал",     f"ch_del_{ch_id}"),
        btn_back("◀ Назад",                f"ch_list_{folder_id}"),
    ])


def _sig_edit_kb(ch_db_id: int) -> list:
    return build_list_kb([], [
        btn_callback("🗑 Очистить подпись", f"clear_signature_{ch_db_id}"),
        btn_cancel("cancel_signature"),
    ])


def _confirm_del_ch_kb(ch_db_id: int, folder_id: int) -> list:
    return [
        [btn_callback("✅ Да, удалить", f"confirm_del_ch_{ch_db_id}")],
        [btn_callback("❌ Нет",          f"ch_list_{folder_id}")],
    ]


def _get_channel_row(channel_db_id: int) -> dict:
    """Достаём строку канала из БД напрямую."""
    conn = db.get_conn()
    cur  = conn.cursor()
    cur.execute("PRAGMA table_info(publish_channels)")
    cols = [c[1] for c in cur.fetchall()]
    cur.execute("SELECT * FROM publish_channels WHERE id = ?", (channel_db_id,))
    row = cur.fetchone()
    conn.close()
    return dict(zip(cols, row)) if row else None


# ---------------------------------------------------------------------------
# Регистрация
# ---------------------------------------------------------------------------

def register(dp: MaxDispatcher) -> None:

    # ------------------------------------------------------------------
    # /channels — список городов
    # ------------------------------------------------------------------
    @dp.on_message("/channels")
    async def cmd_channels(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        folders = db.get_folders()
        if not folders:
            await open_menu(bot, update, user_id,
                "📭 Нет добавленных городов. Сначала создайте город через /cities.",
                [[btn_cancel("cancel_channels")]])
            return
        if len(folders) == 1:
            folder = folders[0]
            channels = db.get_publish_channels_by_folder(folder['id'])
            text = (f"📢 Каналы для публикации в городе «{folder['name']}»:"
                    if channels else
                    f"📭 В городе «{folder['name']}» нет каналов.\n\nНажмите «➕ Добавить канал»:")
            await open_menu(bot, update, user_id, text, _channels_list_kb(channels, folder['id']))
            return
        await open_menu(bot, update, user_id,
            "🏙 Выберите город для просмотра каналов:",
            _folders_kb(folders, "ch_list_", "cancel_channels"))

    # ------------------------------------------------------------------
    # Список каналов города
    # ------------------------------------------------------------------
    @dp.on_callback("ch_list_")
    async def cb_ch_list(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        folder_id = int(payload.split("_")[2])

        channels = db.get_publish_channels_by_folder(folder_id)
        folder   = db.get_folder_by_id(folder_id)

        text = (
            f"📢 Каналы для публикации в городе «{folder['name']}»:"
            if channels else
            f"📭 В городе «{folder['name']}» нет каналов.\n\nНажмите «➕ Добавить канал»:"
        )

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, text,
                    attachments=[inline_keyboard(_channels_list_kb(channels, folder_id))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Назад к выбору города (каналы)
    # ------------------------------------------------------------------
    @dp.on_callback("back_to_cities_channels")
    async def cb_back_channels(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)

        folders = db.get_folders()
        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, "🏙 Выберите город:",
                    attachments=[inline_keyboard(_folders_kb(folders, "ch_list_", "cancel_channels"))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Меню действий с каналом
    # ------------------------------------------------------------------
    @dp.on_callback("ch_action_")
    async def cb_ch_action(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        ch_db_id = int(payload.split("_")[2])

        ch = _get_channel_row(ch_db_id)
        if not ch:
            await bot.answer_callback(cb_id, "Канал не найден", notification=True)
            return

        folder = db.get_folder_by_id(ch['folder_id'])
        sig_text = ch.get('signature') or "❌ не задана"

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"📢 Канал: {ch['channel_name']}\n"
                    f"👤 Username: {ch.get('channel_username', '')}\n"
                    f"🏙 Город: {folder['name']}\n\n"
                    f"📝 Подпись:\n{sig_text}",
                    attachments=[inline_keyboard(_ch_action_kb(ch_db_id, ch['folder_id']))],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Запрос новой подписи
    # ------------------------------------------------------------------
    @dp.on_callback("ch_sig_")
    async def cb_ch_sig(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        ch_db_id = int(payload.split("_")[2])

        user_editing_channel[user_id] = str(ch_db_id)
        set_state(user_id, ChannelStates.waiting_signature)

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "✍️ Введите текст подписи для этого канала.\n\n"
                    "Подпись добавляется в конец каждого поста.\n\n"
                    "💡 Поддерживается HTML-форматирование:\n"
                    "• <b>Жирный</b>, <i>курсив</i>\n"
                    "• <a href=\"https://example.com\">Ссылки</a>\n"
                    "• @username каналов",
                    attachments=[inline_keyboard(_sig_edit_kb(ch_db_id))],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Очистить подпись (кнопка в меню подписи)
    # ------------------------------------------------------------------
    @dp.on_callback("clear_signature_")
    async def cb_clear_signature(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        ch_db_id = int(payload.split("_")[2])

        clear_state(user_id)
        user_editing_channel.pop(user_id, None)
        db.update_publish_channel_signature(ch_db_id, None)

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try: await bot.edit_message(msg_mid, "✅ Подпись очищена.")
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Отмена редактирования подписи
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_signature")
    async def cb_cancel_signature(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        user_editing_channel.pop(user_id, None)
        await show_main(bot, update, user_id)

    # ------------------------------------------------------------------
    # Удалить канал — подтверждение
    # ------------------------------------------------------------------
    @dp.on_callback("ch_del_")
    async def cb_ch_del_confirm(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        ch_db_id = int(payload.split("_")[2])

        ch = _get_channel_row(ch_db_id)
        if not ch:
            await bot.answer_callback(cb_id, "Канал не найден", notification=True)
            return

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"⚠️ Удалить канал «{ch['channel_name']}» из списка публикации?",
                    attachments=[inline_keyboard(_confirm_del_ch_kb(ch_db_id, ch['folder_id']))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Удалить канал — подтверждено
    # ------------------------------------------------------------------
    @dp.on_callback("confirm_del_ch_")
    async def cb_ch_del_confirmed(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        ch_db_id = int(payload.split("_")[3])

        db.delete_publish_channel(ch_db_id)

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try: await bot.edit_message(msg_mid, "✅ Канал удалён.")
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Закрыть список каналов
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_channels")
    async def cb_cancel_channels(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        await show_main(bot, update, user_id)

    # ------------------------------------------------------------------
    # /add_channel — старт FSM
    # ------------------------------------------------------------------
    @dp.on_message("/add_channel")
    async def cmd_add_channel(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        folders = db.get_folders()
        if not folders:
            await open_menu(bot, update, user_id,
                "📭 Нет добавленных городов. Сначала создайте город через /cities.",
                [[btn_cancel("cancel_add_channel")]])
            return
        await open_menu(bot, update, user_id,
            "🏙 Выберите город, в который добавить канал:",
            _folders_kb(folders, "addch_city_", "cancel_add_channel"))

    # ------------------------------------------------------------------
    # Выбор города → запрос chat_id канала
    # ------------------------------------------------------------------
    @dp.on_callback("addch_city_")
    async def cb_addch_city(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        folder_id = int(payload.split("_")[2])

        user_target_folder[user_id] = folder_id
        set_state(user_id, ChannelStates.waiting_username)

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "📢 Введите числовой <b>chat_id</b> канала MAX.\n\n"
                    "Пример: <code>-1002501421021</code>\n\n"
                    "⚠️ Бот должен быть администратором канала!\n\n"
                    "💡 Как узнать chat_id: добавьте бота в канал, "
                    "затем отправьте любое сообщение в канал — "
                    "chat_id придёт в /updates как <code>recipient.chat_id</code>.",
                    attachments=[inline_keyboard([[btn_cancel("cancel_add_channel")]])],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Отмена добавления канала
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_add_channel")
    async def cb_cancel_add_channel(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        user_target_folder.pop(user_id, None)
        await show_main(bot, update, user_id)

    # ------------------------------------------------------------------
    # FSM: приём chat_id канала
    # ------------------------------------------------------------------
    @dp.on_message(None)
    async def fsm_channel_id(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return

        # FSM: ввод подписи канала
        if in_state(user_id, ChannelStates.waiting_signature):
            signature = bot.extract_text_with_markup(update).strip()
            log.info(f"[SIG] raw body: {update.get('message',{}).get('body',{})}")
            cmd_mid   = bot.extract_message_id(update)
            chat_id   = bot.extract_chat_id(update) or user_id

            ch_db_id_str = user_editing_channel.pop(user_id, None)
            clear_state(user_id)

            if ch_db_id_str:
                db.update_publish_channel_signature(int(ch_db_id_str), signature)

            if cmd_mid:
                try: await bot.delete_message(cmd_mid)
                except Exception: pass

            sig_preview = signature[:80] + "..." if len(signature) > 80 else signature
            resp = await bot.send_message(
                chat_id=chat_id,
                text=f"✅ Подпись сохранена!\n\n📝 {sig_preview}",
                format="html",
            )
            confirm_mid = extract_mid(resp)
            if confirm_mid:
                delete_message_later(bot, confirm_mid, delay=15)
            return True

        # FSM: ввод chat_id нового канала
        if in_state(user_id, ChannelStates.waiting_username):
            raw       = bot.extract_text(update).strip()
            cmd_mid   = bot.extract_message_id(update)
            chat_id   = bot.extract_chat_id(update) or user_id

            # Принимаем только числовой chat_id
            clean = raw.lstrip('-')
            if not clean.isdigit():
                await bot.send_message(
                    chat_id=chat_id,
                    text="❌ Введите числовой chat_id канала.\n\nПример: <code>-1002501421021</code>",
                    format="html",
                )
                return True

            channel_id = raw  # сохраняем как строку (со знаком минус)
            folder_id  = user_target_folder.pop(user_id, None)
            clear_state(user_id)

            # Пробуем получить название канала через API MAX
            channel_name = channel_id
            try:
                chat_info = await bot.get_chat(int(channel_id))
                channel_name = chat_info.get('title') or channel_id
            except Exception:
                pass  # Если не удалось — сохраняем ID как имя

            db.add_publish_channel(
                folder_id=folder_id,
                channel_id=channel_id,
                channel_name=channel_name,
                channel_username=channel_id,
                signature=None,
            )
            folder = db.get_folder_by_id(folder_id)

            if cmd_mid:
                try: await bot.delete_message(cmd_mid)
                except Exception: pass

            resp = await bot.send_message(
                chat_id=chat_id,
                text=(
                    f"✅ Канал добавлен!\n\n"
                    f"📢 ID: {channel_id}\n"
                    f"📛 Название: {channel_name}\n"
                    f"🏙 Город: {folder['name']}\n\n"
                    f"💡 Настройте подпись через /channels"
                ),
            )
            confirm_mid = extract_mid(resp)
            if confirm_mid:
                delete_message_later(bot, confirm_mid, delay=15)
        return None  # не наше состояние
