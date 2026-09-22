# handlers/posts.py
"""
/posts — навигация по постам: выбор города, фильтр по источнику,
список с пагинацией, просмотр поста с медиа-превью.

Этот модуль регистрируется ПОСЛЕДНИМ в main.py — он содержит
единственный fallback on_message(None) который сбрасывает FSM
если пользователь написал что-то неожиданное.

Публичный API для других модулей:
  render_posts_page(user_id, page) -> (text, kb_rows)
    Вызывается из post_channels.py при возврате к списку после публикации.

Структура callback-flow:
  /posts
    → posts_city|{fid}      — выбор города
    → filter_source|{type}  — выбор источника
    → posts_page|{n}        — пагинация
    → post|{pid}            — открыть пост
    → back_to_posts_list    — вернуться к списку из просмотра
    → refresh_posts         — обновить список
    → change_filter         — сменить фильтр
    → restart_posts         — перезапуск из тупика
    → cancel_posts          — закрыть
"""
import logging
from datetime import datetime
from typing import Optional, Tuple, List

from max_api import MaxDispatcher, btn_callback, inline_keyboard
from handlers._kb import (
    is_admin, extract_mid,
    post_preview_kb, post_restart_kb,
    open_menu, show_main, build_list_kb,
)
from database import Database
from state import (
    clear_state, in_state,
    user_posts_cache, user_pages,
    user_current_post, user_edited_text,
    user_selected_channels, user_selected_folder_for_publish,
    user_source_filter,
    user_preview_msg_ids, user_list_msg_id,
)
from utils.post_sender import send_preview_media, get_media_urls

log = logging.getLogger(__name__)
db  = Database()

_SOURCE_ICON = {'vk': '📺', 'telegram': '📱', 'rss': '🌐'}
_SOURCE_NAME = {'vk': '📺 VK', 'telegram': '📱 TG', 'rss': '🌐 RSS', 'all': '📋 Все'}



# ---------------------------------------------------------------------------
# Вспомогательные функции — логика списка постов
# ---------------------------------------------------------------------------

async def _get_mixed_posts(folder_id: int) -> list:
    """
    Чередует посты из VK, TG и RSS по одному из каждого источника,
    сохраняя хронологический порядок внутри каждого.
    """
    buckets = {}
    for src in ('vk', 'telegram', 'rss'):
        batch = db.get_posts(folder_id=folder_id, only_new=True,
                             limit=100, source_filter=src)
        batch.sort(key=lambda p: p.get('published_at') or datetime.min, reverse=True)
        buckets[src] = batch

    mixed = []
    max_len = max((len(v) for v in buckets.values()), default=0)
    for i in range(max_len):
        for src in ('vk', 'telegram', 'rss'):
            if i < len(buckets[src]):
                mixed.append(buckets[src][i])
    return mixed[:300]


async def _load_posts(user_id: int) -> list:
    """Загружает посты с текущим фильтром пользователя."""
    folder_id     = user_selected_folder_for_publish.get(user_id)
    source_filter = user_source_filter.get(user_id, 'all')
    if not folder_id:
        return []
    if source_filter == 'all':
        return await _get_mixed_posts(folder_id)
    posts = db.get_posts(folder_id=folder_id, only_new=True,
                         limit=200, source_filter=source_filter)
    posts.sort(key=lambda p: p.get('published_at') or datetime.min, reverse=True)
    return posts[:100]


