# handlers/_kb.py
"""
Вспомогательные функции для хэндлеров:
  - Билдеры inline-клавиатур (чтобы не дублировать код)
  - Guard: проверка ADMIN_ID
"""
from typing import List, Optional
from max_api import Markup, Update, btn_callback, message_id_of
from config import ADMIN_IDS, OWNER_IDS


# ---------------------------------------------------------------------------
# Guard: разрешаем только администратору
# ---------------------------------------------------------------------------

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def is_owner(user_id: int) -> bool:
    """Владелец: меняет настройки ИИ-фильтра (#26). Только среди админов."""
    return user_id in OWNER_IDS and user_id in ADMIN_IDS


# ---------------------------------------------------------------------------
# Итог действия на экране
# ---------------------------------------------------------------------------

def with_note(note: str | None, text: "str | Markup") -> "str | Markup":
    """Итог действия - первой строкой экрана (23.10, владелец: результат на
    экране, всплывашка - только если успела)."""
    if not note:
        return text
    if isinstance(text, Markup):
        return Markup("{}\n\n").format(note) + text
    return f"{note}\n\n{text}"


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


def checkbox(label: str, checked: bool) -> str:
    return f"✓ {label}" if checked else label


def pick_kb(items: list, selected: set, prefix: str, footer: List[List[dict]], columns: int = 1) -> list:
    """Выбор галочками (реклама, города срочных): пункты, "Выбрать все" /
    "Снять все", под ними ряды footer. items - [(ключ, подпись)], нажатие -
    f"{prefix}|{ключ}", все сразу - f"{prefix}|all". Пункты - по columns в
    ряд, а если рядов не хватает (лимит MAX), в несколько столбцов."""
    buttons = [btn_callback(checkbox(label, key in selected), f"{prefix}|{key}") for key, label in items]
    all_selected = bool(items) and all(key in selected for key, _ in items)
    rows = [[btn_callback("Снять все" if all_selected else "Выбрать все", f"{prefix}|all")]] + footer
    return grid(buttons, len(rows), columns) + rows


def toggle(selected: list, key, all_keys: list) -> list:
    """Галочка: key - переключить один пункт, "all" - выбрать все или снять все."""
    if key == "all":
        return [] if all(k in selected for k in all_keys) else list(all_keys)
    return [k for k in selected if k != key] if key in selected else selected + [key]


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
        [btn_callback("Ред. медиа",                      f"post_media|{pid}")],
        [btn_callback("📢 Выбрать город для публикации", f"choose_publish_city|{pid}")],
    ]
    nav = []
    if prev_id:
        nav.append(btn_callback("◀ Пред.", f"post|{prev_id}"))
    nav.append(btn_callback("◀ К списку", "back_to_posts_list"))
    if next_id:
        nav.append(btn_callback("След. ▶", f"post|{next_id}"))
    rows.append(nav)
    rows.append([btn_callback("◀ Главное меню", "cancel_posts")])        # «К списку» - выше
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


MAIN_MENU_TEXT = Markup("📌 <b>Главное меню</b>")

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


async def edit_or_send(bot, mid, chat_id, text, attachments=None):
    """Пробует отредактировать mid, при неудаче логирует и шлёт новое сообщение.
    Возвращает финальный mid (или None при полной неудаче)."""
    import logging as __log2
    __logger2 = __log2.getLogger(__name__)
    kwargs = {}
    if attachments is not None:
        kwargs['attachments'] = attachments
    if mid:
        try:
            await bot.edit_message(mid, text, **kwargs)
            return mid
        except Exception as e:
            __logger2.warning(f"edit_or_send: edit_message не удался (mid={mid}): {e}")
    try:
        resp = await bot.send_message(chat_id=chat_id, text=text, **kwargs)
        return message_id_of(resp)
    except Exception as e:
        __logger2.error(f"edit_or_send: send_message fallback не удался: {e}")
        return None


async def set_screen(bot, user_id: int, mid) -> None:
    """Сообщение mid - новый рабочий экран админа (1.1, решение владельца
    06.11): прежний удаляется, чтобы у админа не висело второе, старое меню.
    Где экран, бот помнит в базе (state.user_main_msg_id) - и после
    перезапуска. Не удалилось (сообщение старше 48 часов, MAX отказал) -
    просто забывается."""
    import logging as __log
    from state import user_main_msg_id
    if not mid:
        return
    old = user_main_msg_id.get(user_id)
    if old and str(old) != str(mid):
        try:
            await bot.delete_message(old)
        except Exception as e:
            __log.getLogger(__name__).warning(f"[SCREEN] прежний экран админа {user_id} не удалился "
                                              f"(mid={old}): {type(e).__name__}: {e}")
    user_main_msg_id[user_id] = mid


