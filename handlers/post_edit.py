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
from datetime import datetime

from handlers import media_pick
from max_api import Markup, MaxDispatcher, Update, btn_callback, inline_keyboard, message_id_of
from handlers.posts import sort_newest_first
from handlers._kb import (
    is_admin, edit_or_send,
    post_preview_kb, post_publish_kb,
)
from database import ORIGIN_ADMIN, db
from state import (
    PostEditStates, set_state, clear_state, in_state,
    user_current_post, user_edited_text,
    user_selected_channels, user_selected_folder_for_publish,
    user_pending_schedule, user_pending_media,
    user_custom_signature,
    user_posts_cache, user_pages,
    user_preview_msg_ids,
)
from utils import clock
from utils.message_text import (admin_html, admin_text, dump_markup, render, signature_preview,
                                signature_too_long)

log = logging.getLogger(__name__)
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


# Сколько символов текста показать в приглашении к правке - как в плане
# автопилота (handlers/autopilot.py, cb_edit).
EDIT_PROMPT_LIMIT = 3500


def _post_screen(post: dict, before: str | Markup, after: str | Markup = "", limit: int = 500) -> Markup:
    """Экран с текстом поста: экранирован, с форматированием админа, первые
    limit символов (#91, #92)."""
    return render(post.get('text'), post.get('text_markup'), before=before, after=after, max_visible=limit)


# ---------------------------------------------------------------------------
# Регистрация
# ---------------------------------------------------------------------------

