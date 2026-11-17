# handlers/sources.py
"""
/sources — просмотр и управление источниками новостей.
/add_source — добавление источника (FSM: SourceStates).

Особенности:
- Пагинация: 7 источников на страницу (лимит MAX = 10 строк)
- Фильтры по типу: VK / Telegram / RSS / Все
- Выключенные источники - отдельным списком «⛔ Выключенные» (17.11): номера
  включённых от них не зависят; на экране источника - причина, «Включить»,
  «Удалить»
- Автоконвертация RSS URL (Яндекс, Google News)
"""
import logging
import aiohttp
import ssl
from max_api import Markup, MaxDispatcher, Update, btn_callback, inline_keyboard, message_id_of
from handlers._kb import (is_admin, build_list_kb, btn_cancel, btn_back, open_menu, show_main, city_button, city_kb,
                          set_screen, with_note)
from database import db
from datetime import datetime
from utils import clock
from state import (
    SourceStates, set_state, clear_state, in_state,
    user_target_folder, user_source_type,
)

log = logging.getLogger(__name__)
from bots_core import sources as address_book

_TYPE_ICONS = {"vk": "📘 VK", "telegram": "✈️ TG", "rss": "📰 RSS"}
_TYPE_NAMES = {"vk": "VK", "telegram": "Telegram", "rss": "RSS"}
_PER_PAGE = 7   # MAX лимит ~10 строк, оставляем место для навигации


def short_name(source: dict) -> str:
    """Имя источника для кнопки (08.11, #140): разбор адреса - в ядре
    (bots_core.sources.label), один на все места бота."""
    return address_book.label(source.get('type'), source.get('name') or source.get('value') or '') or '?'


def source_url(source: dict) -> str:
    """Полная ссылка на источник, как бы его ни ввели («+hash», «club123»,
    «@name»): в городах, заведённых короткой записью, ссылка не открывалась
    (жалоба заказчика 09.11.2026)."""
    return address_book.parse(source['type'], source['value']).url


def _source_problem(folder_id: int, source_type: str, value: str):
    """Почему адрес не добавить, текстом для админа, или None: ссылка другой
    площадки (источник 834 - ссылка Telegram под типом VK), не адрес вовсе
    (t.me/c/..., имя с пробелами) или тот же источник уже есть среди активных
    источников города (bots_core.sources: match). Тот же канал в другом
    городе - не дубль."""
    problem = address_book.problem(source_type, value)
    if problem and problem.startswith("wrong_platform:"):
        platform = _TYPE_NAMES.get(problem.split(":", 1)[1], problem)
        return (f"❌ Это ссылка {platform}, а выбран тип {_TYPE_NAMES.get(source_type, source_type)}. "
                f"Нажмите «Главное меню» и добавьте его как {platform}.")
    if problem:
        example = {"telegram": "https://t.me/имя_канала, @имя_канала или ссылка-приглашение https://t.me/+…",
                   "vk": "https://vk.com/имя_группы или club123"}.get(source_type, "")
        return f"❌ Не похоже на адрес {_TYPE_NAMES.get(source_type, source_type)}. Пример: {example}"
    match = address_book.parse(source_type, value).match
    city = db.get_sources_by_folder(folder_id)
    place = numbers(city)
    same = next((s for s in city
                 if s['type'] == source_type and address_book.parse(s['type'], s['value']).match == match), None)
    if same:
        return (f"❌ Этот источник уже есть в городе: {place[same['id']]}. "
                f"{_TYPE_ICONS.get(same['type'], same['type'])} {short_name(same)}\n{source_url(same)}")
    return None


def numbers(sources: list) -> dict:
    """Номер источника - место в общем списке города (по времени добавления),
    один и тот же на любой странице и при любом фильтре (08.11)."""
    return {s['id']: i for i, s in enumerate(sources, 1)}


# ---------------------------------------------------------------------------
# RSS нормализация
# ---------------------------------------------------------------------------

