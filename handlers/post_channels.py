# handlers/post_channels.py
"""
Выбор каналов для публикации и финальная публикация поста.

Flow:
  choose_publish_city|{pid}  → выбор города
  pub_city|{fid}|{pid}       → список каналов с toggle
  pub_ch|{ch_id}|{pid}       → переключить канал (✅/⬜)
  pub_ch_done|{pid}          → каналы выбраны → меню действий
  publish_now|{pid}          → опубликовать сейчас
  cancel_publish|{pid}       → отмена
  back_to_posts_after_publish → вернуться к списку постов

Также здесь: ловушки для «устаревших» кнопок без post_id.

Зависимости:
  user_current_post              — текущий открытый пост
  user_selected_channels         — Set[str] выбранных channel_id
  user_selected_folder_for_publish
  user_custom_signature          — кастомная подпись (или None → из настроек канала)
  user_edited_text
  user_posts_cache / user_pages  — обновляются после публикации
  user_preview_msg_ids           — для cleanup при публикации
  user_list_msg_id               — для cleanup при публикации
"""
import logging
from datetime import datetime

from max_api import MaxDispatcher, btn_callback, inline_keyboard
from handlers._kb import is_admin, extract_mid, build_list_kb, post_publish_kb, post_restart_kb
from database import Database
from state import (
    clear_state,
    user_current_post, user_edited_text,
    user_selected_channels, user_selected_folder_for_publish,
    user_custom_signature, user_pending_schedule,
    user_posts_cache, user_pages,
    user_preview_msg_ids, user_list_msg_id,
)
from utils.post_sender import send_post
from utils.delete_utils import delete_message_later
from handlers.post_edit import _validate_post_id, _text_preview

log = logging.getLogger(__name__)
db = Database()


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def _channels_kb(channels: list, selected: set, post_id: int) -> list:
    """Toggle-клавиатура каналов с пометкой выбранных."""
    items = [
        btn_callback(
            f"{'✅' if ch['channel_id'] in selected else '⬜'} {ch['channel_name']}",
            f"pub_ch|{ch['channel_id']}|{post_id}",
        )
        for ch in channels
    ]
    extra = [
        btn_callback("✅ Готово",  f"pub_ch_done|{post_id}"),
        btn_callback("❌ Отмена", f"cancel_publish|{post_id}"),
    ]
    return build_list_kb(items, extra)


def _sig_line(user_id: int) -> str:
    """Строка с текущей подписью для отображения в меню действий."""
    sig = user_custom_signature.get(user_id)
    if sig:
        preview = sig[:50] + ("..." if len(sig) > 50 else "")
        return f"\n\n📝 Подпись: {preview}"
    return "\n\n📝 Подпись: стандартная (из настроек канала)"


async def _cleanup_post_messages(bot, chat_id: int, user_id: int,
                                  except_mid: str = None) -> None:
    """
    Удаляет все сообщения текущей сессии просмотра поста:
    медиа-превью и само сообщение со списком.
    except_mid — не удалять это сообщение (переиспользуем для результата).
    """
    for mid in user_preview_msg_ids.pop(user_id, []):
        if str(mid) == str(except_mid):
            continue
        try: await bot.delete_message(str(mid))
        except Exception: pass

    list_mid = user_list_msg_id.pop(user_id, None)
    if list_mid and str(list_mid) != str(except_mid):
        try: await bot.delete_message(str(list_mid))
        except Exception: pass


# ---------------------------------------------------------------------------
# Регистрация
# ---------------------------------------------------------------------------

