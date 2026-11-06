# handlers/urgent.py
"""
Экраны «Срочные» (#81; версия 1 - 04.11, 1.1 - решения владельца 05-06.11).
Отбор и уведомление - scheduler/urgent.py, жизнь срочной - database.py,
«Срочные», срочные слова - handlers/urgent_words.py.

  Срочные      - «Все срочные (M)», «Настройки», «Закрыть», «Назад» (в
                 главное меню); в тексте - сколько срочных в скольких городах.
                 Сюда же ведут кнопка уведомления и /urgent. Фильтра по
                 городу нет: город - в заголовке каждой срочной.
  Настройки    - «Города» (галочки, как в рекламе: где бот ищет срочные),
                 «Срочные слова», «Уведомления: вкл/выкл» (у каждого админа
                 свои).
  Срочная      - «Срочная k/N · город», текст, слово, время новости.
                 «Пред.» / «Далее» только листают, по кругу; «Ред. медиа»,
                 «Ред. текст» (правка - у срочной, пост не меняется);
                 «Удалить» (с подтверждением; для всех админов, текст больше
                 не придёт), «Опубликовать» (с подтверждением),
                 «Опубликовать все», «Назад», «Закрыть».

Листание - по курсору (сама срочная, а не место в списке, 27.07): новые
срочные, пришедшие между нажатиями, порядок не сдвигают. Свежие - первыми.
Повторное нажатие, пока предыдущее обрабатывается, отсекает диспетчер для
всех кнопок бота (max_api/press.py, 23.10).

Кнопки экранов до 1.1 не падают: «Далее» (urg_next) теперь только листает,
очередь города (urg_city) открывает все срочные; хвост очереди в кнопке
(|номер города или |all) не читается.
"""
import logging

from database import URGENT_MANUAL, URGENT_OFF, db
from handlers import media_pick
from handlers._kb import CITY_COLUMNS, forget_screen, is_admin, pick_kb, set_screen, short_city_name, show_main, toggle, with_note
from max_api import Markup, MaxDispatcher, Update, btn_callback, inline_keyboard, message_id_of, press
from scheduler.urgent import (URGENT_ALL_GAP, cities_word, delete_notice, is_stale, notice_key, publish_all,
                              publish_all_text, publish_urgent)
from state import UrgentStates, clear_state, in_state, set_state, user_editing_urgent_id
from utils import clock, media_items
from utils.message_text import admin_text, dump_markup, render

log = logging.getLogger(__name__)
URGENT_PREVIEW_CHARS = 900   # сколько текста срочной видно на экране
STALE_NOTE = "⚠️ Новости больше 3 часов - уже не срочная, не опубликована"
TAKEN_NOTE = "⚠️ Эту срочную уже публикуют, опубликовали или сняли"
EMPTY = "Новых срочных нет."


def _urgent_folders() -> list:
    """Города, где срочные можно включить: с ИИ-фильтром, в порядке списка
    городов."""
    filtered = db.ai_filtered_folders()
    return [f for f in db.get_folders() if f['id'] in filtered]


def _enabled(folders: list) -> set:
    modes = db.urgent_modes()
    return {f['id'] for f in folders if modes.get(f['id'], URGENT_OFF) != URGENT_OFF}


def _post_id(payload: str):
    """Номер срочной из кнопки вида urg_xxx|<номер>[|...]; испорченная - None."""
    parts = (payload or "").split("|")
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None


async def _edit_or_send(bot, chat_id: int, user_id: int, msg_mid, text, attachments) -> None:
    """Экран правкой сообщения msg_mid; не вышло или его нет - новым
    сообщением, и оно становится рабочим экраном админа."""
    if msg_mid:
        try:
            await bot.edit_message(msg_mid, text, attachments=attachments)
            await set_screen(bot, user_id, msg_mid)          # кнопка на другом сообщении - прежний экран убрать
            return
        except Exception as e:
            log.warning(f"[URGENT] экран не обновился (mid={msg_mid}), шлю новым: {type(e).__name__}: {e}")
    resp = await bot.send_message(chat_id=chat_id, text=text, attachments=attachments)
    await set_screen(bot, user_id, message_id_of(resp))


