# handlers/autopilot.py
import logging
import time
from datetime import datetime, timedelta

from max_api import Markup, MaxDispatcher, Update, btn_callback, inline_keyboard, message_id_of, press
from handlers import media_pick
from handlers._kb import forget_screen, is_admin, open_menu, set_screen, show_main, city_button, city_kb, with_note
from database import db
from utils import clock
from utils.message_text import admin_text, dump_markup, render
from state import (
    AutopilotStates, set_state, clear_state, in_state, user_autopilot_folder, user_editing_scheduled_id,
)

log = logging.getLogger(__name__)
REVIEW_PREVIEW_CHARS = 800   # сколько текста слота видно на экране плана
NO_FILTER_WARNING = ("В этом городе выключен ИИ-фильтр: посты пойдут в канал без проверки на рекламу "
                     "и чужой регион. Включить автопилот?")
# ---------------------------------------------------------------------------
# Клавиатуры
# ---------------------------------------------------------------------------

def _cities_kb(folders: list) -> list:
    items = []
    for f in folders:
        s = db.get_autopilot_settings(f['id'])
        icon = "+" if s and s['is_enabled'] else "-"
        items.append(city_button(f, f"ap_city|{f['id']}", prefix=f"[{icon}] "))
    return city_kb(items, [btn_callback("Закрыть", "ap_close")])


def _city_text(folder_id: int, fname: str) -> "str | Markup":
    s = db.get_autopilot_settings(folder_id)
    if not s:
        return f"Автопилот — {fname}\n\nНе настроен."
    status     = "Включён" if s['is_enabled'] else "Выключен"
    from utils.filter_settings import MODE_NAMES
    ai_mode    = MODE_NAMES[db.ai_city(folder_id)['mode']]
    slots_str  = ", ".join(s['slots']) if s.get('slots') else "не заданы"
    ppd        = s.get('posts_per_day', 5)
    plan_time  = s.get('plan_time', '08:00')
    report_time = s.get('report_time', '09:00')
    return Markup(
        "<b>Автопилот — {fname}</b>\n\n"
        "Статус: {status}\n"
        "ИИ-фильтр: {ai_mode}\n"
        "Постов в день: {ppd}\n"
        "Слоты: {slots}\n"
        "Формирование плана: {plan_time} МСК\n"
        "Утренняя сводка: {report_time} МСК"
    ).format(fname=fname, status=status, ai_mode=ai_mode, ppd=ppd, slots=slots_str, plan_time=plan_time,
             report_time=report_time)


def _city_kb(folder_id: int) -> list:
    s = db.get_autopilot_settings(folder_id)
    enabled = s and s['is_enabled']
    toggle_label = "Выключить" if enabled else "Включить"
    toggle_cb    = f"ap_disable|{folder_id}" if enabled else f"ap_enable|{folder_id}"
    ppd          = s['posts_per_day'] if s else 5
    plan_time    = s.get('plan_time', '08:00') if s else '08:00'
    report_time  = s.get('report_time', '09:00') if s else '09:00'

    return [
        [btn_callback(toggle_label,                          toggle_cb)],
        [btn_callback("Настроить слоты",                    f"ap_set_slots|{folder_id}")],
        [btn_callback(f"Постов в день: {ppd}",              f"ap_set_ppd|{folder_id}")],
        [btn_callback(f"Время плана: {plan_time}",          f"ap_set_plan_time|{folder_id}")],
        [btn_callback(f"Время сводки: {report_time}",       f"ap_set_report_time|{folder_id}")],
        [btn_callback("Посты на сегодня",                   f"ap_plan|{folder_id}")],
        [btn_callback("Пересформировать план",               f"ap_rebuild|{folder_id}")],
        [btn_callback("Назад", "ap_back_to_cities"), btn_callback("Главное меню", "back_to_main_menu")],
    ]


def _slots_kb(folder_id: int, selected: list) -> list:
    rows = []
    row = []
    for h in range(24):
        time_str = f"{h:02d}:00"
        label = f"[{time_str}]" if time_str in selected else time_str
        row.append(btn_callback(label, f"ap_slot_toggle|{folder_id}|{time_str}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        btn_callback("Сохранить", f"ap_slots_save|{folder_id}"),
        btn_callback("Назад",     f"ap_city|{folder_id}"),
        btn_callback("Главное меню", "back_to_main_menu"),
    ])
    return rows