def forget_screen(user_id: int, mid) -> None:
    """Сообщение mid удалено самим ботом (приглашение к правке текста): если
    это был рабочий экран админа, следующий экран не пытается удалить его ещё
    раз (ложный WARNING [SCREEN])."""
    from state import user_main_msg_id
    if mid and str(user_main_msg_id.get(user_id)) == str(mid):
        user_main_msg_id.pop(user_id, None)


async def show_main(bot, update: Update, user_id: int) -> None:
    """Главное меню: правкой сообщения с кнопкой (callback), иначе новым сообщением внизу чата."""
    import logging as __log
    __logger = __log.getLogger(__name__)
    from state import user_main_msg_id
    from max_api import inline_keyboard as __ik

    cb_id = None
    try:
        cb_id = update.callback_id
    except Exception:
        pass

    msg_mid = None
    try:
        msg_mid = update.message_id
    except Exception:
        pass

    # Callback — редактируем то сообщение где нажали
    if cb_id and msg_mid:
        try:
            await bot.edit_message(msg_mid, MAIN_MENU_TEXT, attachments=[__ik(main_menu_kb())])
            await set_screen(bot, user_id, msg_mid)          # кнопка на другом сообщении - прежний экран убрать
            # Меню встало в сообщение предпросмотра /posts («Главное меню» с экрана
            # медиа): уборка предпросмотров его больше не удаляет.
            from state import user_preview_msg_ids
            if str(msg_mid) in [str(m) for m in user_preview_msg_ids.get(user_id, [])]:
                user_preview_msg_ids[user_id] = [m for m in user_preview_msg_ids[user_id] if str(m) != str(msg_mid)]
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
    chat_id = update.chat_id or user_id
    if cb_id and msg_mid:
        try: await bot.delete_message(msg_mid)
        except Exception as e:
            __logger.warning(f"show_main: сообщение с кнопкой не удалилось (mid={msg_mid}): {e}")
        if str(user_main_msg_id.get(user_id)) == str(msg_mid):
            user_main_msg_id.pop(user_id, None)

    resp = await bot.send_message(chat_id=chat_id, text=MAIN_MENU_TEXT, attachments=[__ik(main_menu_kb())])
    await set_screen(bot, user_id, message_id_of(resp))


async def open_menu(bot, update: Update, user_id: int,
                    text: "str | Markup", kb: list) -> str:
    """
    Экран админа (один рабочий экран, 1.1):
    - callback: редактируем то сообщение, на котором нажали кнопку (msg_mid);
      если рабочим экраном было другое сообщение - оно удаляется
    - команда (/cities и т.д.): шлём новое внизу чата и удаляем прежний экран.
      Саму команду админа не удаляем: в диалоге MAX даёт боту удалять только
      свои сообщения (#36)
    """
    from max_api import inline_keyboard as _ik

    chat_id = update.chat_id or user_id
    kwargs = dict(attachments=[_ik(kb)])

    # Определяем: это callback или текстовая команда
    is_cb = False
    cb_id = None
    try:
        cb_id = update.callback_id
        if cb_id:
            is_cb = True
    except Exception:
        pass

    msg_mid = None
    try:
        msg_mid = update.message_id
    except Exception:
        pass

    if is_cb:
        # Callback — редактируем текущее сообщение
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text, **kwargs)
                await set_screen(bot, user_id, msg_mid)      # кнопка на другом сообщении - прежний экран убрать
                try: await bot.answer_callback(cb_id)
                except Exception: pass
                return msg_mid
            except Exception:
                pass
        try: await bot.answer_callback(cb_id)
        except Exception: pass
    else:
        # Текстовая команда (1.1, решение владельца 06.11): экран - новым
        # сообщением внизу чата, прежний удаляется (set_screen). Раньше
        # правилось прежнее сообщение - оно могло быть далеко вверху чата.
        resp = await bot.send_message(chat_id=chat_id, text=text, **kwargs)
        mid = message_id_of(resp)
        await set_screen(bot, user_id, mid)
        return mid

    # callback fallback — шлём новое если edit не вышел
    resp = await bot.send_message(chat_id=chat_id, text=text, **kwargs)
    mid = message_id_of(resp)
    await set_screen(bot, user_id, mid)
    return mid


def post_restart_kb() -> list:
    """Выход из пустого списка постов: /posts заново или главное меню."""
    return [[btn_callback("📰 Открыть /posts", "restart_posts")],
            [btn_callback("◀ Главное меню", "back_to_main_menu")]]
