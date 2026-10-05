# handlers/_kb.py
"""
Вспомогательные функции для хэндлеров:
  - Билдеры inline-клавиатур (чтобы не дублировать код)
  - Guard: проверка ADMIN_ID
  - Извлечение mid из ответа MAX API
"""
from typing import List, Optional
from max_api import btn_callback
from config import ADMIN_IDS


# ---------------------------------------------------------------------------
# Guard: разрешаем только администратору
# ---------------------------------------------------------------------------

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


# ---------------------------------------------------------------------------
# Извлечение mid из ответа bot.send_message / bot.edit_message
# ---------------------------------------------------------------------------

def extract_mid(api_response: dict) -> Optional[str]:
    """Извлекает строковый mid из ответа POST /messages."""
    mid = api_response.get('message', {}).get('body', {}).get('mid')
    return str(mid) if mid is not None else None


# ---------------------------------------------------------------------------
# Универсальный билдер: список кнопок по одной в строке + управляющие кнопки
# ---------------------------------------------------------------------------

def build_list_kb(
    items: List[dict],          # [{"text": "...", "payload": "..."}]
    extra: List[dict] = None,   # дополнительные кнопки (тоже btn_callback-dict)
) -> List[List[dict]]:
    """
    Строит клавиатуру: каждый item — отдельная строка.
    extra — дополнительные кнопки внизу (тоже по одной в строке).

    Пример:
        kb = build_list_kb(
            [btn_callback("Москва", "city_1"), btn_callback("Питер", "city_2")],
            extra=[btn_callback("➕ Добавить", "add_city"), btn_callback("❌ Закрыть", "cancel")]
        )
    """
    rows = [[item] for item in items]
    if extra:
        rows += [[item] for item in extra]
    return rows


# ---------------------------------------------------------------------------
# Кнопки городов (06.10). Раньше каждый экран раскладывал города по-своему, и
# одна и та же клавиатура, открытая через "Назад", менялась с двух столбцов на
# один. Теперь все экраны выбора города строят кнопки только здесь: 2 столбца,
# короткое имя, порядок - db.get_folders() (folders.position). В кнопке - номер
# папки, позиция влияет только на место кнопки.
# ---------------------------------------------------------------------------

KB_MAX_ROWS = 30              # лимиты клавиатуры MAX: 30 рядов, 7 кнопок в ряду
KB_MAX_PER_ROW = 7
CITY_COLUMNS = 2
CITY_NAME_MAX = 16            # длиннее - обрезается с "…"; 16 - "Великий Новгород" целиком
_CITY_NAME_SEPARATORS = (" | ", " - ", " — ", " – ")


def short_city_name(name: str) -> str:
    """"Сыктывкар - йозъяс Республики" -> "Сыктывкар…", "Кемерово | Кузбасс" ->
    "Кемерово…"; длинное без разделителя - по CITY_NAME_MAX с "…"."""
    for separator in _CITY_NAME_SEPARATORS:
        if separator in name:
            return name.split(separator, 1)[0].rstrip() + "…"
    if len(name) > CITY_NAME_MAX:
        return name[:CITY_NAME_MAX - 1].rstrip() + "…"
    return name


def city_button(folder: dict, payload: str, *, count: Optional[int] = None, prefix: str = "") -> dict:
    """Кнопка города: [prefix]короткое имя[ (count)]."""
    label = prefix + short_city_name(folder["name"])
    if count is not None:
        label += f" ({count})"
    return btn_callback(label, payload)


