# handlers/sources.py
"""
/sources — просмотр и управление источниками новостей.
/add_source — добавление источника (FSM: SourceStates).

Особенности:
- Пагинация: 7 источников на страницу (лимит MAX = 10 строк)
- Фильтры по типу: VK / Telegram / RSS / Все
- Автоконвертация RSS URL (Яндекс, Google News)
"""
import logging
import aiohttp
import ssl
from max_api import MaxDispatcher, btn_callback, inline_keyboard
from handlers._kb import is_admin, extract_mid, build_list_kb, btn_cancel, btn_back, open_menu, show_main
from database import db
from state import (
    SourceStates, set_state, clear_state, in_state,
    user_target_folder, user_source_type,
)
from utils.delete_utils import delete_message_later

log = logging.getLogger(__name__)
_TYPE_ICONS = {"vk": "📘 VK", "telegram": "✈️ TG", "rss": "📰 RSS"}
_TYPE_NAMES = {"vk": "VK", "telegram": "Telegram", "rss": "RSS"}
_PER_PAGE = 7   # MAX лимит ~10 строк, оставляем место для навигации


# ---------------------------------------------------------------------------
# RSS нормализация
# ---------------------------------------------------------------------------

def _normalize_rss_url(url: str) -> str:
    """Конвертирует любую ссылку Яндекс/Google News в рабочий RSS URL."""
    from urllib.parse import urlparse, parse_qs
    url = url.strip()
    if any(x in url for x in ['.rss', '/rss', 'rss=', 'format=rss', 'feed=rss']):
        return url
    parsed = urlparse(url)
    domain = parsed.netloc.lower()
    if 'yandex' in domain or 'dzen.ru' in domain:
        qs = parse_qs(parsed.query)
        # Яндекс.Новости поиск
        if 'text' in qs:
            return f"https://news.yandex.ru/search.rss?text={qs['text'][0]}"
        # Дзен поиск новостей: dzen.ru/news/search?query=...
        if 'query' in qs:
            return f"https://news.yandex.ru/search.rss?text={qs['query'][0]}"
        path = parsed.path.rstrip('/')
        if path and '/news' in path:
            return f"https://news.yandex.ru{path}.rss"
        return url
    if 'google' in domain and 'news' in url:
        qs = parse_qs(parsed.query)
        query = qs.get('q', qs.get('search_query', ['']))[0]
        if query:
            return f"https://news.google.com/rss/search?q={query}&hl=ru&gl=RU&ceid=RU:ru"
    return url


async def _validate_rss_url(url: str) -> tuple:
    """Проверяет что URL отдаёт валидный RSS. Возвращает (ok, error_text)."""
    import feedparser
    try:
        ssl_context = ssl.create_default_context()
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE
        connector = aiohttp.TCPConnector(ssl=ssl_context)
        headers = {"User-Agent": "Mozilla/5.0"}
        async with aiohttp.ClientSession(connector=connector, headers=headers) as session:
            async with session.get(url, timeout=10) as resp:
                if resp.status != 200:
                    return False, f"Сервер вернул {resp.status}"
                text = await resp.text()
        feed = feedparser.parse(text)
        if not feed.entries:
            return False, "RSS лента пуста или не является валидным RSS"
        return True, None
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------------------
# Клавиатуры
# ---------------------------------------------------------------------------

def _folders_kb(folders: list, cb_prefix: str, cancel_payload: str) -> list:
    items = [btn_callback(f['name'], f"{cb_prefix}{f['id']}") for f in folders]
    return build_list_kb(items, [btn_cancel(cancel_payload)])