def _normalize_rss_url(url: str) -> str:
    """Конвертирует любую ссылку Яндекс/Google News в рабочий RSS URL."""
    from urllib.parse import urlparse, parse_qs
    url = url.strip()
    if any(x in url for x in ['.rss', '/rss', 'rss=', 'format=rss', 'feed=rss']):
        return url
    try:
        parsed = urlparse(url)
        domain = parsed.netloc.lower()
    except ValueError:              # неразборчивый адрес: дальше его отклонит проверка адреса
        return url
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
    return city_kb([city_button(f, f"{cb_prefix}{f['id']}") for f in folders],
                   [btn_callback("◀ Главное меню", cancel_payload)])      # этот выход ведёт в главное меню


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
    number = numbers(sources)

    # Строки источников: «15. 📘 typical_chelyabinsk»
    for s in page_sources:
        icon = _TYPE_ICONS.get(s['type'], s['type']).split(" ", 1)[0]
        rows.append([btn_callback(f"{number[s['id']]}. {icon} {short_name(s)}", f"src_action_{s['id']}")])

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
        label = f"✓ {flabel.split(' ', 1)[1]}" if ftype == type_filter else flabel   # «[📋 Все]» не влезал
        filter_row.append(btn_callback(label, f"src_filter_{folder_id}_{ftype}"))
    rows.append(filter_row)

    # Управление; выключенных бот не читает - кнопка видна, только когда они есть
    manage = [btn_callback("➕ Добавить источник", f"addsrc_city_{folder_id}")]
    off = len(db.get_disabled_sources(folder_id))
    if off:
        manage.append(btn_callback(f"⛔ Выключенные ({off})", f"src_off_{folder_id}_0"))
    rows.append(manage)
    rows.append([btn_back("◀ Назад к городам", "back_to_cities_sources"), btn_callback("◀ Главное меню", "back_to_main_menu")])

    return rows


def _source_type_kb(folder_id: int) -> list:
    return build_list_kb([], [
        btn_callback("📘 VK группа",      "src_type_vk"),
        btn_callback("✈️ Telegram канал", "src_type_telegram"),
        btn_callback("📰 RSS лента",      "src_type_rss"),
        btn_callback("◀ Главное меню", "cancel_add_source"),
    ])


def _src_action_kb(source_id: int, folder_id: int) -> list:
    return build_list_kb([], [
        btn_callback("🗑 Удалить источник", f"del_source_{source_id}"),
        btn_back("◀ Назад",               f"src_list_{folder_id}"),
        btn_callback("◀ Главное меню", "back_to_main_menu"),
    ])


def _off_action_kb(source_id: int, folder_id: int, page: int = 0) -> list:
    return build_list_kb([], [
        btn_callback("✅ Включить", f"src_on_{source_id}_{page}"),
        btn_callback("🗑 Удалить источник", f"del_source_{source_id}_{page}"),
        btn_back("◀ Назад", f"src_off_{folder_id}_{page}"),
        btn_callback("◀ Главное меню", "back_to_main_menu"),
    ])


def disabled_why(source: dict) -> str:
    """Когда и почему выключен: «17.11.2026: VK 15: доступ к стене закрыт»."""
    at = source.get('disabled_at')
    when = f"{clock.to_msk(datetime.fromisoformat(str(at)[:19])):%d.%m.%Y}" if at else ""   # админу - МСК
    reason = source.get('disabled_reason') or "причина не записана (выключен до 17.11.2026)"
    return f"{when}: {reason}" if when else reason


