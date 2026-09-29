# handlers/ad.py
"""
/ad - создание и публикация рекламы.

Сценарий (переделан 30.09.2026, задача #13; несколько городов - #40):
  1. Текст                (FSM waiting_text, сообщение)
  2. Медиа, до 10 файлов  (FSM waiting_media, сообщения + кнопки "Готово" / "Без медиа")
  3. Города               (галочки, можно несколько, "Выбрать все", "Далее")
  4. Каналы               (галочки по каналам выбранных городов, "Выбрать все", "Далее")
  5. Подпись канала       (по умолчанию БЕЗ подписи, переключатель "С подписью")
  6. Предпросмотр         (админу приходит ровно тот пост, что уйдёт в первый канал)
     -> "Опубликовать сейчас" | "Запланировать" | "Назад" | "Отмена"
  7. Время (при "Запланировать"): Сегодня / Завтра / Другая дата (календарь)
     -> час 08-23 -> минуты :00/:15/:30/:45 -> подтверждение. Время московское.
  8. Итог по названиям каналов.

Всё управление идёт через одно "сообщение сценария" (user_ad_msg_id), которое
перерисовывается на каждом шаге. Предпросмотр - отдельное сообщение над ним,
удаляется при возврате, отмене и завершении.

Данные между шагами - user_ad_data[user_id]:
    text       str                                    текст рекламы (HTML)
    media      [{"type": "image"|"video", "token"}]   токены загруженных файлов
    cities     [folder_id, ...]                       выбранные города
    channels   [channel_id, ...]                      выбранные каналы (str), только из выбранных городов
    signature  bool                                   добавлять ли подпись канала
    date       "YYYY-MM-DD"                           выбранная дата (МСК)
    hour, minute int                                  выбранное время (МСК)
    preview_mids [mid, ...]                           сообщения предпросмотра

Отложенная реклама сохраняется в scheduled_posts по записи на канал; подпись,
если выбрана, вшивается в текст сразу (signature=None в записи), публикует её
scheduler/jobs.py -> _send_scheduled_ad. Формат медиа в записи и сборку
вложений из токенов ведёт utils/ad_media.py (один владелец для записи и чтения).
"""
import calendar
import logging
from datetime import date, datetime, timedelta, timezone

from database import Database
from handlers._kb import extract_mid, is_admin, open_menu, show_main
from max_api import (
    MaxDispatcher,
    btn_callback,
    inline_keyboard,
)
from state import AdStates, clear_state, in_state, set_state, user_ad_data, user_ad_msg_id
from utils import ad_media

log = logging.getLogger(__name__)
db = Database()

MAX_MEDIA = 10        # максимум файлов в рекламном посте
TEXT_LIMIT = 4000     # лимит текста сообщения MAX
MSK = timezone(timedelta(hours=3))   # Москва без перехода на летнее время с 2014 года
HOURS = range(8, 24)                 # часы публикации 08-23 (решено 30.09)
MINUTES = (0, 15, 30, 45)
KB_MAX_ROWS = 30                     # лимиты клавиатуры MAX: 30 рядов, 7 кнопок в ряду, 210 кнопок
KB_MAX_PER_ROW = 7
CALENDAR_MONTHS_AHEAD = 12

MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль",
          "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

TEXT_PROMPT = (
    "Отправьте текст рекламного сообщения.\n\n"
    "Поддерживается HTML-форматирование:\n"
    "<b>жирный</b>, <i>курсив</i>, "
    '<a href="https://example.com">ссылки</a>'
)
STALE = "Данные рекламы потеряны (бот перезапускался). Начните заново: /ad"
CITIES_PROMPT = "Отметьте города для рекламы и нажмите «Далее»."
CHANNELS_PROMPT = "Отметьте каналы для публикации и нажмите «Далее»."


# ---------------------------------------------------------------------------
# Время
# ---------------------------------------------------------------------------

def now_msk() -> datetime:
    """Текущее московское время без tzinfo. Вынесено в функцию, чтобы тесты
    могли подменить часы."""
    return datetime.now(timezone.utc).astimezone(MSK).replace(tzinfo=None)