def _sources_list_kb(sources: list, folder_id: int,
                     page: int = 0, type_filter: str = 'all') -> list:
    """
    Клавиатура списка источников с пагинацией и фильтром по типу.
    Максимум 7 источников + 3 строки навигации = 10 строк (лимит MAX).
    """
    # Фильтрация
    filtered = sources if type_filter == 'all' else [s for s in sources if s['type'] == type_filter]
    total = len(filtered)
    start = page * _PER_PAGE
    page_sources = filtered[start:start + _PER_PAGE]

    rows = []

    # Строки источников
    for s in page_sources:
        icon = _TYPE_ICONS.get(s['type'], s['type'])
        name = s['name'] if len(s['name']) <= 20 else s['name'][:18] + '..'
        rows.append([btn_callback(f"{icon}: {name}", f"src_action_{s['id']}")])

    # Навигация (страницы)
    nav = []
    if page > 0:
        nav.append(btn_callback(f"◀ {page}", f"src_page_{folder_id}_{page-1}_{type_filter}"))
    if start + _PER_PAGE < total:
        nav.append(btn_callback(f"{page+2} ▶", f"src_page_{folder_id}_{page+1}_{type_filter}"))
    if nav:
        rows.append(nav)

    # Строка фильтров
    filter_row = []
    filters = [('all', '📋 Все'), ('vk', '📘 VK'), ('telegram', '✈️ TG'), ('rss', '📰 RSS')]
    for ftype, flabel in filters:
        label = f"[{flabel}]" if ftype == type_filter else flabel
        filter_row.append(btn_callback(label, f"src_filter_{folder_id}_{ftype}"))
    rows.append(filter_row)

    # Управление
    rows.append([btn_callback("➕ Добавить источник", f"addsrc_city_{folder_id}")])
    rows.append([btn_back("◀ Назад к городам", "back_to_cities_sources")])

    return rows


def _source_type_kb(folder_id: int) -> list:
    return build_list_kb([], [
        btn_callback("📘 VK группа",      "src_type_vk"),
        btn_callback("✈️ Telegram канал", "src_type_telegram"),
        btn_callback("📰 RSS лента",      "src_type_rss"),
        btn_cancel("cancel_add_source"),
    ])


def _src_action_kb(source_id: int, folder_id: int) -> list:
    return build_list_kb([], [
        btn_callback("🗑 Удалить источник", f"del_source_{source_id}"),
        btn_back("◀ Назад",               f"src_list_{folder_id}"),
    ])


def _deleted_src_kb(folder_id: int) -> list:
    return [
        [btn_back("◀ К источникам", f"src_list_{folder_id}")],
        [btn_callback("🏠 Главное меню", "cancel_sources")],
    ]


def _confirm_del_src_kb(source_id: int) -> list:
    return [
        [btn_callback("✅ Да, удалить", f"confirm_del_source_{source_id}")],
        [btn_callback("❌ Нет",          f"src_action_{source_id}")],
    ]


def _sources_text(folder: dict, sources: list, type_filter: str, page: int) -> str:
    """Формирует заголовок списка источников."""
    filtered = sources if type_filter == 'all' else [s for s in sources if s['type'] == type_filter]
    total = len(filtered)
    total_all = len(sources)

    counts = {t: sum(1 for s in sources if s['type'] == t) for t in ['vk', 'telegram', 'rss']}
    stats = f"VK:{counts['vk']} TG:{counts['telegram']} RSS:{counts['rss']}"

    if not filtered:
        filter_name = _TYPE_NAMES.get(type_filter, 'Все')
        return (f"📡 Источники «{folder['name']}» ({stats})\n\n"
                f"Нет источников типа {filter_name}.")

    pages = (total - 1) // _PER_PAGE + 1
    page_info = f" | стр. {page+1}/{pages}" if pages > 1 else ""
    return (f"📡 Источники «{folder['name']}» ({stats})\n"
            f"Показано: {type_filter if type_filter != 'all' else 'все'}, "
            f"{total} из {total_all}{page_info}")


# ---------------------------------------------------------------------------
# Регистрация хендлеров
# ---------------------------------------------------------------------------