def _off_screen(folder_id: int, page: int = 0, note: str | None = None) -> tuple:
    """Выключенные источники города: бот их не читает. Пусто - список города."""
    off = db.get_disabled_sources(folder_id)
    if not off:
        return _list_screen(folder_id, note)
    folder = db.get_folder_by_id(folder_id) or {"name": f"#{folder_id}"}
    pages = (len(off) - 1) // _PER_PAGE + 1
    page = min(max(page, 0), pages - 1)
    rows = [[btn_callback(f"{_TYPE_ICONS.get(s['type'], s['type']).split(' ', 1)[0]} {short_name(s)}",
                          f"src_action_{s['id']}_{page}")]          # страница - для «Назад» и «Включить»
            for s in off[page * _PER_PAGE:(page + 1) * _PER_PAGE]]
    nav = []
    if page > 0:
        nav.append(btn_callback(f"◀ {page}", f"src_off_{folder_id}_{page - 1}"))
    if page + 1 < pages:
        nav.append(btn_callback(f"{page + 2} ▶", f"src_off_{folder_id}_{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([btn_back("◀ К источникам", f"src_list_{folder_id}"),
                 btn_callback("◀ Главное меню", "back_to_main_menu")])
    text = (f"⛔ Выключенные источники «{folder['name']}»: {len(off)}"
            + (f" | стр. {page + 1}/{pages}" if pages > 1 else "")
            + "\nБот их не читает. Откройте источник, чтобы включить или удалить.")
    return with_note(note, text), rows


def _deleted_src_kb(folder_id: int) -> list:
    return [
        [btn_back("◀ К источникам", f"src_list_{folder_id}")],
        [btn_callback("🏠 Главное меню", "cancel_sources")],
    ]