# --- экран «Срочные» ---------------------------------------------------------------

def _home(note: str = None) -> tuple:
    folders = _urgent_folders()
    enabled = _enabled(folders)
    counts = db.urgent_queue_counts()
    total = sum(counts.get(f['id'], 0) for f in folders if f['id'] in enabled)
    if not enabled:
        body = "Срочные выключены во всех городах. Включите города: «Настройки» - «Города»."
    elif total:
        cities = sum(1 for f in folders if counts.get(f['id']) and f['id'] in enabled)
        body = f"В очереди: {total} в {cities} {cities_word(cities)}"
    else:
        body = EMPTY
    text = with_note(note, Markup("<b>Срочные</b>\n\n{}").format(body))
    # «Закрыть» слева, «Назад» справа - так на всех экранах срочных (06.11).
    return text, [
        [btn_callback(f"Все срочные ({total})", "urg_all")],
        [btn_callback("Настройки", "urg_settings")],
        [btn_callback("Закрыть", "urg_close"), btn_callback("Назад", "urg_back")],
    ]


async def show_home(bot, chat_id: int, user_id: int, msg_mid=None, note: str = None) -> None:
    """Экран «Срочные» в сообщении msg_mid (или новым сообщением)."""
    text, kb = _home(note)
    await _edit_or_send(bot, chat_id, user_id, msg_mid, text, [inline_keyboard(kb)])


# --- «Настройки» и «Города» --------------------------------------------------------

def _settings(user_id: int, note: str = None) -> tuple:
    folders = _urgent_folders()
    notify = db.urgent_admin(user_id)['notify']
    text = with_note(note, Markup(
        "<b>Срочные: настройки</b>\n\nГорода: включено {} из {}\nСрочных слов: {}, исключений: {}").format(
        len(_enabled(folders)), len(folders), len(db.get_urgent_words("word")), len(db.get_urgent_words("exclude"))))
    return text, [
        [btn_callback("Города", "urg_cities"), btn_callback("Срочные слова", "urg_words")],
        [btn_callback("Закрыть", "urg_close"), btn_callback(f"Уведомления: {'вкл' if notify else 'выкл'}", "urg_notify")],
        [btn_callback("Назад", "urg_home")],
    ]


async def show_settings(bot, chat_id: int, user_id: int, msg_mid=None, note: str = None) -> None:
    text, kb = _settings(user_id, note)
    await _edit_or_send(bot, chat_id, user_id, msg_mid, text, [inline_keyboard(kb)])


CITIES_TEXT = Markup("<b>Срочные: города</b>\n\nОтметьте города, где бот ищет срочные новости. "
                     "Изменения сохраняются сразу.")


def _cities_kb() -> list:
    folders = _urgent_folders()
    items = [(f['id'], short_city_name(f['name'])) for f in folders]
    return pick_kb(items, _enabled(folders), "urg_cty", [[btn_callback("Готово", "urg_settings"), btn_callback("Главное меню", "back_to_main_menu")]], CITY_COLUMNS)


# --- срочная -----------------------------------------------------------------------

def _card_kb(post_id: int) -> list:
    return [
        [btn_callback("Пред.", f"urg_prev|{post_id}"), btn_callback("Далее", f"urg_next|{post_id}")],
        [btn_callback("Ред. медиа", f"urg_media|{post_id}"), btn_callback("Ред. текст", f"urg_edit|{post_id}")],
        [btn_callback("Удалить", f"urg_del|{post_id}"), btn_callback("Опубликовать", f"urg_pub|{post_id}")],
        [btn_callback("Опубликовать все", f"urg_puball|{post_id}"), btn_callback("Назад", "urg_home")],
        [btn_callback("Закрыть", "urg_close")],
    ]