def render_posts_page(user_id: int, page: int) -> Tuple[str, Optional[List]]:
    """
    Строит текст и inline-клавиатуру (список кнопок-кнопок) для страницы постов.

    Публичный — вызывается из post_channels.py.
    Возвращает (text, kb_rows | None).
    kb_rows — двумерный список для inline_keyboard(), None если постов нет.
    """
    posts = user_posts_cache.get(user_id, [])
    if not posts:
        return "Посты не найдены. Используйте /posts заново.", None

    per_page   = 10
    start      = page * per_page
    page_posts = posts[start: start + per_page]
    if not page_posts:
        return "Это последняя страница.", None

    # Кнопки постов
    rows = []
    for p in page_posts:
        icon  = _SOURCE_ICON.get(p.get('source'), '❓')
        title = p.get('title') or ''
        body  = p.get('text') or ''
        label = (title if title and title != body[:len(title)] else body)
        label = label[:45].replace('\n', ' ')
        rows.append([btn_callback(f"{icon} {label}", f"post|{p['id']}")])

    # Навигация
    nav = []
    if page > 0:
        nav.append(btn_callback("◀ Назад", f"posts_page|{page - 1}"))
    if start + per_page < len(posts):
        nav.append(btn_callback("Вперёд ▶", f"posts_page|{page + 1}"))
    if nav:
        rows.append(nav)

    # Управление
    rows.append([
        btn_callback("🔄 Обновить", "refresh_posts"),
        btn_callback("🔀 Фильтр",   "change_filter"),
    ])
    rows.append([btn_callback("❌ Закрыть", "cancel_posts")])

    cur_filter  = user_source_filter.get(user_id, 'all')
    filter_name = _SOURCE_NAME.get(cur_filter, cur_filter)
    total_pages = (len(posts) - 1) // per_page + 1
    text = (f"📰 Посты [{filter_name}] "
            f"(стр. {page + 1}/{total_pages}, всего {len(posts)}):")
    return text, rows


def _source_stats_kb(folder_id: int, post_id_suffix: str = "") -> Tuple[str, List]:
    """
    Строит текст и клавиатуру выбора фильтра по источнику.
    Используется и при первом выборе и при смене фильтра.
    """
    stats    = db.get_posts_by_source_count(folder_id)
    vk_cnt   = stats.get('vk', 0)
    tg_cnt   = stats.get('telegram', 0)
    rss_cnt  = stats.get('rss', 0)
    total    = vk_cnt + tg_cnt + rss_cnt

    rows = []
    if vk_cnt:
        rows.append([btn_callback(f"📺 VK ({vk_cnt})",        "filter_source|vk")])
    if tg_cnt:
        rows.append([btn_callback(f"📱 Telegram ({tg_cnt})",  "filter_source|telegram")])
    if rss_cnt:
        rows.append([btn_callback(f"🌐 RSS ({rss_cnt})",      "filter_source|rss")])
    rows.append([btn_callback(f"📋 Все ({total})",            "filter_source|all")])
    rows.append([btn_callback("❌ Отмена",                    "cancel_posts")])

    text = (f"📰 Выберите источник:\n\n"
            f"📺 VK: {vk_cnt}\n"
            f"📱 Telegram: {tg_cnt}\n"
            f"🌐 RSS: {rss_cnt}\n"
            f"──────────────\n"
            f"📋 Всего: {total}")
    return text, rows


def _get_neighbors(user_id: int, post_id: int):
    """Возвращает (prev_id, next_id) для поста в текущем кэше пользователя."""
    posts = user_posts_cache.get(user_id, [])
    ids = [p['id'] for p in posts]
    if post_id not in ids:
        return None, None
    idx = ids.index(post_id)
    prev_id = ids[idx - 1] if idx > 0 else None
    next_id = ids[idx + 1] if idx < len(ids) - 1 else None
    return prev_id, next_id


async def _cleanup_all(bot, chat_id: int, user_id: int,
                       except_mid: str = None,
                       keep_list: bool = False) -> None:
    """Удаляет превью. keep_list=True — список постов не трогаем."""
    for mid in user_preview_msg_ids.pop(user_id, []):
        if str(mid) == str(except_mid):
            continue
        try: await bot.delete_message(str(mid))
        except Exception: pass
    if not keep_list:
        list_mid = user_list_msg_id.pop(user_id, None)
        if list_mid and str(list_mid) != str(except_mid):
            try: await bot.delete_message(str(list_mid))
            except Exception: pass


# ---------------------------------------------------------------------------
# Регистрация
# ---------------------------------------------------------------------------