def _confirm_del_src_kb(source_id: int, page: str = "") -> list:
    """page - «_N»: страница списка выключенных, откуда пришли (17.11)."""
    return [
        [btn_callback("✅ Да, удалить", f"confirm_del_source_{source_id}{page}")],
        [btn_callback("❌ Нет",          f"src_action_{source_id}{page}")],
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


def _list_screen(folder_id: int, note: str | None = None) -> tuple:
    """Источники города, итог действия - первой строкой (07.11)."""
    sources = db.get_sources_by_folder(folder_id)
    folder = db.get_folder_by_id(folder_id) or {"name": f"#{folder_id}"}
    return with_note(note, _sources_text(folder, sources, 'all', 0)), _sources_list_kb(sources, folder_id)


async def _finish(bot, update: Update, user_id: int, wait_mid, text, kb, mark=None) -> None:
    """Итог ввода: в сообщение «⏳ Проверяю…», если оно есть (оно и становится
    экраном, если админ за время проверки ничего не нажимал и не писал),
    иначе новым экраном внизу чата."""
    if wait_mid:
        from max_api.dispatcher import activity
        try:
            await bot.edit_message(wait_mid, text, attachments=[inline_keyboard(kb)])
            if activity(user_id) == mark:
                await set_screen(bot, user_id, wait_mid)
            return
        except Exception as e:
            log.warning(f"[SRC] итог не встал в «Проверяю»: {type(e).__name__}: {e}")
    await open_menu(bot, update, user_id, text, kb)


# ---------------------------------------------------------------------------
# Регистрация хендлеров
# ---------------------------------------------------------------------------

def register(dp: MaxDispatcher) -> None:

    # ------------------------------------------------------------------
    # /sources
    # ------------------------------------------------------------------
    @dp.on_message("/sources")
    async def cmd_sources(update: Update, bot) -> None:
        user_id = update.user_id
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
    async def cb_show_sources(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id = update.callback_id
        payload = update.callback_data or ""
        folder_id = int(payload.split("_")[2])

        sources = db.get_sources_by_folder(folder_id)
        folder = db.get_folder_by_id(folder_id)
        text = _sources_text(folder, sources, 'all', 0)

        msg_mid = update.message_id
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
    async def cb_src_page(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id = update.callback_id
        payload = update.callback_data or ""
        # src_page_{folder_id}_{page}_{type_filter}
        parts = payload.split("_")
        folder_id = int(parts[2])
        page = int(parts[3])
        type_filter = parts[4] if len(parts) > 4 else 'all'

        sources = db.get_sources_by_folder(folder_id)
        folder = db.get_folder_by_id(folder_id)
        text = _sources_text(folder, sources, type_filter, page)

        msg_mid = update.message_id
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
    async def cb_src_filter(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id = update.callback_id
        payload = update.callback_data or ""
        # src_filter_{folder_id}_{type}
        parts = payload.split("_")
        folder_id = int(parts[2])
        type_filter = parts[3]

        sources = db.get_sources_by_folder(folder_id)
        folder = db.get_folder_by_id(folder_id)
        text = _sources_text(folder, sources, type_filter, 0)

        msg_mid = update.message_id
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
    async def cb_back_sources(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id = update.callback_id
        folders = db.get_folders()
        msg_mid = update.message_id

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
    async def cb_source_action(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id = update.callback_id
        payload = update.callback_data or ""
        source_id = int(payload.split("_")[2])

        src = db.get_source(source_id)
        if not src:
            await bot.answer_callback(cb_id, "Источник не найден")
            return

        folder = db.get_folder_by_id(src['folder_id'])
        icon = _TYPE_ICONS.get(src['type'], src['type'])
        if src['is_active']:
            city = db.get_sources_by_folder(src['folder_id'])
            place = numbers(city).get(source_id)
            head = f"Источник {place} из {len(city)} · {folder['name']}" if place else folder['name']
            text = Markup("<b>{}</b>\n\n{} {}\n🔗 {}").format(head, icon, short_name(src), source_url(src))
            kb = _src_action_kb(source_id, src['folder_id'])
        else:
            text = Markup("<b>⛔ Выключен · {}</b>\n\n{} {}\n🔗 {}\n\n{}\nВключённый бот прочитает "
                          "в ближайшем цикле.").format(folder['name'], icon, short_name(src), source_url(src),
                                                       disabled_why(src))
            parts = payload.split("_")                    # src_action_{id}_{страница выключенных}
            kb = _off_action_kb(source_id, src['folder_id'], int(parts[3]) if len(parts) > 3 else 0)

        msg_mid = update.message_id
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text, attachments=[inline_keyboard(kb)])
            except Exception as e:
                log.error(f"[SRC_ACTION] error: {e}")
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Удалить источник — подтверждение
    # ------------------------------------------------------------------
    @dp.on_callback("del_source_")
    async def cb_del_source_confirm(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id = update.callback_id
        payload = update.callback_data or ""
        source_id = int(payload.split("_")[2])

        src = db.get_source(source_id)
        if not src:
            await bot.answer_callback(cb_id, "Источник не найден")
            return

        msg_mid = update.message_id
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"⚠️ Удалить источник «{short_name(src)}»?",
                    attachments=[inline_keyboard(_confirm_del_src_kb(
                        source_id, f"_{payload.split('_')[3]}" if len(payload.split("_")) > 3 else ""))],
                )
            except Exception as e:
                log.error(f"[DEL_SRC] error: {e}")
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Удалить источник — подтверждено
    # ------------------------------------------------------------------
    @dp.on_callback("confirm_del_source_")
    async def cb_del_source_confirmed(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id = update.callback_id
        payload = update.callback_data or ""
        parts = payload.split("_")                  # confirm_del_source_{id}[_{страница выключенных}]
        source_id = int(parts[3])
        page = int(parts[4]) if len(parts) > 4 else 0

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
        msg_mid = update.message_id
        note = f"✅ Источник «{short_name(src)}» удалён."
        if src['is_active']:
            text, kb = note, _deleted_src_kb(src['folder_id'])
        else:                       # из «⛔ Выключенные» - туда же, итог первой строкой
            text, kb = _off_screen(src['folder_id'], page, note)
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text, attachments=[inline_keyboard(kb)])
            except Exception as e:
                log.error(f"[DEL_SRC] error: {e}")
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Выключенные источники города и «Включить» (17.11)
    # ------------------------------------------------------------------
    @dp.on_callback("src_off_")
    async def cb_off_list(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        parts = (update.callback_data or "").split("_")      # src_off_{folder_id}_{page}
        text, kb = _off_screen(int(parts[2]), int(parts[3]) if len(parts) > 3 else 0)
        if update.message_id:
            try:
                await bot.edit_message(update.message_id, text, attachments=[inline_keyboard(kb)])
            except Exception as e:
                log.error(f"[SRC_OFF] error: {e}")
        await bot.answer_callback(update.callback_id)

    @dp.on_callback("src_on_")
    async def cb_enable_source(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        parts = (update.callback_data or "").split("_")      # src_on_{id}_{страница}
        source_id, page = int(parts[2]), int(parts[3]) if len(parts) > 3 else 0
        src = db.get_source(source_id)
        if not src:
            await bot.answer_callback(update.callback_id, "Источник не найден")
            return
        if db.enable_source(source_id):
            log.info(f"[SOURCE] enabled id={source_id} {src['type']} {src['value']} "
                     f"folder={src['folder_id']} by admin={user_id} (was: {src.get('disabled_reason')})")
        # второе нажатие, пока экран не сменился: уже включён первым - тот же итог
        text, kb = _off_screen(src['folder_id'], page, f"✅ Включён: {short_name(src)}. Бот прочитает его "
                                                    f"в ближайшем цикле.")
        if update.message_id:
            try:
                await bot.edit_message(update.message_id, text, attachments=[inline_keyboard(kb)])
            except Exception as e:
                log.error(f"[SRC_ON] error: {e}")
        await bot.answer_callback(update.callback_id)

    # ------------------------------------------------------------------
    # Закрыть список источников
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_sources")
    async def cb_cancel_sources(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        await show_main(bot, update, user_id)


    # ------------------------------------------------------------------
    # /add_source — старт FSM
    # ------------------------------------------------------------------
    @dp.on_message("/add_source")
    async def cmd_add_source(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        clear_state(user_id)
        folders = db.get_folders()
        if not folders:
            await open_menu(bot, update, user_id,
                "📭 Нет добавленных городов. Сначала создайте город через /cities.",
                [[btn_callback("◀ Главное меню", "cancel_add_source")]])
            return
        await open_menu(bot, update, user_id,
            "🏙 Выберите город, в который добавить источник:",
            _folders_kb(folders, "addsrc_city_", "cancel_add_source"))

    # ------------------------------------------------------------------
    # Выбор города → выбор типа источника
    # ------------------------------------------------------------------
    @dp.on_callback("addsrc_city_")
    async def cb_addsrc_city(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id = update.callback_id
        payload = update.callback_data or ""
        folder_id = int(payload.split("_")[2])

        user_target_folder[user_id] = folder_id
        set_state(user_id, SourceStates.waiting_type)

        msg_mid = update.message_id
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
    async def cb_src_type(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        cb_id = update.callback_id

        if not in_state(user_id, SourceStates.waiting_type):
            await bot.answer_callback(cb_id, "⚠️ Начните заново через /add_source")
            return

        payload = update.callback_data or ""
        source_type = payload.split("_")[2]
        user_source_type[user_id] = source_type
        set_state(user_id, SourceStates.waiting_value)

        hints = {
            'vk': (
                Markup("Введите ID или короткий адрес группы VK\n\n"
                "Пример: <code>club215921691</code> или <code>novgorod_life</code>")
            ),
            'telegram': (
                Markup("Введите username канала\n\n"
                "Пример: <code>@novgorodtop</code> или <code>novgorodtop</code>")
            ),
            'rss': (
                Markup("Введите URL RSS-ленты или ссылку Яндекс.Новостей — я сам конвертирую.\n\n"
                "Примеры:\n"
                "• <code>https://news.yandex.ru/Novgorod.rss</code>\n"
                "• <code>https://yandex.ru/news/search?text=Новгород</code>\n"
                "• <code>https://rss.example.com/feed.xml</code>")
            ),
        }
        hint = hints.get(source_type, "Введите значение источника:")

        msg_mid = update.message_id
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    Markup("🔗 ") + hint,
                    attachments=[inline_keyboard([[btn_callback("◀ Главное меню", "cancel_add_source")]])],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Отмена добавления
    # ------------------------------------------------------------------
    @dp.on_callback("cancel_add_source")
    async def cb_cancel_add_source(update: Update, bot) -> None:
        user_id = update.user_id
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
    async def fsm_source_value(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, SourceStates.waiting_value):
            return

        value = update.text.strip()
        chat_id = update.chat_id or user_id

        # Ошибка ввода: выход сбрасывает ввод и ведёт в главное меню - и
        # называется так (решение 07.11: «Отмена», ведущая в меню, - «◀ Главное меню»)
        cancel = [[btn_callback("◀ Главное меню", "cancel_add_source")]]
        if not value:
            await bot.send_message(
                chat_id=chat_id,
                text="❌ Значение не может быть пустым. Попробуйте ещё раз:",
                attachments=[inline_keyboard(cancel)],
            )
            return True

        folder_id = user_target_folder.pop(user_id, None)
        source_type = user_source_type.pop(user_id, None)
        clear_state(user_id)

        # Город и тип сохраняют предыдущие шаги. Если их нет (словарь
        # user_target_folder общий со сценарием каналов), запись в базу упала бы
        # на NOT NULL и оставила бы базу заблокированной на запись (#42).
        if folder_id is None or source_type is None:
            await open_menu(bot, update, user_id, "⚠️ Данные потеряны. Начните заново через /add_source",
                            [[btn_callback("◀ Главное меню", "back_to_main_menu")]])
            return True

        # Нормализация RSS
        if source_type == 'rss':
            normalized = _normalize_rss_url(value)
            if normalized != value:
                log.info(f"[RSS] {value} -> {normalized}")
            value = normalized

        # Ссылка другой площадки (выбран VK, прислан t.me/...) и источник,
        # который в городе уже есть в любой форме записи (11.11): говорим, что
        # не так, и ждём другой адрес - до проверки ленты по сети.
        problem = _source_problem(folder_id, source_type, value)
        if problem:
            user_target_folder[user_id] = folder_id
            user_source_type[user_id] = source_type
            set_state(user_id, SourceStates.waiting_value)
            await bot.send_message(chat_id=chat_id, text=f"{problem}\n\nПришлите другой адрес или нажмите «Главное меню».",
                                   attachments=[inline_keyboard(cancel)])
            log.info(f"[SRC] админ {user_id}: город {folder_id} {source_type} "
                     f"{address_book.safe_for_log(source_type, value)} не добавлен: {problem.splitlines()[0]}")
            return True

        if source_type == 'rss':
            # Лимит 10 RSS на город
            rss_count = db.get_rss_sources_count(folder_id)
            if rss_count >= 10:
                await open_menu(bot, update, user_id,
                                *_list_screen(folder_id, "❌ Достигнут лимит RSS источников (10) для этого города."))
                return True

            # Валидация RSS: «⏳ Проверяю…» потом становится итоговым экраном (07.11)
            from max_api.dispatcher import activity
            from state import get_state
            mark = activity(user_id)
            wait_msg = await bot.send_message(chat_id=chat_id, text="⏳ Проверяю RSS ленту...")
            wait_mid = message_id_of(wait_msg)
            ok, err = await _validate_rss_url(value)
            if not ok:
                # Ввод ждёт исправленную ссылку, «Отмена» - выход. Админ за время
                # проверки начал другой ввод - его не перебиваем.
                if get_state(user_id) is None and activity(user_id) == mark:
                    user_target_folder[user_id] = folder_id
                    user_source_type[user_id] = source_type
                    set_state(user_id, SourceStates.waiting_value)
                await _finish(bot, update, user_id, wait_mid,
                              f"❌ Не удалось подключиться к RSS ленте:\n{err}\n\nПроверьте ссылку и пришлите снова.",
                              cancel, mark)
                return True
        else:
            wait_mid = mark = None

        db.add_source(folder_id, source_type, value, value)
        type_name = _TYPE_NAMES.get(source_type, source_type)
        icon = _TYPE_ICONS.get(source_type, '')
        url = address_book.parse(source_type, value).url
        log.info(f"[SRC] админ {user_id}: город {folder_id} + {source_type} {address_book.safe_for_log(source_type, value)}")
        # Итог - на списке источников города (раньше - сообщение без кнопок,
        # пропадавшее через 15 с).
        await _finish(bot, update, user_id, wait_mid,
                      *_list_screen(folder_id, f"✅ Источник добавлен: {icon} {url}" if icon
                                    else f"✅ Источник добавлен ({type_name}): {url}"), mark=mark)
        return True