def _ppd_kb(folder_id: int) -> list:
    rows = []
    row = []
    for n in range(1, 13):
        row.append(btn_callback(str(n), f"ap_ppd_set|{folder_id}|{n}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn_callback("Назад", f"ap_city|{folder_id}"), btn_callback("Главное меню", "back_to_main_menu")])
    return rows


def _time_kb(folder_id: int, cb_prefix: str) -> list:
    rows = []
    row = []
    for h in range(24):
        time_str = f"{h:02d}:00"
        row.append(btn_callback(time_str, f"{cb_prefix}|{folder_id}|{time_str}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn_callback("Назад", f"ap_city|{folder_id}"), btn_callback("Главное меню", "back_to_main_menu")])
    return rows


async def _show_city(bot, msg_mid, folder_id: int, note: str | None = None) -> None:
    """Экран города автопилота, с итогом действия первой строкой."""
    if not msg_mid:
        return
    folder = db.get_folder_by_id(folder_id)
    fname  = folder['name'] if folder else f"Город #{folder_id}"
    try:
        await bot.edit_message(msg_mid, with_note(note, _city_text(folder_id, fname)),
                               attachments=[inline_keyboard(_city_kb(folder_id))])
    except Exception as e:
        log.warning(f"[AUTOPILOT] экран города {folder_id} не обновился: {type(e).__name__}: {e}")


def _cb_prefix(payload: str) -> str:
    """Определяет источник колбэка: главное меню (today_) или автопилот (ap_)."""
    return "today" if payload.startswith("today_") else "ap"


def _back_target(cb_prefix: str, folder_id: int) -> str:
    """Колбэк для возврата на уровень выше — зависит от точки входа."""
    if cb_prefix == "today":
        return "menu_today"
    return f"ap_city|{folder_id}"


def _back_row(cb_prefix: str, folder_id: int) -> list:
    return [
        btn_callback("К городам", _back_target(cb_prefix, folder_id)),
        btn_callback("Закрыть",   "ap_close"),
    ]


def _empty_kb(folder_id: int, cb_prefix: str = "ap") -> list:
    """Клавиатура для экрана 'нет постов на эту дату'."""
    if cb_prefix == "ap":
        return _city_kb(folder_id)
    return [_back_row(cb_prefix, folder_id)]


def _review_kb(folder_id: int, index: int, total: int, scheduled_id: int, date_str: str, cb_prefix: str = "ap",
               post_id: int | None = None, media: bool = True) -> list:
    """Карточка поста плана (1.1, владелец 06.11): листание по кругу - «Пред.»
    на первом ведёт к последнему, «След.» на последнем - к первому; счётчик -
    в тексте экрана («пост k/N»). media=False - без «Ред. медиа» (реклама:
    её доставка шлёт все медиа объявления)."""
    review = f"{cb_prefix}_review|{folder_id}|{date_str}"
    slot = f"{scheduled_id}|{folder_id}|{index}|{date_str}"
    edit = [btn_callback("Ред. текст", f"{cb_prefix}_edit|{slot}")]
    return [
        [btn_callback("Пред.", f"{review}|{(index - 1) % total}"),
         btn_callback("След.", f"{review}|{(index + 1) % total}")],
        ([btn_callback("Ред. медиа", f"{cb_prefix}_media|{slot}")] if media else []) + edit,
        [btn_callback("К городам", _back_target(cb_prefix, folder_id)),
         # Номер поста, который админ видит: "Заменить" меняет именно его (23.10).
         btn_callback("Заменить", f"{cb_prefix}_replace|{folder_id}|{scheduled_id}|{index}|{date_str}"
                                  + (f"|{post_id}" if post_id else ""))],
        [btn_callback("Закрыть", "ap_close")],
    ]


# ---------------------------------------------------------------------------
# Вспомогательная функция показа поста плана
def _log_review_timing(folder_id: int, slot_id, timing: dict, db_s: float, show_s: float,
                       fallback: bool, total_s: float) -> None:
    """Одна строка замера на каждый показ поста плана (#48): что тормозит -
    загрузка видео, фото (их качает сам MAX при показе) или показ сообщения.
    preloaded - сколько медиа ушло готовым токеном фоновой загрузки,
    retried=yes - MAX отказал и медиа загружались заново из исходников."""
    log.info(
        f"[REVIEW_TIMING] folder={folder_id} slot={slot_id} "
        f"photos={timing['photos']} videos={timing['videos']} failed={timing['failed']} "
        f"preloaded={len(timing.get('token_ages') or [])} retried={'yes' if timing.get('retried') else 'no'} "
        f"upload={timing['total_s']:.1f}s (photo {timing['photo_s']:.1f}s, video {timing['video_s']:.1f}s) "
        f"show={show_s:.1f}s fallback={'yes' if fallback else 'no'} db={db_s:.1f}s total={total_s:.1f}s"
    )


# ---------------------------------------------------------------------------

def _review_text(sch: dict, fname: str, index: int, total: int, time_str: str) -> Markup:
    """Экран слота плана: текст слота с форматированием админа, первые 800
    символов, экранирован (#91, #92)."""
    return render(sch.get('text'), sch.get('text_markup'),
                  before=Markup("<b>{}</b> — пост {}/{}\nСлот: {}\n\n").format(fname, index + 1, total, time_str),
                  max_visible=REVIEW_PREVIEW_CHARS)


async def _show_review(bot, folder_id: int, index: int, msg_mid: str | None, date_str: str,
                       cb_prefix: str = "ap", chat_id: int | None = None, note: str | None = None,
                       user_id: int | None = None) -> None:
    """Экран поста плана: правкой сообщения msg_mid или, если его нет (после
    правки текста), новым сообщением в chat_id - он становится рабочим экраном
    админа user_id. note - итог действия первой строкой ("✅ Пост заменён").
    Медиа - те, что уйдут в канал: выбор админа («Ред. медиа», 1.1).

    MAX не принял показ с медиа - пост показывается без них (fallback=yes в
    [REVIEW_TIMING], #48). 22.10 (#81): раньше новое сообщение показывал
    отдельный _show_review_new без этого запасного пути, и админ после правки
    текста получал "Произошла ошибка" вместо плана."""
    started = time.monotonic()
    folder  = db.get_folder_by_id(folder_id)
    fname   = folder['name'] if folder else f"Город #{folder_id}"

    async def show(text, attachments):
        if msg_mid:
            return await bot.edit_message(msg_mid, text, attachments=attachments)
        resp = await bot.send_message(chat_id=chat_id, text=text, attachments=attachments)
        if user_id:
            await set_screen(bot, user_id, message_id_of(resp))
        return resp

    if not msg_mid and not chat_id:
        return
    scheduled = db.get_scheduled_by_folder(folder_id, target_date=date_str)
    if not scheduled:
        try:
            await show(with_note(note, f"{fname} — нет запланированных постов на эту дату."),
                       [inline_keyboard(_empty_kb(folder_id, cb_prefix))])
        except Exception as e:
            log.warning(f"[REVIEW] экран пустого плана не показан: {e}")
        return

    total = len(scheduled)
    index = max(0, min(index, total - 1))
    sch   = scheduled[index]

    sched_time = sch['scheduled_at']
    if isinstance(sched_time, str):
        sched_time = datetime.strptime(sched_time[:16], "%Y-%m-%d %H:%M")
    sched_msk = clock.to_msk(sched_time)
    time_str  = sched_msk.strftime("%H:%M")

    post       = db.get_post_by_id(sch['post_id']) if sch.get('post_id') else None
    media_urls, total_media = _slot_media(sch, post)
    picked = media_pick.note(sch.get('media_pick'), total_media)
    nav_text = with_note(note, _review_text(sch, fname, index, total, time_str))
    if picked:
        nav_text += Markup("\n\n{}").format(picked)

    db_s = time.monotonic() - started
    from utils.post_sender import send_with_media, upload_all_timed
    kb_att = inline_keyboard(_review_kb(folder_id, index, total, sch['id'], date_str, cb_prefix, sch.get('post_id'),
                                        media=not sch.get('is_ad')))
    uploaded = await upload_all_timed(bot, media_urls)
    timing = uploaded[1]

    async def with_media(attachments):
        return await show(nav_text, attachments)

    shown, fallback = time.monotonic(), False
    try:
        _, timing = await send_with_media(bot, media_urls, with_media, extra=[kb_att], uploaded=uploaded)
    except Exception as e:
        fallback = True
        log.warning(f"[REVIEW] показ с медиа не прошёл, показываю без них: {e}")
        try:
            await show(nav_text, [kb_att])
        except Exception as e2:
            log.error(f"[REVIEW] план не показан и без медиа: {e2}")
    _log_review_timing(folder_id, sch['id'], timing, db_s, time.monotonic() - shown, fallback,
                       time.monotonic() - started)


def _slot_media(sch: dict, post: dict | None) -> tuple:
    """(медиа, которые уйдут в канал, сколько медиа у поста всего) - как их
    соберёт доставка (scheduler/delivery._slot_post)."""
    from scheduler.delivery import _slot_post
    from utils.post_sender import get_media_urls
    full = get_media_urls(_slot_post({**sch, 'media_pick': None}, post))
    return get_media_urls(_slot_post(sch, post)) if sch.get('media_pick') is not None else full, len(full)


# ---------------------------------------------------------------------------
# Регистрация
# ---------------------------------------------------------------------------

def _today_cities_kb():
    """Список городов с активным автопилотом для 'План на сегодня' (главное меню).
    Кнопки ведут в today_plan, не в ap_plan. Возвращает None, если городов нет."""
    enabled = {s['folder_id'] for s in db.get_all_autopilot_settings()}
    folders = [f for f in db.get_folders() if f['id'] in enabled]     # порядок - как во всех списках
    if not folders:
        return None
    items = [city_button(f, f"today_plan|{f['id']}", count=len(db.get_scheduled_by_folder(f['id'])))
             for f in folders]
    return city_kb(items, [btn_callback("Закрыть", "ap_close")])


async def cmd_today_cb(update: Update, bot) -> None:
    """Вызывается из главного меню — редактирует текущее сообщение."""
    user_id = update.user_id
    if not user_id or not is_admin(user_id): return
    cb_id   = update.callback_id
    msg_mid = update.message_id
    kb = _today_cities_kb()
    if kb is None:
        await bot.answer_callback(cb_id, "Нет городов с включённым автопилотом")
        return
    if msg_mid:
        try:
            await bot.edit_message(
                msg_mid,
                "Выберите город для просмотра плана:",
                attachments=[inline_keyboard(kb)],
            )
        except Exception as e:
            log.error(f"[TODAY] город для плана: экран не обновился: {e}")
    if cb_id:
        await bot.answer_callback(cb_id)


SLOT_GONE = "Этого поста уже нет в плане: он отправлен или удалён"
SLOT_CHANGED = "Пост в этом слоте уже заменили: показываю план как есть"
AI_UNAVAILABLE = "Проверенных постов для замены нет, а проверка ИИ сейчас недоступна. Попробуйте через несколько минут"


def _slot_waiting(scheduled_id: int) -> bool:
    sch = db.get_scheduled_by_id(scheduled_id)
    # Слот, ждущий повтора (attempts > 0), уже отправляется: пост мог дойти в
    # часть каналов, менять и убирать его нельзя (#81).
    return bool(sch) and sch.get('status') == 'pending' and not sch.get('attempts')


async def _slot_already_sent(bot, cb_id, scheduled_id: int, folder_id: int, index: int,
                             msg_mid, date_str: str, cb_prefix: str) -> bool:
    """Слот уже не ждёт отправки - ушёл в канал (или уходит прямо сейчас) или
    удалён: "Заменить" и "Удалить" на нём удалили бы опубликованный пост.
    Админу - ответ и обновлённый план, где этого слота уже нет. True - дальше
    делать нечего."""
    if _slot_waiting(scheduled_id):
        return False
    log.info(f"[AUTOPILOT] слот {scheduled_id} города {folder_id}: уже не в плане, "
             f"замена и удаление отменены")
    await bot.answer_callback(cb_id, SLOT_GONE)
    await _show_review(bot, folder_id, index, msg_mid, date_str, cb_prefix, note=f"⚠️ {SLOT_GONE}")
    return True


def _drop_other_slots(post_id: int, reason: str) -> None:
    """Пост отвергли в одном слоте («Заменить», «Удалить слот») - его другие
    ждущие слоты убираются: две подписи города, срочная из «Опубликовать
    все» (1.1). Иначе удалённый пост ушёл бы в другой канал своим слотом."""
    dropped = db.cancel_post_slots(post_id, reason)
    if dropped:
        log.info(f"[AUTOPILOT] пост {post_id}: убрано других слотов {dropped}")


def _no_replacement_kb(folder_id: int, scheduled_id: int, index: int, date_str: str, cb_prefix: str) -> list:
    """Экран 'нет кандидата на замену' - вместо тупикового уведомления
    даём явный, но защищённый двумя шагами выход из ситуации."""
    return [
        [btn_callback("Да, удалить без замены", f"confirm_del_slot|{scheduled_id}|{folder_id}|{index}|{date_str}|{cb_prefix}")],
        [btn_callback("Отмена", f"{cb_prefix}_review|{folder_id}|{date_str}|{index}")],
    ]


def register(dp: MaxDispatcher) -> None:

    @dp.on_message("/autopilot")
    async def cmd_autopilot(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        clear_state(user_id)
        folders = db.get_folders()
        if not folders:
            await open_menu(bot, update, user_id, "Нет городов.", [[btn_callback("◀ Главное меню", "back_to_main_menu")]])
            return
        await open_menu(bot, update, user_id, Markup("<b>Автопилот</b>\n\nВыберите город:"), _cities_kb(folders))

    @dp.on_callback("ap_city|")
    async def cb_ap_city(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id     = update.callback_id
        payload   = update.callback_data or ""
        folder_id = int(payload.split("|")[1])
        msg_mid   = update.message_id
        user_autopilot_folder[user_id] = folder_id
        folder = db.get_folder_by_id(folder_id)
        fname  = folder['name'] if folder else f"Город #{folder_id}"
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    _city_text(folder_id, fname),
                    attachments=[inline_keyboard(_city_kb(folder_id))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("ap_enable|")
    async def cb_ap_enable(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id     = update.callback_id
        payload   = update.callback_data or ""
        folder_id = int(payload.split("|")[1])
        msg_mid   = update.message_id
        s = db.get_autopilot_settings(folder_id)
        if not s or not s.get('slots'):
            await bot.answer_callback(cb_id, "Сначала задайте слоты")
            return
        if not db.is_ai_filtered(folder_id) and payload.split("|")[2:3] != ["yes"]:
            # #26: без фильтра посты идут в канал без проверки (29.09, Воронеж) -
            # только явным решением.
            if msg_mid:
                await bot.edit_message(msg_mid, NO_FILTER_WARNING, attachments=[inline_keyboard([
                    [btn_callback("Да, включить без фильтра", f"ap_enable|{folder_id}|yes")],
                    [btn_callback("Отмена", f"ap_city|{folder_id}")]])])
            await bot.answer_callback(cb_id)
            return
        db.save_autopilot_settings(folder_id, is_enabled=1)
        folder = db.get_folder_by_id(folder_id)
        fname  = folder['name'] if folder else f"Город #{folder_id}"
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, _city_text(folder_id, fname),
                    attachments=[inline_keyboard(_city_kb(folder_id))], )
            except Exception: pass
        await bot.answer_callback(cb_id, "Автопилот включён")

    @dp.on_callback("ap_disable|")
    async def cb_ap_disable(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id     = update.callback_id
        payload   = update.callback_data or ""
        folder_id = int(payload.split("|")[1])
        msg_mid   = update.message_id
        db.save_autopilot_settings(folder_id, is_enabled=0)
        folder = db.get_folder_by_id(folder_id)
        fname  = folder['name'] if folder else f"Город #{folder_id}"
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, _city_text(folder_id, fname),
                    attachments=[inline_keyboard(_city_kb(folder_id))], )
            except Exception: pass
        await bot.answer_callback(cb_id, "Автопилот выключен")

    @dp.on_callback("ap_set_slots|")
    async def cb_ap_set_slots(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id     = update.callback_id
        payload   = update.callback_data or ""
        folder_id = int(payload.split("|")[1])
        msg_mid   = update.message_id
        user_autopilot_folder[user_id] = folder_id
        s = db.get_autopilot_settings(folder_id)
        selected = s['slots'] if s and s.get('slots') else []
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "Слоты публикации (МСК). Активные в скобках:",
                    attachments=[inline_keyboard(_slots_kb(folder_id, selected))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("ap_slot_toggle|")
    async def cb_ap_slot_toggle(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        parts   = payload.split("|")
        folder_id = int(parts[1])
        time_str  = parts[2]
        msg_mid   = update.message_id
        s = db.get_autopilot_settings(folder_id)
        selected = list(s['slots']) if s and s.get('slots') else []
        if time_str in selected:
            selected.remove(time_str)
        else:
            selected.append(time_str)
            selected.sort()
        db.save_autopilot_settings(folder_id, slots=selected)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "Слоты публикации (МСК). Активные в скобках:",
                    attachments=[inline_keyboard(_slots_kb(folder_id, selected))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("ap_slots_save|")
    async def cb_ap_slots_save(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id     = update.callback_id
        payload   = update.callback_data or ""
        folder_id = int(payload.split("|")[1])
        msg_mid   = update.message_id
        folder = db.get_folder_by_id(folder_id)
        fname  = folder['name'] if folder else f"Город #{folder_id}"
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, _city_text(folder_id, fname),
                    attachments=[inline_keyboard(_city_kb(folder_id))], )
            except Exception: pass
        await bot.answer_callback(cb_id, "Слоты сохранены")

    @dp.on_callback("ap_set_ppd|")
    async def cb_ap_set_ppd(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id     = update.callback_id
        payload   = update.callback_data or ""
        folder_id = int(payload.split("|")[1])
        msg_mid   = update.message_id
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "Сколько постов публиковать в день?",
                    attachments=[inline_keyboard(_ppd_kb(folder_id))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("ap_ppd_set|")
    async def cb_ap_ppd_set(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        parts   = payload.split("|")
        folder_id = int(parts[1])
        ppd       = int(parts[2])
        msg_mid   = update.message_id
        db.save_autopilot_settings(folder_id, posts_per_day=ppd)
        folder = db.get_folder_by_id(folder_id)
        fname  = folder['name'] if folder else f"Город #{folder_id}"
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, _city_text(folder_id, fname),
                    attachments=[inline_keyboard(_city_kb(folder_id))], )
            except Exception: pass
        await bot.answer_callback(cb_id, "Сохранено")

    @dp.on_callback("ap_set_plan_time|")
    async def cb_ap_set_plan_time(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id     = update.callback_id
        payload   = update.callback_data or ""
        folder_id = int(payload.split("|")[1])
        msg_mid   = update.message_id
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "Во сколько формировать план на день? (МСК)",
                    attachments=[inline_keyboard(_time_kb(folder_id, "ap_plantime_set"))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("ap_plantime_set|")
    async def cb_ap_plantime_set(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        parts   = payload.split("|")
        folder_id = int(parts[1])
        time_str  = parts[2]
        msg_mid   = update.message_id
        db.save_autopilot_settings(folder_id, plan_time=time_str)
        folder = db.get_folder_by_id(folder_id)
        fname  = folder['name'] if folder else f"Город #{folder_id}"
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, _city_text(folder_id, fname),
                    attachments=[inline_keyboard(_city_kb(folder_id))], )
            except Exception: pass
        await bot.answer_callback(cb_id, "Сохранено")

    @dp.on_callback("ap_set_report_time|")
    async def cb_ap_set_report_time(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id     = update.callback_id
        payload   = update.callback_data or ""
        folder_id = int(payload.split("|")[1])
        msg_mid   = update.message_id
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "Во сколько присылать утреннюю сводку? (МСК)",
                    attachments=[inline_keyboard(_time_kb(folder_id, "ap_reporttime_set"))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("ap_reporttime_set|")
    async def cb_ap_reporttime_set(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        parts   = payload.split("|")
        folder_id = int(parts[1])
        time_str  = parts[2]
        msg_mid   = update.message_id
        db.save_autopilot_settings(folder_id, report_time=time_str)
        folder = db.get_folder_by_id(folder_id)
        fname  = folder['name'] if folder else f"Город #{folder_id}"
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, _city_text(folder_id, fname),
                    attachments=[inline_keyboard(_city_kb(folder_id))], )
            except Exception: pass
        await bot.answer_callback(cb_id, "Сохранено")

    @dp.on_callback("ap_rebuild|")
    async def cb_ap_rebuild(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id     = update.callback_id
        payload   = update.callback_data or ""
        folder_id = int(payload.split("|")[1])
        await press.progress(bot, "Пересобираю план: проверяю посты…")
        db.delete_pending_scheduled(folder_id)
        from scheduler.autopilot_jobs import build_autopilot_plan
        scheduled, _ = await build_autopilot_plan(folder_id)
        # 14.10: build_autopilot_plan отдаёт (слоты, город) - раньше здесь
        # считалась длина пары, и админ всегда видел "2 постов".
        note = (f"✅ План пересобран: {len(scheduled)} постов" if scheduled
                else "⚠️ План не собран: подходящих постов нет или проверка ИИ недоступна")
        await _show_city(bot, update.message_id, folder_id, note)
        await bot.answer_callback(cb_id, note)

    @dp.on_callback("ap_run_now|")
    async def cb_ap_run_now(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id     = update.callback_id
        payload   = update.callback_data or ""
        folder_id = int(payload.split("|")[1])
        await press.progress(bot, "Строю план: проверяю посты…")
        from scheduler.autopilot_jobs import build_autopilot_plan
        scheduled, _ = await build_autopilot_plan(folder_id)
        note = (f"✅ Запланировано {len(scheduled)} постов" if scheduled
                else "⚠️ План не построен: подходящих постов нет или проверка ИИ недоступна")
        await _show_city(bot, update.message_id, folder_id, note)
        await bot.answer_callback(cb_id, note)

    @dp.on_callback("ap_plan|")
    @dp.on_callback("today_plan|")
    async def cb_plan(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        cb_prefix = _cb_prefix(payload)
        folder_id = int(payload.split("|")[1])
        msg_mid = update.message_id

        folder = db.get_folder_by_id(folder_id)
        fname  = folder['name'] if folder else f"Город #{folder_id}"
        now_msk = clock.msk_now()
        today_str      = now_msk.strftime("%Y-%m-%d")
        today_label    = now_msk.strftime("%d.%m")
        tomorrow_dt    = now_msk + timedelta(days=1)
        tomorrow_str   = tomorrow_dt.strftime("%Y-%m-%d")
        tomorrow_label = tomorrow_dt.strftime("%d.%m")
        today_count    = len(db.get_scheduled_by_folder(folder_id, target_date=today_str))
        tomorrow_count = len(db.get_scheduled_by_folder(folder_id, target_date=tomorrow_str))

        kb = [
            [btn_callback(f"Сегодня {today_label} ({today_count})", f"{cb_prefix}_review|{folder_id}|{today_str}|0")],
            [btn_callback(f"Завтра {tomorrow_label} ({tomorrow_count})", f"{cb_prefix}_review|{folder_id}|{tomorrow_str}|0")],
            [btn_callback("Назад", _back_target(cb_prefix, folder_id)), btn_callback("Главное меню", "back_to_main_menu")],
        ]
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    Markup("<b>{}</b> — выберите день:").format(fname),
                    attachments=[inline_keyboard(kb)],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("ap_review|")
    @dp.on_callback("today_review|")
    async def cb_review(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        cb_prefix = _cb_prefix(payload)
        parts   = payload.split("|")
        folder_id = int(parts[1])
        date_str  = parts[2]
        index     = int(parts[3]) if len(parts) > 3 else 0
        msg_mid = update.message_id
        await bot.answer_callback(cb_id)
        await _show_review(bot, folder_id, index, msg_mid, date_str, cb_prefix)

    @dp.on_callback("ap_replace|")
    @dp.on_callback("today_replace|")
    async def cb_replace(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        cb_prefix = _cb_prefix(payload)
        parts   = payload.split("|")
        folder_id    = int(parts[1])
        scheduled_id = int(parts[2])
        index        = int(parts[3]) if len(parts) > 3 else 0
        date_str     = parts[4] if len(parts) > 4 else clock.msk_now().strftime("%Y-%m-%d")
        if await _slot_already_sent(bot, cb_id, scheduled_id, folder_id, index, update.message_id, date_str, cb_prefix):
            return
        # Пост, который админ видел в слоте, - из кнопки; заменяется именно он
        # (swap_slot_post): другой админ мог заменить его раньше (ревью 23.10).
        # Кнопка старого вида без номера - пост, что в слоте сейчас.
        seen_post_id = (int(parts[5]) if len(parts) > 5 and parts[5].isdigit()
                        else (db.get_scheduled_by_id(scheduled_id) or {}).get('post_id'))
        candidates   = db.get_posts_for_replacement(folder_id, limit=100)
        from utils.ai_filter import classify_post
        replacement  = None
        no_verdict   = False
        checking     = False      # модель зовётся - экран уже показывает "⏳"
        filter_settings = db.ai_settings(folder_id)
        if filter_settings:
            # get_posts_for_replacement отдаёт свежих проверенных (ai_model заполнен)
            # первыми, самые новые впереди - в обычном случае первый же кандидат
            # такой, обращения к модели не будет. Проверенные кончились - самый
            # свежий непроверенный проверяется прямо сейчас.
            # 14.10: без вердикта модели пост не ставится (раньше - fail open,
            # и так в канал проходила реклама). Модели не ответили - дальше не
            # пробуем: следующий пост ждал бы тот же таймаут.
            for c in candidates:
                if not c.get('text'):
                    continue
                if c.get('ai_model'):
                    replacement = c
                    break
                if not checking:
                    checking = True
                    await press.progress(bot, "Ищу замену: проверяю пост…")
                result = await classify_post(c['text'], settings=filter_settings, source="замена", post_id=c['id'])
                if not result.get('model'):
                    no_verdict = True
                    log.warning(f"[AI-фильтр] пост {c['id']}: вердикта нет, на замену не ставится")
                    break
                from scheduler.ai_settings import record_verdict
                passed = record_verdict(c['id'], filter_settings, result)
                if passed is None:
                    no_verdict = True           # настройки города поменялись во время проверки
                    break
                if passed:
                    replacement = c
                    break
            # 13.10: пул города убывает - доливка восполнит его раньше очереди.
            # После выбора замены, чтобы доливка не взяла тот же пост, который
            # здесь проверялся на лету.
            from scheduler.autopilot_jobs import mark_hungry
            mark_hungry(folder_id)
        else:
            replacement = next((c for c in candidates if c.get('text')), None)
        if not replacement and no_verdict:
            # Проверенных нет, а проверить новый сейчас нечем: слот остаётся
            # как есть, удалять его админу не предлагаем.
            await bot.answer_callback(cb_id, AI_UNAVAILABLE)
            await _show_review(bot, folder_id, index, update.message_id, date_str, cb_prefix,
                               note=f"⚠️ {AI_UNAVAILABLE}")
            return
        if not replacement:
            msg_mid = update.message_id
            if msg_mid:
                try:
                    await bot.edit_message(
                        msg_mid,
                        "Нет подходящих постов для замены.\n\nУдалить слот без замены?",
                        attachments=[inline_keyboard(_no_replacement_kb(folder_id, scheduled_id, index, date_str, cb_prefix))],
                    )
                except Exception:
                    pass
            await bot.answer_callback(cb_id)
            return
        # Пока модель проверяла кандидатов, слот мог уйти в канал: тогда его
        # пост уже опубликован, удалять его и подменять слот нельзя. Отсюда и до
        # записи нет await - отправка плана не вклинится.
        if await _slot_already_sent(bot, cb_id, scheduled_id, folder_id, index, update.message_id, date_str, cb_prefix):
            return
        # 16.08: старый пост на этом слоте удаляем сразу, не оставляем висеть в
        # posts - иначе мог снова всплыть в выборке кандидатов для замены
        old_post_id = seen_post_id
        msg_mid = update.message_id
        # Пост меняется, только если в слоте всё ещё тот, что видел админ: другой
        # админ мог заменить его на этом же слоте, пока шла проверка (23.10).
        if not db.swap_slot_post(scheduled_id, old_post_id, post_id=replacement['id'],
                                 text=replacement.get('text'), image_url=replacement.get('image_url'),
                                 media_list=replacement.get('media_urls'),
                                 text_markup=replacement.get('text_markup')):
            log.info(f"[AUTOPILOT] слот {scheduled_id}: пост в нём уже поменяли, замена отменена")
            await bot.answer_callback(cb_id, SLOT_CHANGED)
            await _show_review(bot, folder_id, index, msg_mid, date_str, cb_prefix, note=f"⚠️ {SLOT_CHANGED}")
            return
        if old_post_id and old_post_id != replacement['id']:
            _drop_other_slots(old_post_id, "admin: replaced in another slot")
            try:
                db.delete_post(old_post_id, reason="replace")
            except Exception as e:
                log.warning(f"cb_replace: не удалось удалить старый пост {old_post_id}: {e}")
        await bot.answer_callback(cb_id, "Пост заменён")
        # Итог - сразу: экран с постом ниже ещё грузит его медиа.
        await press.progress(bot, "Открываю план…", result="✅ Пост заменён")
        await _show_review(bot, folder_id, index, msg_mid, date_str, cb_prefix, note="✅ Пост заменён")

    @dp.on_callback("confirm_del_slot|")
    async def cb_confirm_del_slot(update: Update, bot) -> None:
        """Единственный оставшийся путь к удалению слота без замены -
        доступен только из ветки cb_replace 'нет кандидата', после явного
        подтверждения. 01.09: удаляет и сам пост через delete_post (тот же
        отпечаток на будущее, что и при обычной 'Заменить'), не только
        освобождает слот - раньше слот только помечался, а пост оставался в
        posts, и текст мог тихо прийти повторно от другого источника.
        22.10 (#81): слот убирается (cancelled) до удаления поста и только если
        ещё ждёт; строка остаётся, чтобы план не занял это время снова."""
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        parts   = payload.split("|")
        scheduled_id = int(parts[1])
        folder_id    = int(parts[2])
        index        = int(parts[3]) if len(parts) > 3 else 0
        date_str     = parts[4] if len(parts) > 4 else clock.msk_now().strftime("%Y-%m-%d")
        cb_prefix    = parts[5] if len(parts) > 5 and parts[5] in ("ap", "today") else "ap"
        if await _slot_already_sent(bot, cb_id, scheduled_id, folder_id, index, update.message_id, date_str, cb_prefix):
            return
        old_scheduled = db.get_scheduled_by_id(scheduled_id)
        old_post_id = old_scheduled.get('post_id') if old_scheduled else None
        if not db.cancel_scheduled(scheduled_id, reason="admin: deleted without replacement"):
            await _slot_already_sent(bot, cb_id, scheduled_id, folder_id, index, update.message_id,
                                     date_str, cb_prefix)
            return
        if old_post_id:
            _drop_other_slots(old_post_id, "admin: deleted in another slot")
            try:
                db.delete_post(old_post_id, reason="slot_deleted")
            except Exception as e:
                log.warning(f"cb_confirm_del_slot: не удалось удалить старый пост {old_post_id}: {e}")
        msg_mid = update.message_id
        await bot.answer_callback(cb_id, "Слот удалён")
        await _show_review(bot, folder_id, max(0, index - 1), msg_mid, date_str, cb_prefix, note="✅ Слот удалён")

    @dp.on_callback("ap_edit|")
    @dp.on_callback("today_edit|")
    async def cb_edit(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        cb_prefix = _cb_prefix(payload)
        parts   = payload.split("|")
        scheduled_id = int(parts[1])
        folder_id    = int(parts[2]) if len(parts) > 2 else None
        index        = int(parts[3]) if len(parts) > 3 else 0
        date_str     = parts[4] if len(parts) > 4 else clock.msk_now().strftime("%Y-%m-%d")
        msg_mid      = update.message_id
        chat_id      = update.chat_id or user_id

        current = db.get_scheduled_by_id(scheduled_id)
        if not current:
            await bot.answer_callback(cb_id, "Пост не найден")
            return

        set_state(user_id, AutopilotStates.waiting_edit_text)

        prompt_text = render(current.get('text'), current.get('text_markup'), max_visible=3500)
        prompt_kb = [[
            btn_callback("Отмена", f"{cb_prefix}_edit_cancel|{scheduled_id}|{folder_id}|{index}|{date_str}")
        ]]

        edited = False
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    prompt_text,
                    attachments=[inline_keyboard(prompt_kb)],
                )
                edited = True
            except Exception as e:
                log.warning(f"cb_edit: edit_message не удался (mid={msg_mid}): {e}")

        final_prompt_mid = msg_mid if edited else None
        if not edited:
            try:
                resp = await bot.send_message(
                    chat_id=chat_id,
                    text=prompt_text,
                    attachments=[inline_keyboard(prompt_kb)],
                )
                final_prompt_mid = message_id_of(resp)
            except Exception as e:
                log.error(f"cb_edit: send_message fallback не удался: {e}")

        user_editing_scheduled_id[user_id] = {
            'scheduled_id': scheduled_id,
            'folder_id': folder_id,
            'index': index,
            'date': date_str,
            'prompt_mid': final_prompt_mid,
            'cb_prefix': cb_prefix,
        }
        await bot.answer_callback(cb_id)

    def _slot_parts(payload: str) -> tuple | None:
        """(слот, город, номер на экране, дата) из кнопки «Ред. медиа»; None -
        кнопка испорчена."""
        parts = payload.split("|")
        if len(parts) < 3 or not (parts[1].isdigit() and parts[2].isdigit()) or (
                len(parts) > 3 and not parts[3].isdigit()):
            return None
        return (int(parts[1]), int(parts[2]), int(parts[3]) if len(parts) > 3 else 0,
                parts[4] if len(parts) > 4 else clock.msk_now().strftime("%Y-%m-%d"))

    async def _media_screen(update: Update, bot, sch: dict, folder_id: int, index: int, date_str: str,
                            cb_prefix: str) -> None:
        post = db.get_post_by_id(sch['post_id']) if sch.get('post_id') else None
        _, total = _slot_media(sch, post)
        slot = f"{sch['id']}|{folder_id}|{index}|{date_str}"
        text, kb = media_pick.screen(total, sch.get('media_pick'), f"{cb_prefix}_mp|{slot}",
                                     f"{cb_prefix}_review|{folder_id}|{date_str}|{index}")
        try:
            await bot.edit_message(update.message_id, text, attachments=[inline_keyboard(kb)])
        except Exception as e:
            log.warning(f"[REVIEW] экран выбора медиа не показан (mid={update.message_id}): {type(e).__name__}: {e}")

    @dp.on_callback("ap_media|")
    @dp.on_callback("today_media|")
    async def cb_media(update: Update, bot) -> None:
        """«Ред. медиа» поста плана (1.1): выбор - у слота, пост не меняется."""
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        payload = update.callback_data or ""
        cb_prefix = _cb_prefix(payload)
        parts = _slot_parts(payload)
        if parts is None:
            await bot.answer_callback(update.callback_id)
            return
        scheduled_id, folder_id, index, date_str = parts
        if await _slot_already_sent(bot, update.callback_id, scheduled_id, folder_id, index, update.message_id,
                                    date_str, cb_prefix):
            return
        if db.get_scheduled_by_id(scheduled_id).get('is_ad'):
            await bot.answer_callback(update.callback_id, "У рекламы медиа не выбираются")
            return
        await bot.answer_callback(update.callback_id)
        await _media_screen(update, bot, db.get_scheduled_by_id(scheduled_id), folder_id, index, date_str, cb_prefix)

    @dp.on_callback("ap_mp|")
    @dp.on_callback("today_mp|")
    async def cb_media_pick(update: Update, bot) -> None:
        """Галочка на экране выбора медиа слота - сохраняется сразу."""
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        payload = update.callback_data or ""
        cb_prefix = _cb_prefix(payload)
        parts = _slot_parts(payload)
        if parts is None:
            await bot.answer_callback(update.callback_id)
            return
        scheduled_id, folder_id, index, date_str = parts
        key = media_pick.key_of(payload)
        sch = db.get_scheduled_by_id(scheduled_id)
        if sch is None or key is None or sch.get('is_ad'):
            await bot.answer_callback(update.callback_id)
            return
        post = db.get_post_by_id(sch['post_id']) if sch.get('post_id') else None
        _, total = _slot_media(sch, post)
        from utils.media_items import toggle_pick
        pick = toggle_pick(sch.get('media_pick'), total, key)
        if not db.set_slot_media_pick(scheduled_id, pick):
            await _slot_already_sent(bot, update.callback_id, scheduled_id, folder_id, index, update.message_id,
                                     date_str, cb_prefix)
            return
        await bot.answer_callback(update.callback_id)
        await _media_screen(update, bot, db.get_scheduled_by_id(scheduled_id), folder_id, index, date_str, cb_prefix)

    @dp.on_callback("ap_edit_cancel|")
    @dp.on_callback("today_edit_cancel|")
    async def cb_edit_cancel(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        cb_prefix = _cb_prefix(payload)
        parts   = payload.split("|")
        folder_id = int(parts[2]) if len(parts) > 2 and parts[2] != "None" else None
        index     = int(parts[3]) if len(parts) > 3 else 0
        date_str  = parts[4] if len(parts) > 4 else clock.msk_now().strftime("%Y-%m-%d")
        clear_state(user_id)
        user_editing_scheduled_id.pop(user_id, None)
        msg_mid = update.message_id
        await bot.answer_callback(cb_id, "Отменено")
        if folder_id is not None:
            await _show_review(bot, folder_id, index, msg_mid, date_str, cb_prefix)

    @dp.on_callback("ap_back_to_cities")
    async def cb_ap_back(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        msg_mid = update.message_id
        clear_state(user_id)
        folders = db.get_folders()
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    Markup("<b>Автопилот</b>\n\nВыберите город:"),
                    attachments=[inline_keyboard(_cities_kb(folders))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("ap_close")
    async def cb_ap_close(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id = update.callback_id
        clear_state(user_id)
        await show_main(bot, update, user_id)
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # /today
    # ------------------------------------------------------------------

    @dp.on_message("/today")
    async def cmd_today(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        kb = _today_cities_kb()
        if kb is None:
            await open_menu(bot, update, user_id, "Нет городов с включённым автопилотом.", [[btn_callback("◀ Главное меню", "back_to_main_menu")]])
            return
        await open_menu(bot, update, user_id, "Выберите город для просмотра плана:", kb)

    # ------------------------------------------------------------------
    # FSM: редактирование текста запланированного поста
    # ------------------------------------------------------------------

    @dp.on_message(None)
    async def fsm_autopilot_edit(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        if not in_state(user_id, AutopilotStates.waiting_edit_text):
            return

        text, markup = admin_text(update)
        chat_id = update.chat_id or user_id

        data         = user_editing_scheduled_id.pop(user_id, {})
        scheduled_id = data.get('scheduled_id')
        folder_id    = data.get('folder_id')
        index        = data.get('index', 0)
        prompt_mid   = data.get('prompt_mid')
        cb_prefix    = data.get('cb_prefix', 'ap')

        clear_state(user_id)

        if not scheduled_id or not text:
            return True

        if not _slot_waiting(scheduled_id):
            # Пока админ писал текст, пост ушёл в канал: правка ни на что не повлияет.
            await bot.send_message(chat_id=chat_id, text=f"{SLOT_GONE}. Правка не применена.",
                                   attachments=[inline_keyboard([[btn_callback("◀ Главное меню", "back_to_main_menu")]])])
        else:
            try:
                db.update_scheduled_text(scheduled_id, text, dump_markup(markup))
            except Exception as e:
                log.error(f"[AP_FSM] Ошибка UPDATE: {e}")
                return True

        if prompt_mid:
            try:
                await bot.delete_message(prompt_mid)
                forget_screen(user_id, prompt_mid)
            except Exception:
                pass

        if folder_id is not None:
            chat_id = update.chat_id or user_id
            date_str = data.get('date') or clock.msk_now().strftime("%Y-%m-%d")
            await _show_review(bot, folder_id, index, None, date_str, cb_prefix, chat_id=chat_id, user_id=user_id)
        return True