async def _show_posts_for_user(bot, update: dict, user_id: int) -> None:
    """Общая логика показа постов — вызывается из cmd_posts и menu_posts."""
    from state import clear_state, user_main_msg_id
    from handlers._kb import open_menu
    clear_state(user_id)
    user_posts_cache.pop(user_id, None)
    user_pages.pop(user_id, None)
    chat_id = bot.extract_chat_id(update) or user_id
    await _cleanup_all(bot, chat_id, user_id)
    folders = db.get_folders()
    if not folders:
        await open_menu(bot, update, user_id,
            "📭 Нет добавленных городов. Создайте город через /cities.",
            [[btn_callback("◀ Главное меню", "back_to_main_menu")]])
        return
    if len(folders) == 1:
        posts = db.get_posts_by_folder(folders[0]['id'], limit=20)
        user_posts_cache[user_id] = posts
        user_pages[user_id] = 0
        text, kb = render_posts_page(user_id, 0)
        if not kb:
            await open_menu(bot, update, user_id,
                "📭 Нет постов. Запустите /parse_now.",
                [[btn_callback("◀ Главное меню", "back_to_main_menu")]])
            return
        msg_mid = bot.extract_message_id(update)
        old_mid = user_main_msg_id.get(user_id)
        target = msg_mid or old_mid
        if target:
            try:
                await bot.edit_message(target, text,
                    attachments=[inline_keyboard(kb)])
                user_list_msg_id[user_id] = target
                user_main_msg_id[user_id] = target
                return
            except Exception:
                pass
        resp = await bot.send_message(chat_id=chat_id, text=text,
                                      attachments=[inline_keyboard(kb)])
        mid = extract_mid(resp)
        user_list_msg_id[user_id] = mid
        user_main_msg_id[user_id] = mid
        return
    # Несколько городов — показываем выбор
    items = [btn_callback(f["name"], f"posts_city|{f['id']}") for f in folders]
    kb = build_list_kb(items, [btn_callback("❌ Отмена", "cancel_posts")])
    await open_menu(bot, update, user_id, "🏙 Выберите город:", kb)