def msk_to_utc(moment: datetime) -> datetime:
    """Московское время -> UTC без tzinfo: так scheduled_at хранится в базе
    и так его сравнивает get_pending_scheduled (сервер работает в UTC)."""
    return moment - timedelta(hours=3)


def _slots_left(day: date, hour: int, now: datetime) -> list:
    """Минуты этого часа выбранного дня, которые ещё в будущем."""
    return [m for m in MINUTES if datetime(day.year, day.month, day.day, hour, m) > now]


def _hours_left(day: date, now: datetime) -> list:
    return [h for h in HOURS if _slots_left(day, h, now)]


# ---------------------------------------------------------------------------
# Текст и медиа
# ---------------------------------------------------------------------------

def compose_text(text: str, signature: str | None) -> str:
    """Текст рекламы + подпись канала. Обрезается текст, а не подпись,
    чтобы подпись всегда дошла целиком."""
    sig_part = f"\n\n{signature}" if signature else ""
    return text[: TEXT_LIMIT - len(sig_part)] + sig_part


def _channel_signature(data: dict, channel_id: str) -> str | None:
    return db.get_publish_channel_signature(channel_id) if data.get("signature") else None


def _channel_folder(channel_id: str) -> int | None:
    return (db.get_publish_channel_by_channel_id(channel_id) or {}).get("folder_id")


def _channel_name(channel_id: str) -> str:
    channel = db.get_publish_channel_by_channel_id(channel_id)
    return (channel or {}).get("channel_name") or str(channel_id)


def _ad_data(user_id: int) -> dict:
    if user_id not in user_ad_data:
        user_ad_data[user_id] = {
            "text": "", "media": [], "cities": [], "channels": [],
            "signature": False, "preview_mids": [],
        }
    return user_ad_data[user_id]


def _is_complete(data: dict) -> bool:
    return bool(data.get("text") and data.get("channels"))


# ---------------------------------------------------------------------------
# Клавиатуры
# ---------------------------------------------------------------------------

def _btn_cancel() -> dict:
    return btn_callback("Отмена", "ad_cancel")


def _result_kb() -> list:
    """Итог публикации или планирования: сообщение остаётся на экране,
    до главного меню одно нажатие."""
    return [[btn_callback("Главное меню", "back_to_main_menu")]]


def _noop(text: str) -> dict:
    return btn_callback(text, "ad_noop")


def _media_kb(count: int) -> list:
    first = btn_callback("Готово", "ad_media_done") if count else btn_callback("Без медиа", "ad_media_skip")
    return [[first], [_btn_cancel()]]


