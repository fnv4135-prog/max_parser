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

from max_api import MaxDispatcher, Update, btn_callback, inline_keyboard, press
from handlers._kb import is_admin, build_list_kb, post_publish_kb, post_restart_kb, city_button, city_kb
from handlers.posts import sort_newest_first
from database import db
from state import (
    clear_state,
    user_current_post, user_edited_text,
    user_selected_channels, user_selected_folder_for_publish,
    user_custom_signature, user_pending_schedule,
    user_posts_cache, user_pages,
    user_preview_msg_ids, user_list_msg_id,
)
from utils.message_text import signature_preview
from scheduler.delivery import publish_now
from handlers.post_edit import _validate_post_id

log = logging.getLogger(__name__)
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
        btn_callback("◀ Главное меню", "cancel_posts"),
    ]
    return build_list_kb(items, extra)


def _sig_line(user_id: int) -> str:
    """Строка с текущей подписью для отображения в меню действий."""
    sig = user_custom_signature.get(user_id)
    if sig:
        return f"\n\n📝 Подпись: {signature_preview(sig)}"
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
    async def cb_choose_city(update: Update, bot) -> None:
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

        folders = db.get_folders()
        if not folders:
            if msg_mid:
                try: await bot.edit_message(msg_mid, "📭 Нет добавленных городов. Создайте город через /cities.",
                                            attachments=[inline_keyboard([[btn_callback("◀ Главное меню", "back_to_main_menu")]])])
                except Exception: pass
            await bot.answer_callback(cb_id)
            return

        items = [city_button(f, f"pub_city|{f['id']}|{post['id']}") for f in folders]
        kb    = city_kb(items, [btn_callback("❌ Отмена", f"cancel_publish|{post['id']}"),
                                btn_callback("◀ Главное меню", "cancel_posts")])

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
    async def cb_pub_city(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        msg_mid = update.message_id

        # payload: "pub_city|{folder_id}|{post_id}"
        parts     = payload.split("|")
        folder_id = int(parts[1])
        post      = user_current_post.get(user_id)

        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.")
            return

        channels = db.get_publish_channels_by_folder(folder_id)
        if not channels:
            await bot.answer_callback(cb_id, "📭 В этом городе нет каналов. Добавьте через /add_channel.")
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
    async def cb_pub_ch_toggle(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        msg_mid = update.message_id

        # payload: "pub_ch|{channel_id}|{post_id}"
        parts      = payload.split("|")
        channel_id = parts[1]
        post       = user_current_post.get(user_id)

        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.")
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
    async def cb_pub_ch_done(update: Update, bot) -> None:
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
            await bot.answer_callback(cb_id, "⚠️ Выберите хотя бы один канал.")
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
    async def cb_publish_now(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        msg_mid = update.message_id
        chat_id = update.chat_id or user_id

        post = user_current_post.get(user_id)
        if not post or not _validate_post_id(payload, post):
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела — откройте пост заново.")
            return

        selected = user_selected_channels.get(user_id, set())
        if not selected:
            await bot.answer_callback(cb_id, "⚠️ Каналы не выбраны.")
            return

        # Сразу отвечаем на callback — иначе MAX покажет «loading» на кнопке
        await bot.answer_callback(cb_id)

        # Удаляем превью-сообщения (медиа + кнопки) кроме текущего
        await _cleanup_post_messages(bot, chat_id, user_id, except_mid=msg_mid)

        await press.progress(bot, f"Публикую в {len(selected)} канал(ов)…")

        custom_sig = user_custom_signature.get(user_id)
        folder_id = user_selected_folder_for_publish.get(user_id)
        # Подпись: кастомная если задана, иначе из настроек канала. Доставка та
        # же, что у плана: сверка, повторы, итог в базе (#81).
        targets = [(channel_id, custom_sig if custom_sig is not None
                    else db.get_publish_channel_signature(channel_id)) for channel_id in selected]
        result = await publish_now(bot, post, targets, folder_id=folder_id)

        # Очищаем сессию
        user_current_post.pop(user_id, None)
        user_selected_channels.pop(user_id, None)
        user_edited_text.pop(user_id, None)
        user_custom_signature.pop(user_id, None)

        # Обновляем кэш постов (опубликованный пост должен исчезнуть из списка)
        if folder_id:
            fresh = db.get_posts(folder_id=folder_id, only_new=True, limit=200)
            if fresh:
                sort_newest_first(fresh)
                user_posts_cache[user_id] = fresh[:100]
                user_pages[user_id] = 0
            else:
                user_posts_cache.pop(user_id, None)
                user_pages.pop(user_id, None)

        text = f"✅ Опубликовано в {len(result['sent'])} канал(ов)."
        if result["already"]:
            text = "⚠️ Этот пост уже опубликован или публикуется - повторно не отправлен."
        if result["retrying"]:
            text += f"\n⏳ Повтор в ближайшие минуты: {', '.join(result['retrying'])}"
        if result["failed"]:
            text += f"\n❌ Ошибки в каналах: {', '.join(result['failed'])}"

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    text,
                    attachments=[inline_keyboard(
                        [[btn_callback("◀ Вернуться к постам", "back_to_posts_after_publish")]]
                    )],
                )
            except Exception: pass

    # ------------------------------------------------------------------
    # Вернуться к постам после публикации
    # ------------------------------------------------------------------
    @dp.on_callback("back_to_posts_after_publish")
    async def cb_back_after_publish(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        msg_mid = update.message_id

        folder_id = user_selected_folder_for_publish.get(user_id)
        posts     = []

        if folder_id:
            posts = db.get_posts(folder_id=folder_id, only_new=True, limit=200)
            if posts:
                sort_newest_first(posts)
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
        chat_id = update.chat_id or user_id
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
    async def cb_cancel_publish(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id   = update.callback_id
        msg_mid = update.message_id
        chat_id = update.chat_id or user_id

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
    async def catch_stale_buttons(update: Update, bot):
        """
        Fallback callback: если payload точно совпадает с одним из устаревших имён
        (без post_id суффикса) — сообщаем что кнопка устарела.
        """
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        payload = update.callback_data or ""
        if payload in _STALE:
            cb_id = update.callback_id
            await bot.answer_callback(cb_id, "⚠️ Эта кнопка устарела. Нажмите /posts заново.")
            return True