def _media(post: dict) -> tuple:
    """(медиа, которые уйдут в канал, сколько медиа у поста всего)."""
    from utils.post_sender import get_media_urls
    full = get_media_urls(post) or []
    return media_items.apply_pick(full, post.get('urgent_media_pick')), len(full)


def _city_name(folder_id) -> str:
    folder = db.get_folder_by_id(folder_id)
    return folder['name'] if folder else 'Неизвестный город'


async def _render_card(bot, chat_id: int, user_id: int, post: dict, msg_mid=None, note: str = None):
    """Срочная на экране; нет её - экран «Срочные» (итог note - первой строкой)."""
    if not post:
        await show_home(bot, chat_id, user_id, msg_mid, note)
        return
    k, total = db.urgent_position(post)
    news_at = clock.to_msk(post['news_at']).strftime("%H:%M")
    media_urls, all_media = _media(post)
    edited = bool(post.get('urgent_text'))
    extra = [line for line in (media_pick.note(post.get('urgent_media_pick'), all_media),
                               "Текст изменён: в канал уйдёт этот" if edited else "") if line]
    # Текст экранирован, форматирование админа видно, первые 900 символов (#91, #92).
    text = render(
        post['urgent_text'] if edited else post.get('text'),
        post.get('urgent_text_markup') if edited else post.get('text_markup'),
        before=with_note(note, Markup("<b>Срочная {}/{} · {}</b>\n\n").format(k, total,
                                                                             _city_name(post.get('folder_id')))),
        after=Markup("\n\nКлючевое слово: <b>{}</b>\nВремя новости: {} МСК{}").format(
            post.get('word') or "", news_at, "".join(f"\n{line}" for line in extra)),
        max_visible=URGENT_PREVIEW_CHARS,
    )
    kb_att = inline_keyboard(_card_kb(post['id']))

    from utils.post_sender import send_with_media

    async def show(attachments):
        if msg_mid:
            return await bot.edit_message(msg_mid, text, attachments=attachments)
        resp = await bot.send_message(chat_id=chat_id, text=text, attachments=attachments)
        await set_screen(bot, user_id, message_id_of(resp))
        return resp

    if not msg_mid:
        await send_with_media(bot, media_urls, show, extra=[kb_att])
        return
    try:
        await send_with_media(bot, media_urls, show, extra=[kb_att])
    except Exception as e:
        log.warning(f"[URGENT] срочная {post['id']} не открылась с медиа (mid={msg_mid}), "
                    f"показываю без медиа: {type(e).__name__}: {e}")
        try:
            await bot.edit_message(msg_mid, text, attachments=[kb_att])
        except Exception as e2:
            log.error(f"[URGENT] экран срочной не обновился: {type(e2).__name__}: {e2}")


def _older(cursor: dict | None) -> dict | None:
    """Следующая по кругу: строго старше курсора, а после самой старой - самая
    свежая. Без курсора - самая свежая."""
    return (db.next_urgent(after=cursor) if cursor else None) or db.next_urgent()


def _newer(cursor: dict | None) -> dict | None:
    """Предыдущая по кругу: строго свежее курсора, а перед самой свежей -
    самая старая."""
    return (db.prev_urgent(before=cursor) if cursor else None) or db.prev_urgent()


async def _show_next(bot, chat_id: int, user_id: int, after: dict = None, msg_mid=None, note=None):
    """Срочная после after по кругу (без after - самая свежая); срочных нет -
    экран «Срочные»."""
    await _render_card(bot, chat_id, user_id, _older(after), msg_mid=msg_mid, note=note)