def _grid(buttons: list, footer_rows: int) -> list:
    """Раскладывает кнопки выбора по рядам: по одной, пока влезают в лимит MAX
    по рядам, иначе в несколько столбцов (до 7). footer_rows - сколько рядов
    займут кнопки под списком."""
    free = KB_MAX_ROWS - footer_rows
    per_row = min(KB_MAX_PER_ROW, max(1, -(-len(buttons) // free)))
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


def _checkbox(label: str, checked: bool) -> str:
    return f"✓ {label}" if checked else label


def _pick_kb(items: list, selected: set, prefix: str, done: str, back: str | None) -> list:
    """Экран выбора галочками: список, "Выбрать все" / "Снять все", "Далее",
    "Назад" (если есть) и "Отмена". items - [(id, подпись)]."""
    buttons = [btn_callback(_checkbox(label, key in selected), f"{prefix}|{key}") for key, label in items]
    all_selected = bool(items) and all(key in selected for key, _ in items)
    footer = [
        [btn_callback("Снять все" if all_selected else "Выбрать все", f"{prefix}|all")],
        [btn_callback("Далее", done)],
        [btn_callback("Назад", back), _btn_cancel()] if back else [_btn_cancel()],
    ]
    return _grid(buttons, len(footer)) + footer


def _signature_kb(with_signature: bool) -> list:
    return [
        [btn_callback("● Без подписи" if not with_signature else "○ Без подписи", "ad_sig|0")],
        [btn_callback("● С подписью" if with_signature else "○ С подписью", "ad_sig|1")],
        [btn_callback("Далее", "ad_preview")],
        [btn_callback("Назад", "ad_back|channels"), _btn_cancel()],
    ]


def _preview_kb() -> list:
    return [
        [btn_callback("Опубликовать сейчас", "ad_publish_now")],
        [btn_callback("Запланировать", "ad_schedule")],
        [btn_callback("Назад", "ad_back|signature"), _btn_cancel()],
    ]


def _date_kb(now: datetime) -> list:
    today = now.date()
    rows = []
    if _hours_left(today, now):
        rows.append([btn_callback("Сегодня", f"ad_date|{today.isoformat()}")])
    rows.append([btn_callback("Завтра", f"ad_date|{(today + timedelta(days=1)).isoformat()}")])
    rows.append([btn_callback("Другая дата", f"ad_cal|{today.year}-{today.month:02d}")])
    rows.append([btn_callback("Назад", "ad_back|preview"), _btn_cancel()])
    return rows


def _add_months(year: int, month: int, delta: int) -> tuple:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def _calendar_kb(year: int, month: int, now: datetime) -> list:
    """Сетка месяца: 7 столбцов (лимит MAX - 7 кнопок в ряду, 30 рядов).
    Прошедшие дни и пустые клетки - неактивные кнопки с точкой (пустой текст
    кнопки API может не принять)."""
    today = now.date()
    first_allowed = (today.year, today.month)
    last_allowed = _add_months(today.year, today.month, CALENDAR_MONTHS_AHEAD)

    prev_ym = _add_months(year, month, -1)
    next_ym = _add_months(year, month, 1)
    nav = [
        btn_callback("<", f"ad_cal|{prev_ym[0]}-{prev_ym[1]:02d}") if (year, month) > first_allowed else _noop("·"),
        _noop(f"{MONTHS[month - 1]} {year}"),
        btn_callback(">", f"ad_cal|{next_ym[0]}-{next_ym[1]:02d}") if (year, month) < last_allowed else _noop("·"),
    ]
    rows = [nav, [_noop(d) for d in WEEKDAYS]]
    for week in calendar.Calendar(firstweekday=0).monthdayscalendar(year, month):
        row = []
        for day_number in week:
            if day_number == 0:
                row.append(_noop("·"))
                continue
            day = date(year, month, day_number)
            if day < today or not _hours_left(day, now):
                row.append(_noop("·"))
            else:
                row.append(btn_callback(str(day_number), f"ad_date|{day.isoformat()}"))
        rows.append(row)
    rows.append([btn_callback("Назад", "ad_schedule"), _btn_cancel()])
    return rows


def _hours_kb(day: date, now: datetime) -> list:
    hours = _hours_left(day, now)
    buttons = [btn_callback(f"{h:02d}", f"ad_hour|{h}") for h in hours]
    rows = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
    return rows + [[btn_callback("Назад", "ad_schedule"), _btn_cancel()]]


def _minutes_kb(day: date, hour: int, now: datetime) -> list:
    buttons = [btn_callback(f"{hour:02d}:{m:02d}", f"ad_min|{m}") for m in _slots_left(day, hour, now)]
    return [buttons, [btn_callback("Назад", f"ad_date|{day.isoformat()}"), _btn_cancel()]]


def _confirm_kb() -> list:
    return [
        [btn_callback("Подтвердить", "ad_confirm")],
        [btn_callback("Назад", "ad_hour|back"), _btn_cancel()],
    ]


# ---------------------------------------------------------------------------
# Сообщение сценария
# ---------------------------------------------------------------------------

async def _show(bot, chat_id: int, user_id: int, text: str, kb: list) -> None:
    """Перерисовывает сообщение сценария; если его нет или оно не редактируется -
    присылает новое."""
    attachments = [inline_keyboard(kb)] if kb else []    # [] убирает клавиатуру
    mid = user_ad_msg_id.get(user_id)
    if mid:
        try:
            await bot.edit_message(mid, text, attachments=attachments)
            return
        except Exception as e:
            log.warning(f"[AD] edit_message {mid} failed, sending a new message: {e}")
    resp = await bot.send_message(chat_id=chat_id, text=text, attachments=attachments or None)
    user_ad_msg_id[user_id] = extract_mid(resp)


async def _delete_preview(bot, data: dict) -> None:
    for mid in data.get("preview_mids", []):
        try:
            await bot.delete_message(mid)
        except Exception as e:
            log.warning(f"[AD] could not delete preview {mid}: {e}")
    data["preview_mids"] = []


async def _answer(bot, cb_id, text: str | None = None) -> None:
    try:
        await bot.answer_callback(cb_id, text, notification=bool(text))
    except Exception as e:
        log.warning(f"[AD] answer_callback failed: {e}")


def _cities_with_channels() -> list:
    """Города, в которых есть активные каналы: в остальные рекламу не отправить."""
    return [f for f in db.get_folders() if db.get_publish_channels_by_folder(f["id"])]


def _channels_of(cities: list) -> list:
    """Каналы выбранных городов в порядке городов на экране, а не в порядке
    нажатий: список не прыгает от того, какой город отметили первым."""
    channels = []
    for folder in db.get_folders():
        if folder["id"] in cities:
            channels.extend(db.get_publish_channels_by_folder(folder["id"]))
    return channels


def _toggle(selected: list, key, all_keys: list) -> list:
    """Галочка: key - переключить один пункт, "all" - выбрать все или снять все."""
    if key == "all":
        return [] if all(k in selected for k in all_keys) else list(all_keys)
    return [k for k in selected if k != key] if key in selected else selected + [key]


def _selected_names(data: dict) -> list:
    return [_channel_name(ch) for ch in data.get("channels", [])]


def _signature_label(data: dict) -> str:
    return "своя в каждом канале" if data.get("signature") else "без подписи"


def _chosen_moment(data: dict) -> datetime:
    day = date.fromisoformat(data["date"])
    return datetime(day.year, day.month, day.day, data["hour"], data["minute"])


# ---------------------------------------------------------------------------
# Вход в сценарий (команда /ad и кнопка "Реклама" в главном меню)
# ---------------------------------------------------------------------------

async def start_ad_flow(bot, update: dict, user_id: int) -> None:
    old = user_ad_data.pop(user_id, None)
    if old:
        await _delete_preview(bot, old)
    clear_state(user_id)
    user_ad_msg_id.pop(user_id, None)
    set_state(user_id, AdStates.waiting_text)
    mid = await open_menu(bot, update, user_id, TEXT_PROMPT, [[_btn_cancel()]], fmt="html")
    if not mid:
        from state import user_main_msg_id
        mid = user_main_msg_id.get(user_id)
    if mid:
        user_ad_msg_id[user_id] = mid


# ---------------------------------------------------------------------------
# Шаги сценария
# ---------------------------------------------------------------------------

async def _ask_media(bot, chat_id: int, user_id: int, note: str = "") -> None:
    count = len(_ad_data(user_id)["media"])
    text = (
        (f"{note}\n\n" if note else "")
        + f"Прикрепите фото или видео (до {MAX_MEDIA} файлов), можно по одному.\n"
        + f"Принято: {count} из {MAX_MEDIA}."
    )
    await _show(bot, chat_id, user_id, text, _media_kb(count))


async def _ask_city(bot, chat_id: int, user_id: int) -> None:
    folders = _cities_with_channels()
    if not folders:
        clear_state(user_id)
        user_ad_data.pop(user_id, None)
        await _show(bot, chat_id, user_id, "Нет городов с каналами. Сначала добавьте канал.", [[_btn_cancel()]])
        return
    set_state(user_id, AdStates.waiting_city)
    items = [(f["id"], f["name"]) for f in folders]
    kb = _pick_kb(items, set(_ad_data(user_id)["cities"]), "ad_city", "ad_cities_done", None)
    await _show(bot, chat_id, user_id, CITIES_PROMPT, kb)


async def _ask_channels(bot, chat_id: int, user_id: int) -> None:
    data = _ad_data(user_id)
    set_state(user_id, AdStates.waiting_channels)
    items = [(ch["channel_id"], ch["channel_name"]) for ch in _channels_of(data["cities"])]
    kb = _pick_kb(items, set(data["channels"]), "ad_toggle", "ad_channels_done", "ad_back|cities")
    await _show(bot, chat_id, user_id, CHANNELS_PROMPT, kb)


async def _ask_signature(bot, chat_id: int, user_id: int) -> None:
    data = _ad_data(user_id)
    text = (
        "Подпись канала\n\n"
        "Без подписи - реклама выйдет только с вашим текстом.\n"
        "С подписью - каждый канал добавит к рекламе свою подпись."
    )
    await _show(bot, chat_id, user_id, text, _signature_kb(data["signature"]))


async def _show_preview(bot, chat_id: int, user_id: int) -> None:
    """Предпросмотр: админу приходит ровно тот пост, что уйдёт в первый канал,
    а под ним - новое сообщение сценария с кнопками."""
    data = _ad_data(user_id)
    await _delete_preview(bot, data)

    first = data["channels"][0]
    post_text = compose_text(data["text"], _channel_signature(data, first))
    attachments = ad_media.to_attachments(data["media"])
    resp = await bot.send_message(chat_id=chat_id, text=post_text,
                                  attachments=attachments or None, format="html")
    preview_mid = extract_mid(resp)
    if preview_mid:
        data["preview_mids"].append(preview_mid)

    # Старое сообщение сценария остаётся выше предпросмотра - убираем его и
    # шлём новое под предпросмотром, чтобы кнопки были внизу.
    old_mid = user_ad_msg_id.pop(user_id, None)
    if old_mid:
        try:
            await bot.delete_message(old_mid)
        except Exception as e:
            log.warning(f"[AD] could not delete flow message {old_mid}: {e}")

    names = ", ".join(_selected_names(data))
    note = "\nВ каждом канале будет своя подпись." if data.get("signature") and len(data["channels"]) > 1 else ""
    text = (
        "Предпросмотр выше - так реклама выйдет в канале.\n\n"
        f"Каналы ({len(data['channels'])}): {names}\n"
        f"Подпись: {_signature_label(data)}{note}"
    )
    await _show(bot, chat_id, user_id, text, _preview_kb())


async def _ask_date(bot, chat_id: int, user_id: int) -> None:
    await _show(bot, chat_id, user_id, "Когда опубликовать? Время московское.", _date_kb(now_msk()))


async def _ask_hour(bot, chat_id: int, user_id: int) -> None:
    data = _ad_data(user_id)
    day = date.fromisoformat(data["date"])
    now = now_msk()
    if not _hours_left(day, now):
        await _show(bot, chat_id, user_id, "На этот день время уже прошло. Выберите другую дату.", _date_kb(now))
        return
    await _show(bot, chat_id, user_id, f"{day:%d.%m.%Y}: выберите час (МСК):", _hours_kb(day, now))


# ---------------------------------------------------------------------------
# Публикация
# ---------------------------------------------------------------------------

async def _publish_now(bot, data: dict) -> tuple:
    published, failed = [], []
    attachments = ad_media.to_attachments(data["media"])
    for channel_id in data["channels"]:
        name = _channel_name(channel_id)
        try:
            await bot.send_message(
                chat_id=int(channel_id),
                text=compose_text(data["text"], _channel_signature(data, channel_id)),
                attachments=attachments or None,
                format="html",
            )
            published.append(name)
        except Exception as e:
            log.error(f"[AD] publish to {channel_id} ({name}) failed: {e}")
            failed.append(f"{name} ({str(e)[:80]})")
    return published, failed


def _schedule(data: dict, moment_msk: datetime) -> int:
    media_json = ad_media.dump(data["media"])
    for channel_id in data["channels"]:
        db.add_scheduled_post(
            post_id=-1,                       # -1 = реклама, записи в posts нет
            channel_ids=[channel_id],
            scheduled_at=msk_to_utc(moment_msk),
            text=compose_text(data["text"], _channel_signature(data, channel_id)),
            image_url=None,
            signature=None,                   # подпись, если выбрана, уже в тексте
            is_ad=1,
            folder_id=_channel_folder(channel_id),  # город самого канала: запись на канал
            media_list=media_json,
        )
    return len(data["channels"])


def _result_text(published: list, failed: list) -> str:
    lines = []
    if published:
        lines.append(f"Опубликовано ({len(published)}): {', '.join(published)}")
    if failed:
        lines.append(f"Ошибка ({len(failed)}): {', '.join(failed)}")
    return "\n".join(lines) or "Ничего не опубликовано."


# ---------------------------------------------------------------------------
# Регистрация
# ---------------------------------------------------------------------------

def register(dp: MaxDispatcher) -> None:

    @dp.on_message("/ad")
    async def cmd_ad(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        log.info(f"/ad from user_id={user_id}")
        await start_ad_flow(bot, update, user_id)

    @dp.on_callback("ad_noop")
    async def cb_ad_noop(update: dict, bot) -> None:
        await _answer(bot, bot.extract_callback_id(update))

    @dp.on_callback("ad_cancel")
    async def cb_ad_cancel(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        data = user_ad_data.pop(user_id, None)
        if data:
            await _delete_preview(bot, data)
        clear_state(user_id)
        user_ad_msg_id.pop(user_id, None)
        await show_main(bot, update, user_id)

    # --- 1. Текст -----------------------------------------------------------
    @dp.on_message(None)
    async def fsm_ad_text(update: dict, bot):
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id) or not in_state(user_id, AdStates.waiting_text):
            return
        text = bot.extract_text(update).strip()
        chat_id = bot.extract_chat_id(update) or user_id
        if not text:
            await _show(bot, chat_id, user_id, "Текст не может быть пустым.\n\n" + TEXT_PROMPT, [[_btn_cancel()]])
            return True
        _ad_data(user_id)["text"] = text
        set_state(user_id, AdStates.waiting_media)
        await _ask_media(bot, chat_id, user_id)
        return True

    # --- 2. Медиа -----------------------------------------------------------
    @dp.on_message(None)
    async def fsm_ad_media(update: dict, bot):
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id) or not in_state(user_id, AdStates.waiting_media):
            return
        chat_id = bot.extract_chat_id(update) or user_id
        text = bot.extract_text(update).strip()

        # Старые команды продолжают работать наравне с кнопками.
        if text in ("/done", "/skip"):
            await _ask_city(bot, chat_id, user_id)
            return True

        media_atts = [a for a in bot.extract_attachments(update) if a.get("type") in ("image", "video")]
        if not media_atts:
            await _ask_media(bot, chat_id, user_id, note="Нужно фото или видео.")
            return True

        data = _ad_data(user_id)
        for att in media_atts:
            token = (att.get("payload") or {}).get("token")
            if token and len(data["media"]) < MAX_MEDIA:
                data["media"].append({"type": att["type"], "token": token})

        if len(data["media"]) >= MAX_MEDIA:
            await _ask_city(bot, chat_id, user_id)
        else:
            await _ask_media(bot, chat_id, user_id)
        return True

    @dp.on_callback("ad_media_done")
    async def cb_ad_media_done(update: dict, bot) -> None:
        await _media_finished(update, bot)

    @dp.on_callback("ad_media_skip")
    async def cb_ad_media_skip(update: dict, bot) -> None:
        await _media_finished(update, bot)

    async def _media_finished(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        if not _ad_data(user_id).get("text"):
            await _answer(bot, cb_id, STALE)
            return
        await _answer(bot, cb_id)
        await _ask_city(bot, bot.extract_chat_id(update) or user_id, user_id)

    # --- 3. Города -----------------------------------------------------------
    @dp.on_callback("ad_city|")
    async def cb_ad_city(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        data = _ad_data(user_id)
        if not data.get("text"):
            await _answer(bot, cb_id, STALE)
            return
        raw = (bot.extract_callback_data(update) or "").split("|")[1]
        all_ids = [f["id"] for f in _cities_with_channels()]
        key = raw if raw == "all" else int(raw)
        data["cities"] = [c for c in _toggle(data["cities"], key, all_ids) if c in all_ids]
        # Каналы снятых городов больше не выбраны.
        allowed = {ch["channel_id"] for ch in _channels_of(data["cities"])}
        data["channels"] = [ch for ch in data["channels"] if ch in allowed]
        await _answer(bot, cb_id)
        await _ask_city(bot, bot.extract_chat_id(update) or user_id, user_id)

    @dp.on_callback("ad_cities_done")
    async def cb_ad_cities_done(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        data = _ad_data(user_id)
        if not data.get("text"):
            await _answer(bot, cb_id, STALE)
            return
        if not data["cities"]:
            await _answer(bot, cb_id, "Отметьте хотя бы один город.")
            return
        await _answer(bot, cb_id)
        await _ask_channels(bot, bot.extract_chat_id(update) or user_id, user_id)

    # --- 4. Каналы ----------------------------------------------------------
    @dp.on_callback("ad_toggle|")
    async def cb_ad_toggle(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        data = _ad_data(user_id)
        if not data.get("text") or not data["cities"]:
            await _answer(bot, cb_id, STALE)
            return
        key = (bot.extract_callback_data(update) or "").split("|")[1]
        all_ids = [ch["channel_id"] for ch in _channels_of(data["cities"])]
        data["channels"] = [ch for ch in _toggle(data["channels"], key, all_ids) if ch in all_ids]
        await _answer(bot, cb_id)
        await _ask_channels(bot, bot.extract_chat_id(update) or user_id, user_id)

    @dp.on_callback("ad_channels_done")
    async def cb_ad_channels_done(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        data = _ad_data(user_id)
        if not data.get("text"):
            await _answer(bot, cb_id, STALE)
            return
        if not data.get("channels"):
            await _answer(bot, cb_id, "Выберите хотя бы один канал.")
            return
        await _answer(bot, cb_id)
        await _ask_signature(bot, bot.extract_chat_id(update) or user_id, user_id)

    # --- 5. Подпись ---------------------------------------------------------
    @dp.on_callback("ad_sig|")
    async def cb_ad_sig(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        data = _ad_data(user_id)
        if not _is_complete(data):
            await _answer(bot, cb_id, STALE)
            return
        data["signature"] = (bot.extract_callback_data(update) or "").split("|")[1] == "1"
        await _answer(bot, cb_id)
        await _ask_signature(bot, bot.extract_chat_id(update) or user_id, user_id)

    # --- 6. Предпросмотр ----------------------------------------------------
    @dp.on_callback("ad_preview")
    async def cb_ad_preview(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        if not _is_complete(_ad_data(user_id)):
            await _answer(bot, cb_id, STALE)
            return
        await _answer(bot, cb_id)
        await _show_preview(bot, bot.extract_chat_id(update) or user_id, user_id)

    @dp.on_callback("ad_back|")
    async def cb_ad_back(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        chat_id = bot.extract_chat_id(update) or user_id
        data = _ad_data(user_id)
        target = (bot.extract_callback_data(update) or "").split("|")[1]
        # С экрана каналов назад к городам можно, даже если ни один канал не отмечен.
        ready = data.get("text") if target == "cities" else _is_complete(data)
        if not ready:
            await _answer(bot, cb_id, STALE)
            return
        await _answer(bot, cb_id)
        if target == "cities":
            await _ask_city(bot, chat_id, user_id)
        elif target == "channels":
            await _ask_channels(bot, chat_id, user_id)
        elif target == "signature":
            await _delete_preview(bot, data)
            await _ask_signature(bot, chat_id, user_id)
        else:  # "preview": со страницы выбора даты назад к кнопкам предпросмотра
            await _show_preview(bot, chat_id, user_id)

    @dp.on_callback("ad_publish_now")
    async def cb_ad_publish_now(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        chat_id = bot.extract_chat_id(update) or user_id
        data = user_ad_data.get(user_id) or {}
        if not _is_complete(data):
            await _answer(bot, cb_id, STALE)
            return
        # Сессию закрываем до отправки: повторное нажатие не опубликует дважды.
        user_ad_data.pop(user_id, None)
        clear_state(user_id)
        await _answer(bot, cb_id)
        await _show(bot, chat_id, user_id, "Публикую...", [])
        published, failed = await _publish_now(bot, data)
        await _delete_preview(bot, data)
        await _show(bot, chat_id, user_id, _result_text(published, failed), _result_kb())
        user_ad_msg_id.pop(user_id, None)

    # --- 7. Время -----------------------------------------------------------
    @dp.on_callback("ad_schedule")
    async def cb_ad_schedule(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        if not _is_complete(_ad_data(user_id)):
            await _answer(bot, cb_id, STALE)
            return
        await _answer(bot, cb_id)
        await _ask_date(bot, bot.extract_chat_id(update) or user_id, user_id)

    @dp.on_callback("ad_cal|")
    async def cb_ad_cal(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        if not _is_complete(_ad_data(user_id)):
            await _answer(bot, cb_id, STALE)
            return
        year, month = (int(x) for x in (bot.extract_callback_data(update) or "").split("|")[1].split("-"))
        await _answer(bot, cb_id)
        await _show(bot, bot.extract_chat_id(update) or user_id, user_id,
                    "Выберите дату (МСК):", _calendar_kb(year, month, now_msk()))

    @dp.on_callback("ad_date|")
    async def cb_ad_date(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        data = _ad_data(user_id)
        if not _is_complete(data):
            await _answer(bot, cb_id, STALE)
            return
        data["date"] = (bot.extract_callback_data(update) or "").split("|")[1]
        await _answer(bot, cb_id)
        await _ask_hour(bot, bot.extract_chat_id(update) or user_id, user_id)

    @dp.on_callback("ad_hour|")
    async def cb_ad_hour(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        chat_id = bot.extract_chat_id(update) or user_id
        data = _ad_data(user_id)
        if not _is_complete(data) or not data.get("date"):
            await _answer(bot, cb_id, STALE)
            return
        raw = (bot.extract_callback_data(update) or "").split("|")[1]
        if raw != "back":             # "back" = "Назад" с подтверждения: час уже выбран
            data["hour"] = int(raw)
        elif data.get("hour") is None:
            await _answer(bot, cb_id, STALE)
            return
        await _answer(bot, cb_id)
        day = date.fromisoformat(data["date"])
        now = now_msk()
        if not _slots_left(day, data["hour"], now):
            await _ask_hour(bot, chat_id, user_id)
            return
        await _show(bot, chat_id, user_id, f"{day:%d.%m.%Y}, {data['hour']:02d} ч: выберите минуты (МСК):",
                    _minutes_kb(day, data["hour"], now))

    @dp.on_callback("ad_min|")
    async def cb_ad_min(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        data = _ad_data(user_id)
        if not _is_complete(data) or not data.get("date") or data.get("hour") is None:
            await _answer(bot, cb_id, STALE)
            return
        data["minute"] = int((bot.extract_callback_data(update) or "").split("|")[1])
        await _answer(bot, cb_id)
        moment = _chosen_moment(data)
        text = (
            f"Реклама выйдет {moment:%d.%m.%Y в %H:%M} (МСК)\n"
            f"Каналы ({len(data['channels'])}): {', '.join(_selected_names(data))}\n"
            f"Подпись: {_signature_label(data)}"
        )
        await _show(bot, bot.extract_chat_id(update) or user_id, user_id, text, _confirm_kb())

    @dp.on_callback("ad_confirm")
    async def cb_ad_confirm(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id = bot.extract_callback_id(update)
        chat_id = bot.extract_chat_id(update) or user_id
        data = user_ad_data.get(user_id) or {}
        if not _is_complete(data) or data.get("minute") is None:
            await _answer(bot, cb_id, STALE)
            return
        moment = _chosen_moment(data)
        if moment <= now_msk():
            await _answer(bot, cb_id, "Это время уже прошло. Выберите другое.")
            await _ask_date(bot, chat_id, user_id)
            return
        user_ad_data.pop(user_id, None)
        clear_state(user_id)
        count = _schedule(data, moment)
        await _answer(bot, cb_id)
        await _delete_preview(bot, data)
        await _show(bot, chat_id, user_id,
                    f"Реклама запланирована на {moment:%d.%m.%Y %H:%M} (МСК), каналов: {count}.",
                    _result_kb())
        user_ad_msg_id.pop(user_id, None)