def grid(buttons: List[dict], footer_rows: int, columns: int) -> List[List[dict]]:
    """Кнопки по columns в ряд; если рядов не хватает (лимит MAX), столбцов
    больше, до KB_MAX_PER_ROW."""
    free = max(1, KB_MAX_ROWS - footer_rows)
    per_row = min(KB_MAX_PER_ROW, max(columns, -(-len(buttons) // free)))
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


def city_kb(cities: List[dict], footer: List[dict] = None) -> List[List[dict]]:
    """Города в 2 столбца, под ними управляющие кнопки по одной в ряд."""
    footer = footer or []
    return grid(cities, len(footer), CITY_COLUMNS) + [[button] for button in footer]


# ---------------------------------------------------------------------------
# Стандартные кнопки
# ---------------------------------------------------------------------------

def btn_cancel(payload: str = "cancel") -> dict:
    return btn_callback("❌ Отмена", payload)


def btn_back(text: str = "◀ Назад", payload: str = "back") -> dict:
    return btn_callback(text, payload)


def btn_close(payload: str = "close") -> dict:
    return btn_callback("❌ Закрыть", payload)


# ---------------------------------------------------------------------------
# Клавиатуры постов — используются в post_edit.py и posts.py
# (вынесены сюда чтобы избежать circular import)
# ---------------------------------------------------------------------------

def post_preview_kb(post_id: int, prev_id: int = None, next_id: int = None) -> list:
    """
    Кнопки предпросмотра поста (до выбора каналов).
    Показывается когда открыли пост из списка.
    prev_id / next_id — id соседних постов для навигации.
    """
    pid = str(post_id)
    rows = [
        [btn_callback("✏️ Редактировать текст",         f"edit_post_text|{pid}")],
        [btn_callback("🖼 Заменить фото/видео",          f"replace_photo|{pid}")],
        [btn_callback("📢 Выбрать город для публикации", f"choose_publish_city|{pid}")],
    ]
    nav = []
    if prev_id:
        nav.append(btn_callback("◀ Пред.", f"post|{prev_id}"))
    nav.append(btn_callback("◀ К списку", "back_to_posts_list"))
    if next_id:
        nav.append(btn_callback("След. ▶", f"post|{next_id}"))
    rows.append(nav)
    rows.append([btn_callback("❌ Отмена", f"cancel_publish|{pid}")])
    return rows


def post_publish_kb(post_id: int) -> list:
    """
    Кнопки действия (после выбора каналов).
    Показывается перед финальной публикацией.
    """
    pid = str(post_id)
    return [
        [btn_callback("🚀 Опубликовать сейчас", f"publish_now|{pid}")],
        [btn_callback("🕒 Отложить",             f"schedule_post|{pid}")],
        [btn_callback("📝 Изменить подпись",     f"edit_post_signature|{pid}")],
        [btn_callback("❌ Отмена",               f"cancel_publish|{pid}")],
    ]


MAIN_MENU_TEXT = "📌 <b>Главное меню</b>"

def main_menu_kb() -> list:
    return [
        [btn_callback("Посты",          "menu_posts"),
         btn_callback("Срочные",        "menu_urgent")],
        [btn_callback("План на сегодня","menu_today"),
         btn_callback("Автопилот",      "menu_autopilot")],
        [btn_callback("Отложенные",     "menu_scheduled")],
        [btn_callback("Города",         "menu_cities"),
         btn_callback("Источники",      "menu_sources")],
        [btn_callback("Каналы",         "menu_channels"),
         btn_callback("Стоп-слова",     "menu_stopwords")],
        [btn_callback("Реклама",        "menu_ad"),
         btn_callback("Помощь",         "menu_help")],
    ]


async def edit_or_send(bot, mid, chat_id, text, attachments=None, format=None):
    """Пробует отредактировать mid, при неудаче логирует и шлёт новое сообщение.
    Возвращает финальный mid (или None при полной неудаче)."""
    import logging as __log2
    __logger2 = __log2.getLogger(__name__)
    kwargs = {}
    if attachments is not None:
        kwargs['attachments'] = attachments
    if format:
        kwargs['format'] = format
    if mid:
        try:
            await bot.edit_message(mid, text, **kwargs)
            return mid
        except Exception as e:
            __logger2.warning(f"edit_or_send: edit_message не удался (mid={mid}): {e}")
    try:
        resp = await bot.send_message(chat_id=chat_id, text=text, **kwargs)
        return extract_mid(resp)
    except Exception as e:
        __logger2.error(f"edit_or_send: send_message fallback не удался: {e}")
        return None


async def show_main(bot, update: dict, user_id: int) -> None:
    """Редактирует текущее сообщение (callback) или old_mid (команда) в главное меню."""
    import logging as __log
    __logger = __log.getLogger(__name__)
    from state import user_main_msg_id
    from max_api import inline_keyboard as __ik

    cb_id = None
    try:
        cb_id = bot.extract_callback_id(update)
    except Exception:
        pass

    msg_mid = None
    try:
        msg_mid = bot.extract_message_id(update)
    except Exception:
        pass

    # Callback — редактируем то сообщение где нажали
    if cb_id and msg_mid:
        try:
            await bot.edit_message(msg_mid, MAIN_MENU_TEXT, format="html", attachments=[__ik(main_menu_kb())])
            user_main_msg_id[user_id] = msg_mid
            try: await bot.answer_callback(cb_id)
            except Exception: pass
            return
        except Exception:
            pass
        try: await bot.answer_callback(cb_id)
        except Exception: pass

    # Новое меню внизу чата. Если это была кнопка и правка не удалась, убираем
    # сообщение бота с этой кнопкой. Команду админа не трогаем: в диалоге MAX
    # даёт боту удалять только свои сообщения (#36).
    chat_id = bot.extract_chat_id(update) or user_id
    if cb_id and msg_mid:
        try: await bot.delete_message(msg_mid)
        except Exception: pass

    old_mid = user_main_msg_id.get(user_id)
    if old_mid:
        try:
            await bot.delete_message(old_mid)
        except Exception as e:
            __logger.warning(f"show_main: не удалось удалить старое меню (mid={old_mid}): {e}")
        user_main_msg_id.pop(user_id, None)

    resp = await bot.send_message(chat_id=chat_id, text=MAIN_MENU_TEXT, format="html", attachments=[__ik(main_menu_kb())])
    user_main_msg_id[user_id] = extract_mid(resp)


async def open_menu(bot, update: dict, user_id: int,
                    text: str, kb: list, fmt: str = None) -> str:
    """
    Переиспользует сообщения по стратегии:
    - callback: редактируем то сообщение, на котором нажали кнопку (msg_mid)
    - команда (/cities и т.д.): редактируем old_mid если знаем, иначе шлём
      новое и удаляем предыдущее главное сообщение бота. Саму команду админа
      не удаляем: в диалоге MAX даёт боту удалять только свои сообщения (#36)
    """
    from state import user_main_msg_id
    from max_api import inline_keyboard as _ik

    chat_id = bot.extract_chat_id(update) or user_id
    kwargs = dict(attachments=[_ik(kb)])
    if fmt:
        kwargs["format"] = fmt

    # Определяем: это callback или текстовая команда
    is_cb = False
    cb_id = None
    try:
        cb_id = bot.extract_callback_id(update)
        if cb_id:
            is_cb = True
    except Exception:
        pass

    msg_mid = None
    try:
        msg_mid = bot.extract_message_id(update)
    except Exception:
        pass

    if is_cb:
        # Callback — редактируем текущее сообщение
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text, **kwargs)
                user_main_msg_id[user_id] = msg_mid
                try: await bot.answer_callback(cb_id)
                except Exception: pass
                return msg_mid
            except Exception:
                pass
        try: await bot.answer_callback(cb_id)
        except Exception: pass
    else:
        # Текстовая команда: редактируем старое главное сообщение если знаем его
        old_mid = user_main_msg_id.get(user_id)
        if old_mid:
            try:
                await bot.edit_message(old_mid, text, **kwargs)
                return old_mid
            except Exception:
                user_main_msg_id.pop(user_id, None)

        # Нет старого — шлём новое
        resp = await bot.send_message(chat_id=chat_id, text=text, **kwargs)
        mid = extract_mid(resp)
        user_main_msg_id[user_id] = mid
        return mid

    # callback fallback — шлём новое если edit не вышел
    resp = await bot.send_message(chat_id=chat_id, text=text, **kwargs)
    mid = extract_mid(resp)
    user_main_msg_id[user_id] = mid
    return mid


def post_restart_kb() -> list:
    """Кнопка для выхода из тупика — перезапуск /posts."""
    return [[btn_callback("📰 Открыть /posts", "restart_posts")]]