async def _show_same(bot, chat_id: int, user_id: int, post_id: int, msg_mid=None, note=None):
    """Та же срочная (после отмены и правки), если она ещё на экране; иначе -
    следующая."""
    post = db.get_urgent(post_id)
    if post is None or post['urgent_status'] != 'ready' or is_stale(post):
        await _show_next(bot, chat_id, user_id, after=post, msg_mid=msg_mid, note=note)
        return
    await _render_card(bot, chat_id, user_id, post, msg_mid=msg_mid, note=note)


def register(dp: MaxDispatcher) -> None:

    def _admin(update: Update):
        user_id = update.user_id
        return user_id if user_id and is_admin(user_id) else None

    def _chat(update: Update, user_id: int) -> int:
        return update.chat_id or user_id

    @dp.on_message("/urgent")
    async def cmd_urgent(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await show_home(bot, _chat(update, user_id), user_id)

    async def _open_home(update: Update, bot, note: str = None) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await bot.answer_callback(update.callback_id)
        await show_home(bot, _chat(update, user_id), user_id, update.message_id, note)

    @dp.on_callback("urg_open")
    async def cb_urg_open(update: Update, bot) -> None:
        """Кнопка уведомления: уведомление становится рабочим экраном админа -
        прежний экран удаляется (одно меню, 1.1), уведомлением оно больше не
        считается и с очередью не пропадёт."""
        user_id = _admin(update)
        if not user_id:
            return
        saved = db.get_bot_message(notice_key(user_id))
        if saved and str(saved['message_id']) == str(update.message_id):
            db.delete_bot_message(notice_key(user_id))
        await set_screen(bot, user_id, update.message_id)
        await _open_home(update, bot)

    @dp.on_callback("urg_home")
    async def cb_urg_home(update: Update, bot) -> None:
        await _open_home(update, bot)

    @dp.on_callback("urg_settings")
    async def cb_urg_settings(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await bot.answer_callback(update.callback_id)
        await show_settings(bot, _chat(update, user_id), user_id, update.message_id)

    @dp.on_callback("urg_notify")
    async def cb_urg_notify(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        notify = not db.urgent_admin(user_id)['notify']
        db.set_urgent_notify(user_id, notify)
        if not notify:
            await delete_notice(bot, user_id)
        await bot.answer_callback(update.callback_id)
        await show_settings(bot, _chat(update, user_id), user_id, update.message_id)

    @dp.on_callback("urg_cities")
    async def cb_urg_cities(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await bot.answer_callback(update.callback_id)
        await _edit_or_send(bot, _chat(update, user_id), user_id, update.message_id, CITIES_TEXT,
                            [inline_keyboard(_cities_kb())])

    @dp.on_callback("urg_cty|")
    async def cb_urg_cty(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        raw = (update.callback_data or "").split("|")[1]
        all_ids = [f['id'] for f in _urgent_folders()]
        key = raw if raw == "all" else (int(raw) if raw.lstrip("-").isdigit() else None)
        if key == "all" or key in all_ids:
            before = _enabled(_urgent_folders())
            after = set(toggle([f for f in all_ids if f in before], key, all_ids))
            if after - before:
                db.set_urgent_mode(after - before, URGENT_MANUAL)
            if before - after:
                db.set_urgent_mode(before - after, URGENT_OFF)
            log.info(f"[URGENT] админ {user_id}: срочные включены в {sorted(after)}")
        await bot.answer_callback(update.callback_id)
        await _edit_or_send(bot, _chat(update, user_id), user_id, update.message_id, CITIES_TEXT,
                            [inline_keyboard(_cities_kb())])

    @dp.on_callback("urg_all")
    @dp.on_callback("urg_city|")                 # кнопка города до 1.1: все срочные
    async def cb_urg_all(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        first = db.next_urgent()
        await bot.answer_callback(update.callback_id, None if first else EMPTY)
        await _render_card(bot, _chat(update, user_id), user_id, first, msg_mid=update.message_id)

    async def _browse(update: Update, bot, step) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        post_id = _post_id(update.callback_data)
        cursor = db.get_urgent(post_id) if post_id else None
        found = step(cursor)
        await bot.answer_callback(update.callback_id, None if found else EMPTY)
        await _render_card(bot, _chat(update, user_id), user_id, found, msg_mid=update.message_id)

    @dp.on_callback("urg_next|")
    async def cb_urg_next(update: Update, bot) -> None:
        """«Далее»: следующая, более старая; после самой старой - самая свежая.
        Только листает (1.1): срочная остаётся у всех админов. Кнопка до 1.1
        - тоже только листает."""
        await _browse(update, bot, _older)

    @dp.on_callback("urg_prev|")
    async def cb_urg_prev(update: Update, bot) -> None:
        """«Пред.»: более свежая; перед самой свежей - самая старая."""
        await _browse(update, bot, _newer)

    @dp.on_callback("urg_show|")
    async def cb_urg_show(update: Update, bot) -> None:
        """«К посту» с экрана выбора медиа."""
        user_id = _admin(update)
        post_id = _post_id(update.callback_data) if user_id else None
        if not post_id:
            return
        await bot.answer_callback(update.callback_id)
        await _show_same(bot, _chat(update, user_id), user_id, post_id, msg_mid=update.message_id)

    # --- «Удалить» -------------------------------------------------------------

    @dp.on_callback("urg_del|")
    async def cb_urg_del(update: Update, bot) -> None:
        """Подтверждение: лучше окно, чем потерянная из-за промаха срочная (06.11)."""
        user_id = _admin(update)
        post_id = _post_id(update.callback_data) if user_id else None
        if not post_id:
            return
        await bot.answer_callback(update.callback_id)
        await _edit_or_send(bot, _chat(update, user_id), user_id, update.message_id,
                            "Удалить срочную? Она пропадёт у всех админов, а этот текст больше не придёт.",
                            [inline_keyboard([[btn_callback("Да", f"urg_del_yes|{post_id}"),
                                               btn_callback("Нет", f"urg_del_no|{post_id}")]])])

    @dp.on_callback("urg_del_no|")
    async def cb_urg_del_no(update: Update, bot) -> None:
        user_id = _admin(update)
        post_id = _post_id(update.callback_data) if user_id else None
        if not post_id:
            return
        await bot.answer_callback(update.callback_id, "Отменено")
        await _show_same(bot, _chat(update, user_id), user_id, post_id, msg_mid=update.message_id)

    @dp.on_callback("urg_del_yes|")
    async def cb_urg_del_yes(update: Update, bot) -> None:
        """Срочная снята у всех админов (skipped), её копии в других городах -
        тоже, а отпечаток текста не даст ей прийти от другого источника (01.09:
        то же решение человека, что «Заменить» в автопилоте)."""
        user_id = _admin(update)
        post_id = _post_id(update.callback_data) if user_id else None
        if not post_id:
            return
        current = db.get_urgent(post_id)
        # Только с экрана: срочную, которую тем временем публикует другой
        # админ, «Удалить» со старого экрана не снимает (23.10).
        if current and db.skip_urgent(post_id, user_id):
            note = "✅ Срочная удалена"
            dismissed = db.dismiss_duplicate_urgent(post_id)
            if dismissed:
                note += f", ещё {dismissed} дублей снято из очереди"
            if current.get('folder_id') is not None and current.get('text'):
                try:
                    db._save_fingerprint(current['folder_id'], current['text'])
                except Exception as e:
                    log.warning(f"[URGENT] отпечаток срочной {post_id} не сохранён: {type(e).__name__}: {e}")
            log.info(f"[URGENT] админ {user_id}: срочная {post_id} удалена")
        else:
            note = TAKEN_NOTE
        await bot.answer_callback(update.callback_id, note)
        await _show_next(bot, _chat(update, user_id), user_id, after=current, msg_mid=update.message_id, note=note)

    # --- «Опубликовать» ----------------------------------------------------------

    @dp.on_callback("urg_pub|")
    async def cb_urg_pub(update: Update, bot) -> None:
        """Подтверждение перед публикацией - саму отправку не делает."""
        user_id = _admin(update)
        post_id = _post_id(update.callback_data) if user_id else None
        if not post_id:
            return
        post = db.get_urgent(post_id)
        if not post:
            await bot.answer_callback(update.callback_id, "Пост не найден")
            return
        if post['urgent_status'] == 'ready' and is_stale(post):
            await bot.answer_callback(update.callback_id, STALE_NOTE)
            await _show_next(bot, _chat(update, user_id), user_id, after=post, msg_mid=update.message_id,
                             note=STALE_NOTE)
            return
        channels = db.get_publish_channels_by_folder(post['folder_id'])
        if not channels:
            await bot.answer_callback(update.callback_id, "Нет каналов для публикации")
            return
        confirm_kb = [
            [btn_callback("Да, опубликовать", f"urg_pub_confirm|{post_id}")],
            [btn_callback("Отмена", f"urg_pub_cancel|{post_id}")],
        ]
        if update.message_id:
            try:
                await bot.edit_message(update.message_id, f"Опубликовать в {len(channels)} канал(ов)?",
                                       attachments=[inline_keyboard(confirm_kb)])
            except Exception as e:
                log.warning(f"[URGENT] подтверждение не показано (mid={update.message_id}): {e}")
        await bot.answer_callback(update.callback_id)

    @dp.on_callback("urg_pub_confirm|")
    async def cb_urg_pub_confirm(update: Update, bot) -> None:
        user_id = _admin(update)
        post_id = _post_id(update.callback_data) if user_id else None
        if not post_id:
            return
        cb_id, msg_mid, chat_id = update.callback_id, update.message_id, _chat(update, user_id)
        post = db.get_urgent(post_id)

        async def progress(channels: int) -> None:
            await press.progress(bot, f"Публикую в {channels} канал(ов)…")

        result = await publish_urgent(bot, post_id, user_id, progress=progress)
        outcome = result["outcome"]
        if outcome in ("missing", "no_channels"):
            await bot.answer_callback(cb_id, "Пост не найден" if outcome == "missing" else "Нет каналов для публикации")
            return
        if outcome in ("stale", "taken", "already"):
            note = {"stale": STALE_NOTE, "taken": TAKEN_NOTE,
                    "already": "⚠️ Этот пост уже опубликован или публикуется - повторно не отправлен"}[outcome]
            await bot.answer_callback(cb_id, note)
            await _show_next(bot, chat_id, user_id, after=post, msg_mid=msg_mid, note=note)
            return
        if outcome == "failed":
            note = "❌ Не удалось опубликовать, пост остался в очереди"
            await bot.answer_callback(cb_id, note)
            await _show_same(bot, chat_id, user_id, post_id, msg_mid=msg_mid, note=note)
            return
        notice = f"✅ Опубликовано в {len(result['sent'])} канал(ов)"
        if result["retrying"]:
            notice += f", ещё {len(result['retrying'])} - повтор в ближайшие минуты"
        if result["failed"]:
            notice += f", не удалось: {len(result['failed'])}"
        if result["dismissed"]:
            notice += f", ещё {result['dismissed']} дублей снято из очереди"
        await bot.answer_callback(cb_id, notice)
        # Итог - сразу: следующая срочная ниже ещё грузит своё медиа.
        await press.progress(bot, "Открываю следующую…", result=notice)
        await _show_next(bot, chat_id, user_id, after=post, msg_mid=msg_mid, note=notice)

    @dp.on_callback("urg_pub_cancel|")
    async def cb_urg_pub_cancel(update: Update, bot) -> None:
        user_id = _admin(update)
        post_id = _post_id(update.callback_data) if user_id else None
        if not post_id:
            return
        await bot.answer_callback(update.callback_id, "Отменено")
        await _show_same(bot, _chat(update, user_id), user_id, post_id, msg_mid=update.message_id)

    # --- «Опубликовать все» ------------------------------------------------------

    @dp.on_callback("urg_puball|")
    async def cb_urg_puball(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        on_screen = db.urgent_on_screen()
        if not on_screen:
            await bot.answer_callback(update.callback_id, EMPTY)
            await show_home(bot, _chat(update, user_id), user_id, update.message_id)
            return
        cities = len({u['folder_id'] for u in on_screen})
        gap = int(URGENT_ALL_GAP.total_seconds() // 60)
        back = _post_id(update.callback_data) or ""
        await bot.answer_callback(update.callback_id)
        await _edit_or_send(
            bot, _chat(update, user_id), user_id, update.message_id,
            f"Будет опубликовано {len(on_screen)} срочных в {cities} {cities_word(cities)}. "
            f"Где их несколько - по одной в {gap} минут. Опубликовать?",
            [inline_keyboard([[btn_callback("Да", "urg_puball_yes"), btn_callback("Нет", f"urg_puball_no|{back}")]])])

    @dp.on_callback("urg_puball_no|")
    async def cb_urg_puball_no(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        post_id = _post_id(update.callback_data)
        await bot.answer_callback(update.callback_id, "Отменено")
        if post_id:
            await _show_same(bot, _chat(update, user_id), user_id, post_id, msg_mid=update.message_id)
        else:
            await show_home(bot, _chat(update, user_id), user_id, update.message_id)

    @dp.on_callback("urg_puball_yes")
    async def cb_urg_puball_yes(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return

        async def progress(text: str) -> None:
            await press.progress(bot, text)

        await press.progress(bot, "Ставлю срочные в очередь…")
        summary = publish_all_text(await publish_all(bot, user_id, progress=progress))
        await bot.answer_callback(update.callback_id, summary)
        await show_home(bot, _chat(update, user_id), user_id, update.message_id, note=summary)

    # --- «Ред. медиа» ------------------------------------------------------------

    async def _media_screen(update: Update, bot, user_id: int, post: dict) -> None:
        _, total = _media(post)
        text, kb = media_pick.screen(total, post.get('urgent_media_pick'), f"urg_mp|{post['id']}",
                                     f"urg_show|{post['id']}")
        await _edit_or_send(bot, _chat(update, user_id), user_id, update.message_id, text,
                            [inline_keyboard(kb)])

    @dp.on_callback("urg_media|")
    async def cb_urg_media(update: Update, bot) -> None:
        user_id = _admin(update)
        post_id = _post_id(update.callback_data) if user_id else None
        if not post_id:
            return
        post = db.get_urgent(post_id)
        if not post or post['urgent_status'] != 'ready':
            await bot.answer_callback(update.callback_id, TAKEN_NOTE)
            await _show_next(bot, _chat(update, user_id), user_id, after=post, msg_mid=update.message_id,
                             note=TAKEN_NOTE)
            return
        await bot.answer_callback(update.callback_id)
        await _media_screen(update, bot, user_id, post)

    @dp.on_callback("urg_mp|")
    async def cb_urg_media_pick(update: Update, bot) -> None:
        """Галочка медиа срочной - сохраняется сразу."""
        user_id = _admin(update)
        post_id = _post_id(update.callback_data) if user_id else None
        key = media_pick.key_of(update.callback_data or "")
        if not post_id or key is None:
            return
        post = db.get_urgent(post_id)
        _, total = _media(post) if post else (None, 0)
        if not post or not db.set_urgent_media_pick(post_id, media_items.toggle_pick(
                post.get('urgent_media_pick'), total, key)):
            await bot.answer_callback(update.callback_id, TAKEN_NOTE)
            await _show_next(bot, _chat(update, user_id), user_id, after=post, msg_mid=update.message_id,
                             note=TAKEN_NOTE)
            return
        await bot.answer_callback(update.callback_id)
        await _media_screen(update, bot, user_id, db.get_urgent(post_id))

    # --- «Ред. текст» ------------------------------------------------------------

    @dp.on_callback("urg_edit|")
    async def cb_urg_edit(update: Update, bot) -> None:
        """Текст для канала: правка хранится у срочной, пост не меняется - по
        его тексту сравнивают отпечатки, и тот же текст из другого источника
        иначе пришёл бы как новый (06.11)."""
        user_id = _admin(update)
        post_id = _post_id(update.callback_data) if user_id else None
        if not post_id:
            return
        msg_mid, chat_id = update.message_id, _chat(update, user_id)
        post = db.get_urgent(post_id)
        if not post:
            await bot.answer_callback(update.callback_id, "Пост не найден")
            return

        set_state(user_id, UrgentStates.waiting_edit_text)
        edited = bool(post.get('urgent_text'))
        prompt_text = render(post['urgent_text'] if edited else post.get('text'),
                             post.get('urgent_text_markup') if edited else post.get('text_markup'),
                             max_visible=3500)
        prompt_kb = [[btn_callback("Отмена", f"urg_edit_cancel|{post_id}")]]

        prompt_mid = None
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, prompt_text, attachments=[inline_keyboard(prompt_kb)])
                prompt_mid = msg_mid
            except Exception as e:
                log.warning(f"[URGENT] приглашение к правке не показано (mid={msg_mid}): {e}")
        if prompt_mid is None:
            try:
                resp = await bot.send_message(chat_id=chat_id, text=prompt_text,
                                              attachments=[inline_keyboard(prompt_kb)])
                prompt_mid = message_id_of(resp)
            except Exception as e:
                log.error(f"[URGENT] приглашение к правке не отправлено: {e}")

        user_editing_urgent_id[user_id] = {'post_id': post_id, 'prompt_mid': prompt_mid}
        await bot.answer_callback(update.callback_id)

    @dp.on_callback("urg_edit_cancel|")
    async def cb_urg_edit_cancel(update: Update, bot) -> None:
        user_id = _admin(update)
        post_id = _post_id(update.callback_data) if user_id else None
        if not post_id:
            return
        clear_state(user_id)
        user_editing_urgent_id.pop(user_id, None)
        await bot.answer_callback(update.callback_id, "Отменено")
        await _show_same(bot, _chat(update, user_id), user_id, post_id, msg_mid=update.message_id)

    @dp.on_message(None)
    async def fsm_urg_edit_text(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id or not in_state(user_id, UrgentStates.waiting_edit_text):
            return
        text, markup = admin_text(update)
        data = user_editing_urgent_id.pop(user_id, {})
        clear_state(user_id)
        post_id = data.get('post_id')
        if not post_id or not text:
            return True
        note = None
        if db.set_urgent_text(post_id, text, dump_markup(markup)):
            log.info(f"[URGENT] админ {user_id}: текст срочной {post_id} изменён")
        else:
            note = f"{TAKEN_NOTE} - правка не применена"
        if data.get('prompt_mid'):
            try:
                await bot.delete_message(data['prompt_mid'])
                forget_screen(user_id, data['prompt_mid'])
            except Exception as e:
                log.warning(f"[URGENT] приглашение к правке не удалилось: {type(e).__name__}: {e}")
        await _show_same(bot, _chat(update, user_id), user_id, post_id, note=note)
        return True

    # --- выход -------------------------------------------------------------------

    @dp.on_callback("urg_close")
    @dp.on_callback("urg_back")
    async def cb_urg_close(update: Update, bot) -> None:
        """«Закрыть» и «Назад» с главного экрана срочных - главное меню."""
        user_id = _admin(update)
        if not user_id:
            return
        clear_state(user_id)
        await show_main(bot, update, user_id)