def register(dp: MaxDispatcher) -> None:

    # ======================================================================
    # ВЕТКА 1: Редактирование текста
    # ======================================================================

    @dp.on_callback("edit_post_text|")
    async def cb_edit_post_text(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        msg_mid = update.message_id

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.")
            return

        set_state(user_id, PostEditStates.waiting_text)

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    # Только текст, как в плане автопилота: админ копирует его
                    # целиком и правит, без шапки, которую пришлось бы вырезать.
                    _post_screen(post, "", limit=EDIT_PROMPT_LIMIT),
                    attachments=[inline_keyboard(
                        [[btn_callback("❌ Отмена", f"cancel_edit_text|{post['id']}")]]
                    )],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("cancel_edit_text|")
    async def cb_cancel_edit_text(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        msg_mid = update.message_id

        clear_state(user_id)
        post = user_current_post.get(user_id)
        chat_id = update.chat_id or user_id

        if post:
            await edit_or_send(
                bot, msg_mid, chat_id,
                _post_screen(post, Markup("📝 <b>Предпросмотр поста</b>\n\n"), "\n\nВыберите действие:"),
                attachments=[inline_keyboard(post_preview_kb(post['id']))],
            )
        else:
            await edit_or_send(bot, msg_mid, chat_id, "❌ Редактирование отменено.")
        await bot.answer_callback(cb_id)

    @dp.on_message(None)
    async def fsm_edit_text(update: Update, bot):
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, PostEditStates.waiting_text):
            return

        text, markup = admin_text(update)
        chat_id = update.chat_id or user_id

        post = user_current_post.get(user_id)
        if not text:
            cancel = [[btn_callback("❌ Отмена", f"cancel_edit_text|{post['id']}")]] if post else [
                [btn_callback("◀ Главное меню", "back_to_main_menu")]]
            await bot.send_message(chat_id=chat_id, text="❌ Текст не может быть пустым. Попробуйте ещё раз:",
                                   attachments=[inline_keyboard(cancel)])
            return True

        if not post:
            clear_state(user_id)
            await bot.send_message(chat_id=chat_id, text="❌ Пост не найден в памяти. Начните заново через /posts.",
                                   attachments=[inline_keyboard([[btn_callback("◀ Главное меню", "back_to_main_menu")]])])
            return True

        clear_state(user_id)
        post['text'] = text
        post['text_markup'] = dump_markup(markup)     # публикация и превью берут его вместе с текстом
        user_current_post[user_id] = post
        user_edited_text[user_id]  = text

        resp = await bot.send_message(
            chat_id=chat_id,
            text=_post_screen(post, Markup("📝 <b>Текст обновлён!</b>\n\n"), "\n\nВыберите действие:"),
            attachments=[inline_keyboard(post_preview_kb(post['id']))],
        )
        new_mid = message_id_of(resp)
        if new_mid:
            user_preview_msg_ids[user_id] = [new_mid]
        return True

    # ======================================================================
    # ВЕТКА 2: Отложенная публикация
    # ======================================================================

    @dp.on_callback("schedule_post|")
    async def cb_schedule_post(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        msg_mid = update.message_id

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.")
            return

        if not user_selected_channels.get(user_id):
            await bot.answer_callback(cb_id, "⚠️ Сначала выберите каналы для публикации.")
            return

        user_pending_schedule[user_id] = {
            'post_id':     post['id'],
            'channel_ids': list(user_selected_channels[user_id]),
            'edited_text': post.get('text'),
            'edited_markup': post.get('text_markup'),
            'image_url':   post.get('image_url'),
            'media_urls':  post.get('media_urls'),
            'media_pick':  post.get('media_pick'),
            'folder_id':   user_selected_folder_for_publish.get(user_id),
        }
        set_state(user_id, PostEditStates.waiting_time)

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    Markup("⏰ Введите дату и время публикации:\n\n"
                    "Формат: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>\n\n"
                    "Пример: <code>2026-05-01 15:30</code>\n\n"
                    "Время московское (UTC+3)."),
                    attachments=[inline_keyboard([[btn_callback("❌ Отмена", f"cancel_schedule|{post['id']}")]])],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("cancel_schedule|")
    async def cb_cancel_schedule(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        msg_mid = update.message_id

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
    async def fsm_schedule_time(update: Update, bot):
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, PostEditStates.waiting_time):
            return

        text    = update.text.strip()
        chat_id = update.chat_id or user_id
        waiting_post = user_pending_schedule.get(user_id, {}).get('post_id')
        cancel = [inline_keyboard([[btn_callback("❌ Отмена", f"cancel_schedule|{waiting_post}")]] if waiting_post
                                  else [[btn_callback("◀ Главное меню", "back_to_main_menu")]])]

        try:
            scheduled_msk = datetime.strptime(text, "%Y-%m-%d %H:%M")
        except ValueError:
            await bot.send_message(chat_id=chat_id,
                                   text=Markup("❌ Неверный формат. Используйте: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>\n\nПример: <code>2026-05-01 15:30</code>"),
                                   attachments=cancel)
            return True

        if scheduled_msk <= clock.msk_now():
            await bot.send_message(chat_id=chat_id, text="❌ Дата и время должны быть в будущем. Попробуйте ещё раз:",
                                   attachments=cancel)
            return True

        scheduled_utc = clock.msk_to_utc(scheduled_msk)
        pending       = user_pending_schedule.pop(user_id, {})
        clear_state(user_id)

        post_id     = pending.get('post_id')
        channel_ids = pending.get('channel_ids', [])

        if not post_id or not channel_ids:
            await bot.send_message(chat_id=chat_id, text="❌ Ошибка: данные поста потеряны. Начните заново через /posts.",
                                   attachments=[inline_keyboard([[btn_callback("◀ Главное меню", "back_to_main_menu")]])])
            return True

        if db.is_post_publishing_now(post_id):
            # Срочная в очереди «Опубликовать все» (или пост уходит по кнопке):
            # второй слот отправил бы его ещё раз (1.1, ревью 06.11).
            await bot.send_message(chat_id=chat_id, text="⏳ Этот пост уже публикуется или стоит в очереди "
                                                         "«Опубликовать все». Отложенная публикация не создана.",
                                   attachments=[inline_keyboard([[btn_callback("◀ К постам", "back_to_posts_list")]])])
            return True

        for channel_id in channel_ids:
            signature = db.get_publish_channel_signature(channel_id)
            db.add_scheduled_post(
                post_id=post_id,
                channel_ids=[channel_id],
                scheduled_at=scheduled_utc,
                text=pending.get('edited_text'),
                text_markup=pending.get('edited_markup'),
                image_url=pending.get('image_url'),
                signature=signature,
                folder_id=pending.get('folder_id'),
                media_list=pending.get('media_urls'),
                media_pick=pending.get('media_pick'),
                origin=ORIGIN_ADMIN,              # время выбрал админ: план его не трогает
            )

        folder_id = pending.get('folder_id')
        user_current_post.pop(user_id, None)
        user_selected_channels.pop(user_id, None)
        user_edited_text.pop(user_id, None)
        user_selected_folder_for_publish.pop(user_id, None)

        if folder_id:
            fresh = db.get_posts(folder_id=folder_id, only_new=True, limit=200)
            if fresh:
                sort_newest_first(fresh)
                user_posts_cache[user_id] = fresh[:100]
                user_pages[user_id] = 0
            else:
                user_posts_cache.pop(user_id, None)
                user_pages.pop(user_id, None)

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
    async def cb_replace_photo(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        msg_mid = update.message_id

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.")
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
                    Markup("📸 Отправьте фото и/или видео (можно несколько, до 10).\n\n"
                    "Когда закончите — нажмите <b>Готово</b>."),
                    attachments=[inline_keyboard([
                        [btn_callback("✅ Готово",  f"done_replace_media|{post['id']}")],
                        [btn_callback("❌ Отмена", f"cancel_replace_photo|{post['id']}")],
                    ])],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ======================================================================
    # ВЕТКА 3б: выбор медиа (1.1) - экран handlers/media_pick.py. Выбор живёт
    # в открытом посте (user_current_post), как остальные правки до
    # публикации; публикация и отложенный пост берут его оттуда.
    # ======================================================================

    async def _open_post(update: Update, bot):
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return None
        post = user_current_post.get(user_id)
        payload = update.callback_data or ""
        if not post or str(post.get('id')) != payload.split("|")[1]:
            await bot.answer_callback(update.callback_id, "⚠️ Эта кнопка устарела — откройте пост заново.")
            return None
        return post

    async def _media_screen(update: Update, bot, post: dict) -> None:
        from utils.post_sender import get_media_urls
        text, kb = media_pick.screen(len(get_media_urls(post)), post.get('media_pick'),
                                     f"post_mp|{post['id']}", f"post_show|{post['id']}")
        await edit_or_send(bot, update.message_id, update.chat_id or update.user_id, text,
                           attachments=[inline_keyboard(kb)])

    @dp.on_callback("post_media|")
    async def cb_post_media(update: Update, bot) -> None:
        post = await _open_post(update, bot)
        if post is None:
            return
        await bot.answer_callback(update.callback_id)
        await _media_screen(update, bot, post)

    @dp.on_callback("post_mp|")
    async def cb_post_media_pick(update: Update, bot) -> None:
        post = await _open_post(update, bot)
        if post is None:
            return
        key = media_pick.key_of(update.callback_data or "")
        if key is not None:
            from utils.media_items import toggle_pick
            from utils.post_sender import get_media_urls
            post['media_pick'] = toggle_pick(post.get('media_pick'), len(get_media_urls(post)), key)
        await bot.answer_callback(update.callback_id)
        await _media_screen(update, bot, post)

    @dp.on_callback("post_show|")
    async def cb_post_show(update: Update, bot) -> None:
        """«К посту»: пост с выбранными медиа, кнопки предпросмотра."""
        post = await _open_post(update, bot)
        if post is None:
            return
        await bot.answer_callback(update.callback_id)
        from handlers.posts import _get_neighbors
        from utils.media_items import apply_pick
        from utils.post_sender import get_media_urls, send_with_media
        user_id, msg_mid = update.user_id, update.message_id
        total = len(get_media_urls(post))
        picked = media_pick.note(post.get('media_pick'), total)
        text = _post_screen(post, Markup("📝 <b>Предпросмотр поста</b>\n\n"),
                            Markup("\n\n{}Выберите действие:").format(f"{picked}\n" if picked else ""))
        prev_id, next_id = _get_neighbors(user_id, post['id'])
        kb_att = inline_keyboard(post_preview_kb(post['id'], prev_id, next_id))

        async def show(attachments):
            return await bot.edit_message(msg_mid, text, attachments=attachments)
        try:
            await send_with_media(bot, apply_pick(get_media_urls(post), post.get('media_pick')), show,
                                  extra=[kb_att])
        except Exception as e:
            log.warning(f"[POST_PREVIEW] post={post['id']} показываю без медиа: {type(e).__name__}: {e}")
            await edit_or_send(bot, msg_mid, update.chat_id or user_id, text, attachments=[kb_att])

    @dp.on_callback("cancel_replace_photo|")
    async def cb_cancel_replace_photo(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        msg_mid = update.message_id

        clear_state(user_id)
        user_pending_media.pop(user_id, None)
        post = user_current_post.get(user_id)
        chat_id = update.chat_id or user_id

        if post:
            await edit_or_send(
                bot, msg_mid, chat_id,
                _post_screen(post, Markup("📝 <b>Предпросмотр поста</b>\n\n"), "\n\nВыберите действие:"),
                attachments=[inline_keyboard(post_preview_kb(post['id']))],
            )
        else:
            await edit_or_send(bot, msg_mid, chat_id, "❌ Замена медиа отменена.")
        await bot.answer_callback(cb_id)

    @dp.on_callback("done_replace_media|")
    async def cb_done_replace_media(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        msg_mid = update.message_id

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            clear_state(user_id)
            user_pending_media.pop(user_id, None)
            await bot.answer_callback(cb_id, "⚠️ Пост не найден — откройте заново.")
            return

        media = user_pending_media.pop(user_id, [])
        clear_state(user_id)

        if not media:
            await bot.answer_callback(cb_id, "⚠️ Вы не отправили ни одного файла.")
            return

        # Сохраняем медиа в посте в памяти. Формат - utils/media_items.py:
        # строка - токен фото, {"type": "video", "token"} - видео без файла.
        # До #48 видео писалось как {"type": "video", "id"}, а отправка искала
        # у видео только путь к файлу - видео из редактора терялось.
        normalized = []
        for m in media:
            if m.get("type") == "video":
                normalized.append({"type": "video", "token": m["token"]})
            else:
                normalized.append(m["token"])   # строка = изображение

        post['media_urls'] = json.dumps(normalized)
        post.pop('media_pick', None)            # выбор был про прежние медиа (1.1)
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
                    _post_screen(post, Markup("📝 <b>Медиа обновлено!</b> ({})\n\n").format(info),
                                 "\n\nВыберите действие:"),
                    attachments=[inline_keyboard(post_preview_kb(post['id']))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_message(None)
    async def fsm_collect_media(update: Update, bot):
        """
        Накапливает медиа от пользователя в буфер user_pending_media.

        В MAX нет типов F.photo / F.video — определяем по вложениям.
        Игнорируем текстовые сообщения (подсказка уже показана в кнопке «Готово»).
        """
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, PostEditStates.waiting_image):
            return

        chat_id     = update.chat_id or user_id
        attachments = update.attachments
        media_atts  = [a for a in attachments if a.get("type") in ("image", "video")]

        post = user_current_post.get(user_id)
        # «Готово» и «Отмена» - и под подсказкой, и под счётчиком: приглашение
        # могло уйти вверх по чату (07.11).
        done_kb = [inline_keyboard([[btn_callback("✅ Готово", f"done_replace_media|{post['id']}")],
                                    [btn_callback("❌ Отмена", f"cancel_replace_photo|{post['id']}")]] if post
                                   else [[btn_callback("◀ Главное меню", "back_to_main_menu")]])]
        if not media_atts:
            # Пользователь написал текст — подсказка
            await bot.send_message(
                chat_id=chat_id,
                text="📸 Отправьте фото или видео. Когда закончите — нажмите кнопку «Готово».",
                attachments=done_kb,
            )
            return True

        buf = user_pending_media.setdefault(user_id, [])

        for att in media_atts:
            if len(buf) >= 10:
                break
            token = (att.get("payload") or {}).get("token")
            if token:
                buf.append({"type": att["type"], "token": token})

        count = len(buf)
        await bot.send_message(
            chat_id=chat_id,
            text=f"📎 Добавлено: {count}/10. Отправьте ещё или нажмите «Готово».",
            attachments=done_kb,
        )

        return True

    # ======================================================================
    # ВЕТКА 4: Кастомная подпись перед публикацией
    # ======================================================================

    @dp.on_callback("edit_post_signature|")
    async def cb_edit_post_signature(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        msg_mid = update.message_id

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.")
            return

        set_state(user_id, PostEditStates.waiting_signature)
        current_sig = user_custom_signature.get(user_id, "")

        if current_sig:
            prompt = (Markup("📝 Текущая подпись:\n") + Markup(current_sig)   # stored as HTML (#28)
                      + Markup("\n\n✍️ Введите новую подпись:"))
        else:
            prompt = ("✍️ Введите подпись для этого поста.\n\n"
                      "💡 Форматирование и ссылки - выделите текст в редакторе MAX.\n\n"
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
    async def cb_use_default_sig(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        msg_mid = update.message_id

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
                    await bot.edit_message(msg_mid, "✅ Стандартная подпись восстановлена.",
                                           attachments=[inline_keyboard([[btn_callback("◀ Главное меню", "back_to_main_menu")]])])
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("cancel_edit_sig|")
    async def cb_cancel_edit_sig(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        msg_mid = update.message_id

        clear_state(user_id)
        post    = user_current_post.get(user_id)
        cur_sig = user_custom_signature.get(user_id)
        sig_line = (f"\n\n📝 Подпись: {signature_preview(cur_sig)}"
                    if cur_sig else "\n\n📝 Подпись: стандартная")
        chat_id = update.chat_id or user_id

        if post:
            await edit_or_send(
                bot, msg_mid, chat_id,
                f"Выберите действие:{sig_line}",
                attachments=[inline_keyboard(post_publish_kb(post['id']))],
            )
        else:
            await edit_or_send(bot, msg_mid, chat_id, "❌ Редактирование подписи отменено.")
        await bot.answer_callback(cb_id)

    @dp.on_message(None)
    async def fsm_receive_signature(update: Update, bot):
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, PostEditStates.waiting_signature):
            return

        # Ссылки и выделения админа сохраняются, как у подписи канала (#28).
        signature = admin_html(update)
        plain     = update.text.strip()
        chat_id   = update.chat_id or user_id

        post = user_current_post.get(user_id)
        cancel = [inline_keyboard([[btn_callback("❌ Отмена", f"cancel_edit_sig|{post['id']}")]] if post
                                  else [[btn_callback("◀ Главное меню", "back_to_main_menu")]])]
        if not plain:
            await bot.send_message(chat_id=chat_id, text="❌ Подпись не может быть пустой. Введите текст или нажмите «Стандартная подпись»:",
                                   attachments=cancel)
            return True
        problem = signature_too_long(signature)
        if problem:
            await bot.send_message(chat_id=chat_id, text=problem, attachments=cancel)
            return True

        clear_state(user_id)
        user_custom_signature[user_id] = signature
        post = user_current_post.get(user_id)

        sig_preview = signature_preview(signature)
        resp = await bot.send_message(
            chat_id=chat_id,
            text=f"✅ Подпись установлена!\n\n📝 {sig_preview}\n\nВыберите действие:",
            attachments=[inline_keyboard(post_publish_kb(post['id']) if post else
                                         [[btn_callback("◀ К постам", "back_to_posts_list")]])],
        )
        new_mid = message_id_of(resp)
        if new_mid:
            user_preview_msg_ids[user_id] = [new_mid]
        return True