def register(dp: MaxDispatcher) -> None:

    # ------------------------------------------------------------------
    # /sources
    # ------------------------------------------------------------------
    @dp.on_message("/sources")
    async def cmd_sources(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        folders = db.get_folders()
        if not folders:
            await open_menu(bot, update, user_id,
                "📭 Нет добавленных городов. Сначала создайте город через /cities.",
                [[btn_cancel("cancel_sources")]])
            return
        if len(folders) == 1:
            sources = db.get_sources_by_folder(folders[0]['id'])
            text = _sources_text(folders[0], sources, 'all', 0)
            await open_menu(bot, update, user_id, text,
                _sources_list_kb(sources, folders[0]['id']))
            return
        await open_menu(bot, update, user_id,
            "🏙 Выберите город для просмотра источников:",
            _folders_kb(folders, "src_list_", "cancel_sources"))

    # ------------------------------------------------------------------
    # Список источников города (вход по кнопке города)
    # ------------------------------------------------------------------
    @dp.on_callback("src_list_")
    async def cb_show_sources(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        folder_id = int(payload.split("_")[2])

        sources = db.get_sources_by_folder(folder_id)
        folder = db.get_folder_by_id(folder_id)
        text = _sources_text(folder, sources, 'all', 0)

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, text,
                    attachments=[inline_keyboard(_sources_list_kb(sources, folder_id))],
                )
            except Exception as e:
                log.error(f"[SRC_LIST] error: {e}")
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Пагинация
    # ------------------------------------------------------------------
    @dp.on_callback("src_page_")
    async def cb_src_page(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        # src_page_{folder_id}_{page}_{type_filter}
        parts = payload.split("_")
        folder_id = int(parts[2])
        page = int(parts[3])
        type_filter = parts[4] if len(parts) > 4 else 'all'

        sources = db.get_sources_by_folder(folder_id)
        folder = db.get_folder_by_id(folder_id)
        text = _sources_text(folder, sources, type_filter, page)

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, text,
                    attachments=[inline_keyboard(
                        _sources_list_kb(sources, folder_id, page, type_filter)
                    )],
                )
            except Exception as e:
                log.error(f"[SRC_PAGE] error: {e}")
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Фильтр по типу
    # ------------------------------------------------------------------
    @dp.on_callback("src_filter_")
    async def cb_src_filter(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        # src_filter_{folder_id}_{type}
        parts = payload.split("_")
        folder_id = int(parts[2])
        type_filter = parts[3]

        sources = db.get_sources_by_folder(folder_id)
        folder = db.get_folder_by_id(folder_id)
        text = _sources_text(folder, sources, type_filter, 0)

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, text,
                    attachments=[inline_keyboard(
                        _sources_list_kb(sources, folder_id, 0, type_filter)
                    )],
                )
            except Exception as e:
                log.error(f"[SRC_FILTER] error: {e}")
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Назад к выбору города
    # ------------------------------------------------------------------
    @dp.on_callback("back_to_cities_sources")
    async def cb_back_sources(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        folders = db.get_folders()
        msg_mid = bot.extract_message_id(update)

        if len(folders) == 1:
            # Единственный город — сразу показываем его источники
            folder = folders[0]
            sources = db.get_sources_by_folder(folder['id'])
            text = _sources_text(folder, sources, 'all', 0)
            if msg_mid:
                try:
                    await bot.edit_message(
                        msg_mid, text,
                        attachments=[inline_keyboard(_sources_list_kb(sources, folder['id']))],
                    )
                except Exception as e:
                    log.error(f"[SRC_BACK] error: {e}")
        else:
            if msg_mid:
                try:
                    await bot.edit_message(
                        msg_mid,
                        "🏙 Выберите город:",
                        attachments=[inline_keyboard(
                            _folders_kb(folders, "src_list_", "cancel_sources")
                        )],
                    )
                except Exception as e:
                    log.error(f"[SRC_BACK] error: {e}")
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Меню действий с источником
    # ------------------------------------------------------------------
    @dp.on_callback("src_action_")
    async def cb_source_action(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        source_id = int(payload.split("_")[2])

        src = next((s for s in db.get_all_active_sources() if s['id'] == source_id), None)
        if not src:
            await bot.answer_callback(cb_id, "Источник не найден", notification=True)
            return

        folder = db.get_folder_by_id(src['folder_id'])
        icon = _TYPE_ICONS.get(src['type'], src['type'])

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"{icon} <b>{src['name']}</b>\n\n"
                    f"🔗 {src['value']}\n"
                    f"📁 {folder['name']}",
                    attachments=[inline_keyboard(_src_action_kb(source_id, src['folder_id']))],
                    format="html",
                )
            except Exception as e:
                log.error(f"[SRC_ACTION] error: {e}")
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Удалить источник — подтверждение
    # ------------------------------------------------------------------
    @dp.on_callback("del_source_")
    async def cb_del_source_confirm(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        source_id = int(payload.split("_")[2])

        src = next((s for s in db.get_all_active_sources() if s['id'] == source_id), None)
        if not src:
            await bot.answer_callback(cb_id, "Источник не найден", notification=True)
            return

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"⚠️ Удалить источник «{src['name']}»?",
                    attachments=[inline_keyboard(_confirm_del_src_kb(source_id))],
                )
            except Exception as e:
                log.error(f"[DEL_SRC] error: {e}")
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Удалить источник — подтверждено
    # ------------------------------------------------------------------
    @dp.on_callback("confirm_del_source_")
    async def cb_del_source_confirmed(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        source_id = int(payload.split("_")[3])

        src = db.get_source(source_id)
        if not src:
            # Второе нажатие "Да, удалить", пока экран не сменился: источник
            # уже удалён первым, экран "удалён" нарисован им же.
            log.info(f"[SOURCE] delete id={source_id}: already deleted")
            await bot.answer_callback(cb_id)
            return
        db.delete_source(source_id)
        log.info(f"[SOURCE] deleted id={source_id} {src['type']} {src['value']} "
                 f"folder={src['folder_id']} by admin={user_id}")

        # 05.10 (#77): правили только текст, а MAX без новой клавиатуры
        # оставлял старые кнопки "Да, удалить" / "Нет", ошибка глоталась.
        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, f"✅ Источник «{src['name']}» удалён.",
                    attachments=[inline_keyboard(_deleted_src_kb(src['folder_id']))],
                )
            except Exception as e:
                log.error(f"[DEL_SRC] error: {e}")
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Закрыть список источников
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_sources")
    async def cb_cancel_sources(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        await show_main(bot, update, user_id)


    # ------------------------------------------------------------------
    # /add_source — старт FSM
    # ------------------------------------------------------------------
    @dp.on_message("/add_source")
    async def cmd_add_source(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        folders = db.get_folders()
        if not folders:
            await open_menu(bot, update, user_id,
                "📭 Нет добавленных городов. Сначала создайте город через /cities.",
                [[btn_cancel("cancel_add_source")]])
            return
        await open_menu(bot, update, user_id,
            "🏙 Выберите город, в который добавить источник:",
            _folders_kb(folders, "addsrc_city_", "cancel_add_source"))

    # ------------------------------------------------------------------
    # Выбор города → выбор типа источника
    # ------------------------------------------------------------------
    @dp.on_callback("addsrc_city_")
    async def cb_addsrc_city(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        folder_id = int(payload.split("_")[2])

        user_target_folder[user_id] = folder_id
        set_state(user_id, SourceStates.waiting_type)

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "📡 Выберите тип источника:",
                    attachments=[inline_keyboard(_source_type_kb(folder_id))],
                )
            except Exception as e:
                log.error(f"[ADDSRC_CITY] error: {e}")
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Выбор типа → запрос значения
    # ------------------------------------------------------------------
    @dp.on_callback("src_type_")
    async def cb_src_type(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)

        if not in_state(user_id, SourceStates.waiting_type):
            await bot.answer_callback(cb_id, "⚠️ Начните заново через /add_source", notification=True)
            return

        payload = bot.extract_callback_data(update) or ""
        source_type = payload.split("_")[2]
        user_source_type[user_id] = source_type
        set_state(user_id, SourceStates.waiting_value)

        hints = {
            'vk': (
                "Введите ID или короткий адрес группы VK\n\n"
                "Пример: <code>club215921691</code> или <code>novgorod_life</code>"
            ),
            'telegram': (
                "Введите username канала\n\n"
                "Пример: <code>@novgorodtop</code> или <code>novgorodtop</code>"
            ),
            'rss': (
                "Введите URL RSS-ленты или ссылку Яндекс.Новостей — я сам конвертирую.\n\n"
                "Примеры:\n"
                "• <code>https://news.yandex.ru/Novgorod.rss</code>\n"
                "• <code>https://yandex.ru/news/search?text=Новгород</code>\n"
                "• <code>https://rss.example.com/feed.xml</code>"
            ),
        }
        hint = hints.get(source_type, "Введите значение источника:")

        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"🔗 {hint}",
                    attachments=[inline_keyboard([[btn_cancel("cancel_add_source")]])],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Отмена добавления
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_add_source")
    async def cb_cancel_add_source(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        user_target_folder.pop(user_id, None)
        user_source_type.pop(user_id, None)
        await show_main(bot, update, user_id)

    # ------------------------------------------------------------------
    # FSM: приём значения источника
    # ------------------------------------------------------------------
    @dp.on_message(None)
    async def fsm_source_value(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, SourceStates.waiting_value):
            return

        value = bot.extract_text(update).strip()
        chat_id = bot.extract_chat_id(update) or user_id

        if not value:
            await bot.send_message(
                chat_id=chat_id,
                text="❌ Значение не может быть пустым. Попробуйте ещё раз:"
            )
            return True

        folder_id = user_target_folder.pop(user_id, None)
        source_type = user_source_type.pop(user_id, None)
        clear_state(user_id)

        # Город и тип сохраняют предыдущие шаги. Если их нет (словарь
        # user_target_folder общий со сценарием каналов), запись в базу упала бы
        # на NOT NULL и оставила бы базу заблокированной на запись (#42).
        if folder_id is None or source_type is None:
            await bot.send_message(chat_id=chat_id, text="⚠️ Данные потеряны. Начните заново через /add_source")
            return True

        # Нормализация RSS
        if source_type == 'rss':
            normalized = _normalize_rss_url(value)
            if normalized != value:
                log.info(f"[RSS] {value} -> {normalized}")
            value = normalized

            # Лимит 10 RSS на город
            rss_count = db.get_rss_sources_count(folder_id)
            if rss_count >= 10:
                await bot.send_message(
                    chat_id=chat_id,
                    text="❌ Достигнут лимит RSS источников (10) для этого города.",
                )
                return True

            # Валидация RSS
            wait_msg = await bot.send_message(chat_id=chat_id, text="⏳ Проверяю RSS ленту...")
            wait_mid = extract_mid(wait_msg)
            ok, err = await _validate_rss_url(value)
            if wait_mid:
                try: await bot.delete_message(wait_mid)
                except Exception: pass
            if not ok:
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"❌ Не удалось подключиться к RSS ленте:\n{err}\n\nПроверьте ссылку и попробуйте снова.",
                )
                return True

        db.add_source(folder_id, source_type, value, value)
        folder = db.get_folder_by_id(folder_id)
        type_name = _TYPE_NAMES.get(source_type, source_type)
        icon = _TYPE_ICONS.get(source_type, '')

        resp = await bot.send_message(
            chat_id=chat_id,
            text=(
                f"✅ <b>Источник добавлен!</b>\n\n"
                f"{icon} Тип: {type_name}\n"
                f"📁 Город: {folder['name']}\n"
                f"🔗 {value}"
            ),
            format="html",
        )
        confirm_mid = extract_mid(resp)
        if confirm_mid:
            delete_message_later(bot, confirm_mid, delay=15)
        return True