def register(dp: MaxDispatcher) -> None:

    # ------------------------------------------------------------------
    # Шаг 1: выбор города для публикации
    # ------------------------------------------------------------------
    @dp.on_callback("choose_publish_city|")
    async def cb_choose_city(update: dict, bot) -> None:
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

        folders = db.get_folders()
        if not folders:
            if msg_mid:
                try: await bot.edit_message(msg_mid, "📭 Нет добавленных городов. Создайте город через /cities.")
                except Exception: pass
            await bot.answer_callback(cb_id)
            return

        items = [btn_callback(f['name'], f"pub_city|{f['id']}|{post['id']}") for f in folders]
        extra = [btn_callback("❌ Отмена", f"cancel_publish|{post['id']}")]
        kb    = build_list_kb(items, extra)

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "🏙 Выберите город для публикации:",
                    attachments=[inline_keyboard(kb)],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Шаг 2: список каналов выбранного города
    # ------------------------------------------------------------------
    @dp.on_callback("pub_city|")
    async def cb_pub_city(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)

        # payload: "pub_city|{folder_id}|{post_id}"
        parts     = payload.split("|")
        folder_id = int(parts[1])
        post      = user_current_post.get(user_id)

        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.", notification=True)
            return

        channels = db.get_publish_channels_by_folder(folder_id)
        if not channels:
            await bot.answer_callback(cb_id, "📭 В этом городе нет каналов. Добавьте через /add_channel.", notification=True)
            return

        user_selected_folder_for_publish[user_id] = folder_id
        user_selected_channels[user_id] = set()   # сбрасываем старый выбор

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "Выберите каналы для публикации:",
                    attachments=[inline_keyboard(
                        _channels_kb(channels, set(), post['id'])
                    )],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Шаг 3: toggle канала
    # ------------------------------------------------------------------
    @dp.on_callback("pub_ch|")
    async def cb_pub_ch_toggle(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)

        # payload: "pub_ch|{channel_id}|{post_id}"
        parts      = payload.split("|")
        channel_id = parts[1]
        post       = user_current_post.get(user_id)

        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.", notification=True)
            return

        selected = user_selected_channels.setdefault(user_id, set())
        if channel_id in selected:
            selected.discard(channel_id)
        else:
            selected.add(channel_id)

        folder_id = user_selected_folder_for_publish.get(user_id)
        channels  = db.get_publish_channels_by_folder(folder_id) if folder_id else []

        # Перерисовываем клавиатуру с новыми отметками.
        # В MAX нет edit_reply_markup — редактируем всё сообщение.
        if msg_mid and channels:
            try:
                await bot.edit_message(
                    msg_mid,
                    "Выберите каналы для публикации:",
                    attachments=[inline_keyboard(
                        _channels_kb(channels, selected, post['id'])
                    )],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Шаг 4: каналы выбраны → меню действий
    # ------------------------------------------------------------------
    @dp.on_callback("pub_ch_done|")
    async def cb_pub_ch_done(update: dict, bot) -> None:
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
            await bot.answer_callback(cb_id, "⚠️ Выберите хотя бы один канал.", notification=True)
            return

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"Выберите действие:{_sig_line(user_id)}",
                    attachments=[inline_keyboard(post_publish_kb(post['id']))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Публикация сейчас
    # ------------------------------------------------------------------
    @dp.on_callback("publish_now|")
    async def cb_publish_now(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.", notification=True)
            return

        selected = user_selected_channels.get(user_id, set())
        if not selected:
            await bot.answer_callback(cb_id, "⚠️ Каналы не выбраны.", notification=True)
            return

        # Сразу отвечаем на callback — иначе MAX покажет «loading» на кнопке
        await bot.answer_callback(cb_id)

        # Удаляем превью-сообщения (медиа + кнопки) кроме текущего
        await _cleanup_post_messages(bot, chat_id, user_id, except_mid=msg_mid)

        # Показываем индикатор
        if msg_mid:
            try: await bot.edit_message(msg_mid, "⏳ Публикую...", attachments=[])
            except Exception: pass

        custom_sig = user_custom_signature.get(user_id)
        success, errors = [], []

        for channel_id in selected:
            # Подпись: кастомная если задана, иначе из настроек канала
            signature = custom_sig if custom_sig is not None else db.get_publish_channel_signature(channel_id)
            try:
                ok = await send_post(bot, int(channel_id), post, signature=signature)
                if ok:
                    success.append(channel_id)
                    db.mark_as_posted(post['id'])
                    db.add_to_history(post['id'], channel_id)
                else:
                    errors.append(str(channel_id))
            except Exception as e:
                log.error(f"[PUBLISH] Ошибка в канал {channel_id}: {e}")
                errors.append(str(channel_id))

        # Очищаем сессию
        folder_id = user_selected_folder_for_publish.get(user_id)
        user_current_post.pop(user_id, None)
        user_selected_channels.pop(user_id, None)
        user_edited_text.pop(user_id, None)
        user_custom_signature.pop(user_id, None)

        # Обновляем кэш постов (опубликованный пост должен исчезнуть из списка)
        if folder_id:
            fresh = db.get_posts(folder_id=folder_id, only_new=True, limit=200)
            if fresh:
                fresh.sort(key=lambda p: p.get('published_at') or datetime.min, reverse=True)
                user_posts_cache[user_id] = fresh[:100]
                user_pages[user_id] = 0
            else:
                user_posts_cache.pop(user_id, None)
                user_pages.pop(user_id, None)

        result = f"✅ Опубликовано в {len(success)} канал(ов)."
        if errors:
            result += f"\n❌ Ошибки в каналах: {', '.join(errors)}"

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    result,
                    attachments=[inline_keyboard(
                        [[btn_callback("◀ Вернуться к постам", "back_to_posts_after_publish")]]
                    )],
                )
            except Exception: pass

    # ------------------------------------------------------------------
    # Вернуться к постам после публикации
    # ------------------------------------------------------------------
    @dp.on_callback("back_to_posts_after_publish")
    async def cb_back_after_publish(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        folder_id = user_selected_folder_for_publish.get(user_id)
        posts     = []

        if folder_id:
            posts = db.get_posts(folder_id=folder_id, only_new=True, limit=200)
            if posts:
                posts.sort(key=lambda p: p.get('published_at') or datetime.min, reverse=True)
                user_posts_cache[user_id] = posts[:100]
                user_pages[user_id] = 0

        if not posts:
            posts = user_posts_cache.get(user_id, [])

        if not posts:
            if msg_mid:
                try:
                    await bot.edit_message(
                        msg_mid,
                        "📭 Нет новых постов.",
                        attachments=[inline_keyboard(post_restart_kb())],
                    )
                except Exception: pass
            await bot.answer_callback(cb_id)
            return

        # Импортируем здесь чтобы избежать circular import на уровне модуля
        chat_id = bot.extract_chat_id(update) or user_id
        await _cleanup_post_messages(bot, chat_id, user_id, except_mid=msg_mid)
        from handlers.posts import render_posts_page
        text, kb = render_posts_page(user_id, user_pages.get(user_id, 0))

        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text, attachments=[inline_keyboard(kb)] if kb else [])
                user_list_msg_id[user_id] = msg_mid
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Отмена публикации
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_publish|")
    async def cb_cancel_publish(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        clear_state(user_id)

        user_current_post.pop(user_id, None)
        user_selected_channels.pop(user_id, None)
        user_edited_text.pop(user_id, None)
        user_custom_signature.pop(user_id, None)
        user_pending_schedule.pop(user_id, None)

        # Пробуем вернуться к списку постов
        from handlers.posts import render_posts_page
        page = user_pages.get(user_id, 0)
        text, kb = render_posts_page(user_id, page)

        # Удаляем превью-сообщения, кроме текущего (переиспользуем под список)
        await _cleanup_post_messages(bot, chat_id, user_id, except_mid=msg_mid)

        if kb:
            if msg_mid:
                try:
                    await bot.edit_message(msg_mid, text, attachments=[inline_keyboard(kb)])
                    user_list_msg_id[user_id] = msg_mid
                except Exception:
                    pass
        else:
            # Постов нет или кэш пуст — показываем кнопку перезапуска
            if msg_mid:
                try:
                    await bot.edit_message(
                        msg_mid, "❌ Публикация отменена.",
                        attachments=[inline_keyboard(post_restart_kb())],
                    )
                except Exception:
                    pass
            user_selected_folder_for_publish.pop(user_id, None)

        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Ловушки для старых кнопок (без post_id в payload)
    # ------------------------------------------------------------------
    _STALE = {
        "publish_now", "schedule_post", "edit_post_text", "replace_photo",
        "choose_publish_city", "cancel_publish", "edit_post_signature",
        "use_default_signature", "cancel_edit_signature", "cancel_edit_text",
        "cancel_replace_photo", "pub_ch_done", "cancel_schedule",
    }

    @dp.on_callback(None)
    async def catch_stale_buttons(update: dict, bot):
        """
        Fallback callback: если payload точно совпадает с одним из устаревших имён
        (без post_id суффикса) — сообщаем что кнопка устарела.
        """
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        payload = bot.extract_callback_data(update) or ""
        if payload in _STALE:
            cb_id = bot.extract_callback_id(update)
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела. Нажмите /posts заново.", notification=True)
            return True
