# handlers/post_edit.py
"""
Редактирование поста перед публикацией.

Четыре независимых FSM-ветки, каждая со своим состоянием:

  waiting_text      — правка текста поста
  waiting_time      — ввод времени отложенной публикации
  waiting_image     — замена медиа (накопление фото/видео)
  waiting_signature — ввод кастомной подписи для этого поста

Все ветки регистрируются здесь. Модуль регистрируется ПЕРВЫМ в main.py,
чтобы FSM-хэндлеры (on_message None) перехватывались раньше posts.py.

Зависимости из state.py:
  user_current_post              — открытый пост
  user_edited_text               — актуальный текст (может отличаться от БД)
  user_selected_channels         — выбранные каналы (заполняется в post_channels.py)
  user_selected_folder_for_publish
  user_pending_schedule          — данные для waiting_time
  user_pending_media             — буфер медиа для waiting_image
  user_custom_signature          — кастомная подпись для этого поста
  user_posts_cache / user_pages  — обновляются после планирования
  user_preview_msg_ids           — трекинг сообщений для cleanup
"""
import json
import logging
from datetime import datetime, timedelta

from max_api import MaxDispatcher, btn_callback, inline_keyboard
from handlers._kb import (
    is_admin, extract_mid,
    post_preview_kb, post_publish_kb,
)
from database import Database
from state import (
    PostEditStates, set_state, clear_state, in_state,
    user_current_post, user_edited_text,
    user_selected_channels, user_selected_folder_for_publish,
    user_pending_schedule, user_pending_media,
    user_custom_signature,
    user_posts_cache, user_pages,
    user_preview_msg_ids,
)
from utils.delete_utils import delete_message_later

log = logging.getLogger(__name__)
db = Database()


# ---------------------------------------------------------------------------
# Общие вспомогательные функции
# ---------------------------------------------------------------------------

def _validate_post_id(callback_data: str, current_post: dict) -> bool:
    """
    Проверяет что post_id в callback совпадает с текущим открытым постом.
    Защита от нажатия на кнопки старых сообщений.
    """
    try:
        btn_post_id = int(callback_data.split("|")[-1])
    except (ValueError, IndexError):
        return False
    return current_post is not None and current_post.get('id') == btn_post_id


def _text_preview(text: str, limit: int = 500) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "..."


# ---------------------------------------------------------------------------
# Регистрация
# ---------------------------------------------------------------------------