def register(dp: MaxDispatcher) -> None:

    # ------------------------------------------------------------------
    # /posts — выбор города
    # ------------------------------------------------------------------
    @dp.on_message("/posts")
    async def cmd_posts(update: dict, bot) -> None:
        try:
            user_id = bot.extract_user_id(update)
            if not user_id or not is_admin(user_id):
                return
            chat_id = bot.extract_chat_id(update) or user_id
            log.info(f"/posts from user_id={user_id}")

            clear_state(user_id)

            cmd_mid = bot.extract_message_id(update)
            if cmd_mid:
                try:
                    await bot.delete_message(cmd_mid)
                except Exception:
                    pass

            # Чистим старые сообщения из предыдущей сессии
            await _cleanup_all(bot, chat_id, user_id)

            folders = db.get_folders()
            if not folders:
                await bot.send_message(
                    chat_id=chat_id,
                    text="📭 Нет добавленных городов. Создайте город через /cities.",
                )
                return

            # Один город — сразу к выбору фильтра
            if len(folders) == 1:
                folder = folders[0]
                user_selected_folder_for_publish[user_id] = folder['id']
                total = sum(db.get_posts_by_source_count(folder['id']).values())
                if total == 0:
                    resp = await bot.send_message(
                        chat_id=chat_id,
                        text="📭 Нет новых постов. Запустите парсинг через /parse_now.",
                        attachments=[inline_keyboard(post_restart_kb())],
                    )
                    user_list_msg_id[user_id] = extract_mid(resp)
                    return
                text, rows = _source_stats_kb(folder['id'])
                resp = await bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    attachments=[inline_keyboard(rows)],
                )
                user_list_msg_id[user_id] = extract_mid(resp)
                return

            # Несколько городов — выбор
            rows = [[btn_callback(f['name'], f"posts_city|{f['id']}")] for f in folders]
            rows.append([btn_callback("❌ Отмена", "cancel_posts")])
            resp = await bot.send_message(
                chat_id=chat_id,
                text="🏙 Выберите город для просмотра постов:",
                attachments=[inline_keyboard(rows)],
            )
            user_list_msg_id[user_id] = extract_mid(resp)

        except Exception as e:
            log.exception(f"[POSTS] Ошибка в cmd_posts: {e}")
            # На всякий случай попробуем отправить сообщение об ошибке
            try:
                await bot.send_message(
                    chat_id=chat_id if 'chat_id' in locals() else user_id,
                    text="❌ Произошла ошибка при обработке /posts. Попробуйте позже.",
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Выбор города → выбор фильтра
    # ------------------------------------------------------------------
    @dp.on_callback("posts_city|")
    async def cb_posts_city(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)

        folder_id = int(payload.split("|")[1])
        user_selected_folder_for_publish[user_id] = folder_id

        total = sum(db.get_posts_by_source_count(folder_id).values())
        if total == 0:
            if msg_mid:
                try:
                    await bot.edit_message(
                        msg_mid,
                        "📭 Нет новых постов. Запустите парсинг через /parse_now.",
                        attachments=[inline_keyboard(post_restart_kb())],
                    )
                except Exception: pass
            await bot.answer_callback(cb_id)
            return

        text, rows = _source_stats_kb(folder_id)
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text, attachments=[inline_keyboard(rows)])
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Выбор фильтра → загрузка постов
    # ------------------------------------------------------------------
    @dp.on_callback("filter_source|")
    async def cb_filter_source(update: dict, bot) -> None:
        try:
            user_id = bot.extract_user_id(update)
            if not user_id or not is_admin(user_id):
                return
            cb_id = bot.extract_callback_id(update)
            payload = bot.extract_callback_data(update) or ""
            msg_mid = bot.extract_message_id(update)

            source_filter = payload.split("|")[1]
            folder_id = user_selected_folder_for_publish.get(user_id)


            if not folder_id:
                await bot.answer_callback(cb_id, "Выберите город заново через /posts", notification=True)
                return

            user_source_filter[user_id] = source_filter
            posts = await _load_posts(user_id)


            if not posts:
                fname = _SOURCE_NAME.get(source_filter, source_filter)
                if msg_mid:
                    await bot.edit_message(
                        msg_mid,
                        f"📭 Нет постов из «{fname}».",
                        attachments=[inline_keyboard(post_restart_kb())],
                    )
                else:
                    await bot.answer_callback(cb_id)
                return

            user_posts_cache[user_id] = posts
            user_pages[user_id] = 0

            text, rows = render_posts_page(user_id, 0)
            if msg_mid:
                await bot.edit_message(msg_mid, text,
                                       attachments=[inline_keyboard(rows)] if rows else [])
                user_list_msg_id[user_id] = msg_mid
            else:
                await bot.answer_callback(cb_id)
        except Exception as e:
            try:
                await bot.answer_callback(bot.extract_callback_id(update), "❌ Ошибка", notification=True)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Пагинация
    # ------------------------------------------------------------------
    @dp.on_callback("posts_page|")
    async def cb_posts_page(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)

        page = int(payload.split("|")[1])
        user_pages[user_id] = page

        text, rows = render_posts_page(user_id, page)
        if rows is None:
            await bot.answer_callback(cb_id, text, notification=True)
            return

        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text, attachments=[inline_keyboard(rows)])
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Обновить список
    # ------------------------------------------------------------------
    @dp.on_callback("refresh_posts")
    async def cb_refresh(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        folder_id = user_selected_folder_for_publish.get(user_id)
        if not folder_id:
            await bot.answer_callback(cb_id, "Выберите город заново через /posts", notification=True)
            return

        posts = await _load_posts(user_id)
        if not posts:
            if msg_mid:
                try:
                    await bot.edit_message(msg_mid, "📭 Нет новых постов.",
                                           attachments=[inline_keyboard(post_restart_kb())])
                except Exception: pass
            await bot.answer_callback(cb_id, "Нет новых постов")
            return

        user_posts_cache[user_id] = posts
        user_pages[user_id]       = 0

        text, rows = render_posts_page(user_id, 0)
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text,
                                       attachments=[inline_keyboard(rows)] if rows else [])
            except Exception: pass
        await bot.answer_callback(cb_id, "✅ Список обновлён")

    # ------------------------------------------------------------------
    # Сменить фильтр (вернуться к выбору источника)
    # ------------------------------------------------------------------
    @dp.on_callback("change_filter")
    async def cb_change_filter(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        folder_id = user_selected_folder_for_publish.get(user_id)
        if not folder_id:
            await bot.answer_callback(cb_id, "Выберите город заново через /posts", notification=True)
            return

        text, rows = _source_stats_kb(folder_id)
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text, attachments=[inline_keyboard(rows)])
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Открыть пост
    # ------------------------------------------------------------------
    @dp.on_callback("post|")
    async def cb_select_post(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        post_id = int(payload.split("|")[1])
        post    = db.get_post_by_id(post_id)

        if not post:
            await bot.answer_callback(cb_id, "⚠️ Пост не найден — нажмите /posts заново.", notification=True)
            return

        # Защита от переключения города через старые кнопки
        current_folder = user_selected_folder_for_publish.get(user_id)
        if current_folder and post.get('folder_id') and post['folder_id'] != current_folder:
            await bot.answer_callback(
                cb_id,
                "⚠️ Этот пост из другого города. Нажмите /posts и выберите заново.",
                notification=True,
            )
            return

        # Инициализируем сессию просмотра поста
        user_current_post[user_id]                 = post
        user_edited_text[user_id]                  = post.get('text', '')
        user_selected_channels[user_id]            = set()
        if post.get('folder_id'):
            user_selected_folder_for_publish[user_id] = post['folder_id']

        # Скрываем кнопки в списке (не удаляем — вернёмся к нему)
        list_mid = user_list_msg_id.get(user_id)
        if list_mid:
            try: await bot.edit_message(list_mid, '⏳ Загружаю пост...', attachments=[])
            except Exception: pass
        # Удаляем только старые превью (после этого добавляем list_mid обратно)
        await _cleanup_all(bot, chat_id, user_id, keep_list=True)
        # Сохраняем list_mid ПОСЛЕ cleanup чтобы он не был удалён им же
        if list_mid:
            if user_id not in user_preview_msg_ids:
                user_preview_msg_ids[user_id] = []
            if list_mid not in user_preview_msg_ids[user_id]:
                user_preview_msg_ids[user_id].append(list_mid)

        # Отвечаем на callback немедленно — до тяжёлых операций
        await bot.answer_callback(cb_id)

        media_urls = get_media_urls(post)
        text       = post.get('text') or ''
        src_icon   = {'vk': '📺 VK', 'telegram': '📱 TG', 'rss': '🌐 RSS'}.get(post.get('source'), '❓')
        media_hint = ''
        if len(media_urls) > 1:
            media_hint = f' · 🖼 {len(media_urls)} фото'
        elif len(media_urls) == 1:
            media_hint = ' · 🖼 фото'
        def _u16(s: str) -> int:
            """Длина в UTF-16 code units — так измеряет лимит MAX API, не в
            питоновских кодпоинтах. Эмодзи вне BMP (📝📺📱🌐🖼 и т.п.) — 2 unit вместо 1."""
            return len(s.encode('utf-16-le')) // 2

        def _cut_to_u16(s: str, budget: int):
            total = 0
            for i, ch in enumerate(s):
                total += 2 if ord(ch) > 0xFFFF else 1
                if total > budget:
                    return s[:i], True
            return s, False

        _header = f'📝 <b>Предпросмотр поста</b> [{src_icon}{media_hint}]\n\n'
        _footer = '\n\nВыберите действие:'
        _max_preview = 4000 - _u16(_header) - _u16(_footer) - len('...')
        _body, _was_cut = _cut_to_u16(text, _max_preview)
        preview = _body + ('...' if _was_cut else '')

        preview_text = _header + preview + _footer

        prev_id, next_id = _get_neighbors(user_id, post['id'])

        attachments = []
        if media_urls:
            try:
                from utils.post_sender import _upload_all
                photo_atts = await _upload_all(bot, media_urls)
                attachments.extend(photo_atts)
            except Exception as e:
                log.warning(f"[PREVIEW] Не удалось загрузить медиа: {e} — показываем без фото")
        attachments.append(inline_keyboard(post_preview_kb(post['id'], prev_id, next_id)))

        list_mid_cur = user_list_msg_id.get(user_id)
        if list_mid_cur and not media_urls:
            try:
                await bot.edit_message(list_mid_cur, preview_text,
                                       attachments=attachments, format='html')
                user_preview_msg_ids[user_id] = [list_mid_cur]
                user_list_msg_id.pop(user_id, None)
                from state import user_main_msg_id
                user_main_msg_id[user_id] = list_mid_cur
            except Exception:
                if list_mid_cur:
                    try: await bot.delete_message(list_mid_cur)
                    except Exception: pass
                user_list_msg_id.pop(user_id, None)
                resp = await bot.send_message(chat_id=chat_id, text=preview_text,
                                              attachments=attachments, format='html')
                mid = extract_mid(resp)
                user_preview_msg_ids[user_id] = [mid] if mid else []
        else:
            if list_mid_cur:
                try:
                    await bot.delete_message(list_mid_cur)
                except Exception as e:
                    pass
                user_list_msg_id.pop(user_id, None)
                from state import user_main_msg_id
                if user_main_msg_id.get(user_id) == list_mid_cur:
                    user_main_msg_id.pop(user_id, None)
            resp = await bot.send_message(chat_id=chat_id, text=preview_text,
                                          attachments=attachments, format='html')
            mid = extract_mid(resp)
            user_preview_msg_ids[user_id] = [mid] if mid else []

    # ------------------------------------------------------------------
    # Вернуться к списку из просмотра поста
    # ------------------------------------------------------------------
    @dp.on_callback("back_to_posts_list")
    async def cb_back_to_list(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        # Удаляем медиа-превью и старый список (если он отдельный от текущего сообщения)
        old_list_mid = user_list_msg_id.get(user_id)
        if old_list_mid and str(old_list_mid) != str(msg_mid):
            try: await bot.delete_message(str(old_list_mid))
            except Exception: pass
            user_list_msg_id.pop(user_id, None)

        await _cleanup_all(bot, chat_id, user_id, except_mid=msg_mid, keep_list=True)

        # Перезагружаем посты с текущим фильтром
        folder_id = user_selected_folder_for_publish.get(user_id)
        if folder_id:
            posts = await _load_posts(user_id)
            if posts:
                user_posts_cache[user_id] = posts


        page      = user_pages.get(user_id, 0)
        text, rows = render_posts_page(user_id, page)

        if rows:
            try:
                await bot.edit_message(msg_mid, text,
                                       attachments=[inline_keyboard(rows)])
                user_list_msg_id[user_id] = msg_mid
            except Exception:
                # edit не сработал (сообщение удалено?) — шлём новое
                resp = await bot.send_message(
                    chat_id=chat_id, text=text,
                    attachments=[inline_keyboard(rows)],
                )
                user_list_msg_id[user_id] = extract_mid(resp)
                if msg_mid:
                    try: await bot.delete_message(msg_mid)
                    except Exception: pass
        else:
            if msg_mid:
                try:
                    await bot.edit_message(msg_mid, "📭 Нет постов.",
                                           attachments=[inline_keyboard(post_restart_kb())])
                except Exception: pass

        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Перезапуск /posts из тупика (кнопка «Открыть /posts»)
    # ------------------------------------------------------------------
    @dp.on_callback("restart_posts")
    async def cb_restart_posts(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        await _cleanup_all(bot, chat_id, user_id, except_mid=msg_mid)

        folders = db.get_folders()
        if not folders:
            if msg_mid:
                try: await bot.edit_message(msg_mid, "📭 Нет добавленных городов.", attachments=[])
                except Exception: pass
            await bot.answer_callback(cb_id)
            return

        rows = [[btn_callback(f['name'], f"posts_city|{f['id']}")] for f in folders]
        rows.append([btn_callback("❌ Отмена", "cancel_posts")])

        if msg_mid:
            try:
                await bot.edit_message(msg_mid, "🏙 Выберите город:",
                                       attachments=[inline_keyboard(rows)])
                user_list_msg_id[user_id] = msg_mid
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Закрыть список постов
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_posts")
    async def cb_cancel_posts(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        chat_id = bot.extract_chat_id(update) or user_id
        msg_mid = bot.extract_message_id(update)
        # except_mid чтобы не удалять сообщение которое переиспользуем под меню
        await _cleanup_all(bot, chat_id, user_id, except_mid=msg_mid)
        user_posts_cache.pop(user_id, None)
        user_pages.pop(user_id, None)
        from state import user_main_msg_id
        user_main_msg_id[user_id] = msg_mid
        await show_main(bot, update, user_id)

    # ------------------------------------------------------------------
    # Fallback: неожиданное сообщение от администратора
    # Сбрасываем FSM и подсказываем что делать.
    # Регистрируется ПОСЛЕДНИМ — не перехватывает FSM-состояния.
    # ------------------------------------------------------------------
    @dp.on_message(None)
    async def fallback_message(update: dict, bot):
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return

        from state import AutopilotStates
        if in_state(user_id, AutopilotStates.waiting_edit_text):
            return
        clear_state(user_id)
        chat_id = bot.extract_chat_id(update) or user_id
        cmd_mid = bot.extract_message_id(update)

        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        await bot.send_message(
            chat_id=chat_id,
            text="Используйте команды:\n/posts — посты\n/ad — реклама\n/help — справка",
        )
        return True