def register(dp: MaxDispatcher) -> None:

    # ======================================================================
    # ВЕТКА 1: Редактирование текста
    # ======================================================================

    @dp.on_callback("edit_post_text|")
    async def cb_edit_post_text(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.", notification=True)
            return

        set_state(user_id, PostEditStates.waiting_text)

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"✍️ Введите новый текст поста.\n\n"
                    f"Текущий текст:\n{_text_preview(post.get('text') or '', 2000)}",
                    attachments=[inline_keyboard(
                        [[btn_callback("❌ Отмена", f"cancel_edit_text|{post['id']}")]]
                    )],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("cancel_edit_text|")
    async def cb_cancel_edit_text(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        clear_state(user_id)
        post = user_current_post.get(user_id)

        if msg_mid:
            try:
                if post:
                    await bot.edit_message(
                        msg_mid,
                        f"📝 <b>Предпросмотр поста</b>\n\n{_text_preview(post.get('text') or '')}\n\nВыберите действие:",
                        attachments=[inline_keyboard(post_preview_kb(post['id']))],
                        format="html",
                    )
                else:
                    await bot.edit_message(msg_mid, "❌ Редактирование отменено.")
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_message(None)
    async def fsm_edit_text(update: dict, bot):
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, PostEditStates.waiting_text):
            return

        text    = bot.extract_text(update).strip()
        cmd_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        if not text:
            await bot.send_message(chat_id=chat_id, text="❌ Текст не может быть пустым. Попробуйте ещё раз:")
            return True

        post = user_current_post.get(user_id)
        if not post:
            clear_state(user_id)
            await bot.send_message(chat_id=chat_id, text="❌ Пост не найден в памяти. Начните заново через /posts.")
            return True

        clear_state(user_id)
        post['text'] = text
        user_current_post[user_id] = post
        user_edited_text[user_id]  = text

        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        resp = await bot.send_message(
            chat_id=chat_id,
            text=f"📝 <b>Текст обновлён!</b>\n\n{_text_preview(text)}\n\nВыберите действие:",
            attachments=[inline_keyboard(post_preview_kb(post['id']))],
            format="html",
        )
        new_mid = extract_mid(resp)
        if new_mid:
            user_preview_msg_ids[user_id] = [new_mid]
        return True

    # ======================================================================
    # ВЕТКА 2: Отложенная публикация
    # ======================================================================

    @dp.on_callback("schedule_post|")
    async def cb_schedule_post(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.", notification=True)
            return

        if not user_selected_channels.get(user_id):
            await bot.answer_callback(cb_id, "⚠️ Сначала выберите каналы для публикации.", notification=True)
            return

        user_pending_schedule[user_id] = {
            'post_id':     post['id'],
            'channel_ids': list(user_selected_channels[user_id]),
            'edited_text': post.get('text'),
            'image_url':   post.get('image_url'),
            'media_urls':  post.get('media_urls'),
            'folder_id':   user_selected_folder_for_publish.get(user_id),
        }
        set_state(user_id, PostEditStates.waiting_time)

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "⏰ Введите дату и время публикации:\n\n"
                    "Формат: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>\n\n"
                    "Пример: <code>2026-05-01 15:30</code>\n\n"
                    "Время московское (UTC+3).",
                    attachments=[inline_keyboard([[btn_callback("❌ Отмена", f"cancel_schedule|{post['id']}")]])],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("cancel_schedule|")
    async def cb_cancel_schedule(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        clear_state(user_id)
        user_pending_schedule.pop(user_id, None)
        post = user_current_post.get(user_id)

        if msg_mid:
            try:
                if post:
                    await bot.edit_message(msg_mid, "Выберите действие:",
                                           attachments=[inline_keyboard(post_publish_kb(post['id']))])
                else:
                    await bot.edit_message(msg_mid, "❌ Отложенная публикация отменена.",
                                           attachments=[inline_keyboard([[btn_callback("◀ К постам", "back_to_posts_list")]])])
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_message(None)
    async def fsm_schedule_time(update: dict, bot):
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, PostEditStates.waiting_time):
            return

        text    = bot.extract_text(update).strip()
        cmd_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        try:
            scheduled_msk = datetime.strptime(text, "%Y-%m-%d %H:%M")
        except ValueError:
            await bot.send_message(chat_id=chat_id,
                                   text="❌ Неверный формат. Используйте: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>\n\nПример: <code>2026-05-01 15:30</code>",
                                   format="html")
            return True

        if scheduled_msk <= datetime.utcnow() + timedelta(hours=3):
            await bot.send_message(chat_id=chat_id, text="❌ Дата и время должны быть в будущем. Попробуйте ещё раз:")
            return True

        scheduled_utc = scheduled_msk - timedelta(hours=3)
        pending       = user_pending_schedule.pop(user_id, {})
        clear_state(user_id)

        post_id     = pending.get('post_id')
        channel_ids = pending.get('channel_ids', [])

        if not post_id or not channel_ids:
            await bot.send_message(chat_id=chat_id, text="❌ Ошибка: данные поста потеряны. Начните заново через /posts.")
            return True

        for channel_id in channel_ids:
            signature = db.get_publish_channel_signature(channel_id)
            db.add_scheduled_post(
                post_id=post_id,
                channel_ids=[channel_id],
                scheduled_at=scheduled_utc,
                text=pending.get('edited_text'),
                image_url=pending.get('image_url'),
                signature=signature,
                folder_id=pending.get('folder_id'),
                media_list=pending.get('media_urls'),
            )

        folder_id = pending.get('folder_id')
        user_current_post.pop(user_id, None)
        user_selected_channels.pop(user_id, None)
        user_edited_text.pop(user_id, None)
        user_selected_folder_for_publish.pop(user_id, None)

        if folder_id:
            fresh = db.get_posts(folder_id=folder_id, only_new=True, limit=200)
            if fresh:
                fresh.sort(key=lambda p: p.get('published_at') or datetime.min, reverse=True)
                user_posts_cache[user_id] = fresh[:100]
                user_pages[user_id] = 0
            else:
                user_posts_cache.pop(user_id, None)
                user_pages.pop(user_id, None)

        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        await bot.send_message(
            chat_id=chat_id,
            text=(f"✅ Пост запланирован!\n\n"
                  f"📅 Время: {scheduled_msk.strftime('%Y-%m-%d %H:%M')} (МСК)\n"
                  f"📢 Каналов: {len(channel_ids)}"),
            attachments=[inline_keyboard([[btn_callback("◀ К постам", "back_to_posts_list")]])],
        )
        return True

    # ======================================================================
    # ВЕТКА 3: Замена медиа
    # ======================================================================

    @dp.on_callback("replace_photo|")
    async def cb_replace_photo(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.", notification=True)
            return

        # Сбрасываем буфер медиа
        user_pending_media[user_id] = []
        set_state(user_id, PostEditStates.waiting_image)

        # Удаляем «⏳ Загружаю пост...» если оно висит отдельным сообщением
        from state import user_list_msg_id
        list_mid = user_list_msg_id.pop(user_id, None)
        if list_mid and str(list_mid) != str(msg_mid):
            try: await bot.delete_message(str(list_mid))
            except Exception: pass

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "📸 Отправьте фото и/или видео (можно несколько, до 10).\n\n"
                    "Когда закончите — нажмите <b>Готово</b>.",
                    attachments=[inline_keyboard([
                        [btn_callback("✅ Готово",  f"done_replace_media|{post['id']}")],
                        [btn_callback("❌ Отмена", f"cancel_replace_photo|{post['id']}")],
                    ])],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("cancel_replace_photo|")
    async def cb_cancel_replace_photo(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        clear_state(user_id)
        user_pending_media.pop(user_id, None)
        post = user_current_post.get(user_id)

        if msg_mid:
            try:
                if post:
                    await bot.edit_message(
                        msg_mid,
                        f"📝 <b>Предпросмотр поста</b>\n\n{_text_preview(post.get('text') or '')}\n\nВыберите действие:",
                        attachments=[inline_keyboard(post_preview_kb(post['id']))],
                        format="html",
                    )
                else:
                    await bot.edit_message(msg_mid, "❌ Замена медиа отменена.")
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("done_replace_media|")
    async def cb_done_replace_media(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            clear_state(user_id)
            user_pending_media.pop(user_id, None)
            await bot.answer_callback(cb_id, "⚠️ Пост не найден — откройте заново.", notification=True)
            return

        media = user_pending_media.pop(user_id, [])
        clear_state(user_id)

        if not media:
            await bot.answer_callback(cb_id, "⚠️ Вы не отправили ни одного файла.", notification=True)
            return

        # Сохраняем медиа в посте в памяти.
        # Формат media_urls совместим с post_sender.get_media_urls():
        # строки — фото-токены, dict {"type":"video","id":token} — видео.
        normalized = []
        for m in media:
            if m.get("type") == "video":
                normalized.append({"type": "video", "id": m["token"]})
            else:
                normalized.append(m["token"])   # строка = изображение

        post['media_urls'] = json.dumps(normalized)
        # image_url = первое фото (для превью в списке постов)
        first_photo = next((m for m in normalized if isinstance(m, str)), None)
        if first_photo:
            post['image_url'] = first_photo
        user_current_post[user_id] = post

        count_photo = sum(1 for m in normalized if isinstance(m, str))
        count_video = sum(1 for m in normalized if isinstance(m, dict))
        info_parts  = []
        if count_photo:
            info_parts.append(f"🖼 {count_photo} фото")
        if count_video:
            info_parts.append(f"🎬 {count_video} видео")
        info = ", ".join(info_parts)

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"📝 <b>Медиа обновлено!</b> ({info})\n\n{_text_preview(post.get('text') or '')}\n\nВыберите действие:",
                    attachments=[inline_keyboard(post_preview_kb(post['id']))],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_message(None)
    async def fsm_collect_media(update: dict, bot):
        """
        Накапливает медиа от пользователя в буфер user_pending_media.

        В MAX нет типов F.photo / F.video — определяем по вложениям.
        Игнорируем текстовые сообщения (подсказка уже показана в кнопке «Готово»).
        """
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, PostEditStates.waiting_image):
            return

        chat_id     = bot.extract_chat_id(update) or user_id
        cmd_mid     = bot.extract_message_id(update)
        attachments = bot.extract_attachments(update)
        media_atts  = [a for a in attachments if a.get("type") in ("image", "video")]

        if not media_atts:
            # Пользователь написал текст — подсказка
            await bot.send_message(
                chat_id=chat_id,
                text="📸 Отправьте фото или видео. Когда закончите — нажмите кнопку «Готово».",
            )
            return True

        buf = user_pending_media.setdefault(user_id, [])
        post = user_current_post.get(user_id)

        for att in media_atts:
            if len(buf) >= 10:
                break
            token = (att.get("payload") or {}).get("token")
            if token:
                buf.append({"type": att["type"], "token": token})

        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        count = len(buf)
        resp  = await bot.send_message(
            chat_id=chat_id,
            text=f"📎 Добавлено: {count}/10. Отправьте ещё или нажмите «Готово».",
        )
        confirm_mid = extract_mid(resp)
        if confirm_mid:
            delete_message_later(bot, confirm_mid, delay=4)

        return True

    # ======================================================================
    # ВЕТКА 4: Кастомная подпись перед публикацией
    # ======================================================================

    @dp.on_callback("edit_post_signature|")
    async def cb_edit_post_signature(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.", notification=True)
            return

        set_state(user_id, PostEditStates.waiting_signature)
        current_sig = user_custom_signature.get(user_id, "")

        if current_sig:
            prompt = f"📝 Текущая подпись:\n{current_sig}\n\n✍️ Введите новую подпись:"
        else:
            prompt = ("✍️ Введите подпись для этого поста.\n\n"
                      "💡 Поддерживается HTML-форматирование и ссылки.\n\n"
                      "По умолчанию используется подпись из настроек канала.")

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    prompt,
                    attachments=[inline_keyboard([
                        [btn_callback("🔄 Стандартная подпись", f"use_default_sig|{post['id']}")],
                        [btn_callback("❌ Отмена",               f"cancel_edit_sig|{post['id']}")],
                    ])],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("use_default_sig|")
    async def cb_use_default_sig(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        clear_state(user_id)
        user_custom_signature.pop(user_id, None)  # убираем кастомную → будет стандартная
        post = user_current_post.get(user_id)

        if msg_mid:
            try:
                if post:
                    await bot.edit_message(
                        msg_mid,
                        "✅ Будет использована стандартная подпись из настроек канала.\n\nВыберите действие:",
                        attachments=[inline_keyboard(post_publish_kb(post['id']))],
                    )
                else:
                    await bot.edit_message(msg_mid, "✅ Стандартная подпись восстановлена.")
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("cancel_edit_sig|")
    async def cb_cancel_edit_sig(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        clear_state(user_id)
        post    = user_current_post.get(user_id)
        cur_sig = user_custom_signature.get(user_id)
        sig_line = (f"\n\n📝 Подпись: {cur_sig[:50]}{'...' if len(cur_sig) > 50 else ''}"
                    if cur_sig else "\n\n📝 Подпись: стандартная")

        if msg_mid:
            try:
                if post:
                    await bot.edit_message(
                        msg_mid,
                        f"Выберите действие:{sig_line}",
                        attachments=[inline_keyboard(post_publish_kb(post['id']))],
                    )
                else:
                    await bot.edit_message(msg_mid, "❌ Редактирование подписи отменено.")
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_message(None)
    async def fsm_receive_signature(update: dict, bot):
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, PostEditStates.waiting_signature):
            return

        signature = bot.extract_text(update).strip()
        cmd_mid   = bot.extract_message_id(update)
        chat_id   = bot.extract_chat_id(update) or user_id

        if not signature:
            await bot.send_message(chat_id=chat_id, text="❌ Подпись не может быть пустой. Введите текст или нажмите «Стандартная подпись»:")
            return True

        clear_state(user_id)
        user_custom_signature[user_id] = signature
        post = user_current_post.get(user_id)

        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        sig_preview = signature[:50] + ("..." if len(signature) > 50 else "")
        resp = await bot.send_message(
            chat_id=chat_id,
            text=f"✅ Подпись установлена!\n\n📝 {sig_preview}\n\nВыберите действие:",
            attachments=[inline_keyboard(post_publish_kb(post['id']) if post else
                                         [[btn_callback("◀ К постам", "back_to_posts_list")]])],
        )
        new_mid = extract_mid(resp)
        if new_mid:
            user_preview_msg_ids[user_id] = [new_mid]
        return True
