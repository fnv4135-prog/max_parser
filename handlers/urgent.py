# handlers/urgent.py
"""
Экран «Срочные» (#81, версия 1; устроен как автопилот - решение владельца
04.11). Отбор и уведомление - scheduler/urgent.py, жизнь срочной -
database.py, «Срочные».

  Срочные      - «Все срочные (N)», города с очередью, «Города: включено K
                 из M», «Уведомления: вкл/выкл» (у каждого админа свои),
                 «Закрыть». Сюда же ведут кнопка уведомления и /urgent.
  Города       - выбор галочками, как в рекламе (handlers/_kb.pick_kb):
                 где бот ищет срочные. Сохраняется сразу.
  Срочная      - пост, город, слово, время новости; «Далее», «Опубликовать»,
                 «Редактировать», «К списку». Очередь - всех городов или
                 одного (scope в кнопках); кончилась - снова экран «Срочные».

Навигация - по курсору (сама срочная, а не место в списке, 27.07): новые
срочные, пришедшие между нажатиями, порядок не сдвигают. «Далее» снимает
срочную (skipped) и открывает следующую.
"""
import logging

from database import URGENT_MANUAL, URGENT_OFF, db
from handlers._kb import (CITY_COLUMNS, city_button, grid, is_admin, pick_kb, short_city_name, show_main, toggle,
                          with_note)
from max_api import Markup, MaxDispatcher, Update, btn_callback, inline_keyboard, message_id_of, press
from scheduler.urgent import cities_word, delete_notice, is_stale, notice_key, publish_urgent
from state import UrgentStates, clear_state, in_state, set_state, user_editing_urgent_id
from utils import clock
from utils.message_text import admin_text, dump_markup, render

log = logging.getLogger(__name__)
URGENT_PREVIEW_CHARS = 900   # сколько текста срочной видно на экране
ALL = "all"                  # очередь всех городов
STALE_NOTE = "⚠️ Новости больше 3 часов - уже не срочная, не опубликована"
_DEFAULT_URGENT_WORDS = [
    "дтп", "авария", "пожар", "чс", "срочно", "экстренно",
    "взрыв", "эвакуация", "погиб", "задержан", "обрушение",
    "затопление", "стрельба", "взрывчатка", "теракт",
]


# Повторное нажатие, пока предыдущее обрабатывается, отсекает диспетчер для
# всех кнопок бота (max_api/press.py, 23.10): двойной тап не гоняет очередь
# вхолостую и не шлёт пост в каналы дважды.


def _ensure_defaults():
    if not db.get_urgent_words():
        for w in _DEFAULT_URGENT_WORDS:
            db.add_urgent_word(w)


def _urgent_folders() -> list:
    """Города, где срочные можно включить: с ИИ-фильтром, в порядке списка
    городов."""
    from utils.ai_filter import ENABLED_FOLDER_IDS
    return [f for f in db.get_folders() if f['id'] in ENABLED_FOLDER_IDS]


def _enabled(folders: list) -> set:
    modes = db.urgent_modes()
    return {f['id'] for f in folders if modes.get(f['id'], URGENT_OFF) != URGENT_OFF}


def _scope(payload: str, position: int = 2):
    """Очередь из кнопки: номер города или ALL. Кнопки до 04.11 без неё - ALL."""
    parts = payload.split("|")
    raw = parts[position] if len(parts) > position else ALL
    return int(raw) if raw.lstrip("-").isdigit() else ALL


def _folder_of(scope):
    return None if scope == ALL else scope


async def _edit_or_send(bot, chat_id: int, msg_mid, text, attachments) -> None:
    if msg_mid:
        try:
            await bot.edit_message(msg_mid, text, attachments=attachments)
            return
        except Exception as e:
            log.warning(f"[URGENT] экран не обновился (mid={msg_mid}), шлю новым: {type(e).__name__}: {e}")
    await bot.send_message(chat_id=chat_id, text=text, attachments=attachments)


# --- экран «Срочные» ---------------------------------------------------------------

def _home(user_id: int, note: str = None) -> tuple:
    folders = _urgent_folders()
    enabled = _enabled(folders)
    counts = db.urgent_queue_counts()
    total = sum(counts.get(f['id'], 0) for f in folders if f['id'] in enabled)
    if not enabled:
        body = "Срочные выключены во всех городах. Включите города кнопкой «Города»."
    elif total:
        cities = sum(1 for f in folders if counts.get(f['id']) and f['id'] in enabled)
        body = f"В очереди: {total} в {cities} {cities_word(cities)}"
    else:
        body = "Новых срочных нет."
    text = with_note(note, Markup("<b>Срочные</b>\n\n{}").format(body))
    notify = db.urgent_admin(user_id)['notify']
    footer = [
        [btn_callback(f"Города: включено {len(enabled)} из {len(folders)}", "urg_cities")],
        [btn_callback(f"Уведомления: {'вкл' if notify else 'выкл'}", "urg_notify")],
        [btn_callback("Закрыть", "urg_close")],
    ]
    top = [[btn_callback(f"Все срочные ({total})", "urg_all")]] if total else []
    cities = [city_button(f, f"urg_city|{f['id']}", count=counts[f['id']])
              for f in folders if f['id'] in enabled and counts.get(f['id'])]
    return text, top + grid(cities, len(top) + len(footer), CITY_COLUMNS) + footer


async def show_home(bot, chat_id: int, user_id: int, msg_mid=None, note: str = None) -> None:
    """Экран «Срочные» в сообщении msg_mid (или новым сообщением)."""
    _ensure_defaults()
    text, kb = _home(user_id, note)
    await _edit_or_send(bot, chat_id, msg_mid, text, [inline_keyboard(kb)])


# --- экран «Города» ------------------------------------------------------------------

CITIES_TEXT = Markup("<b>Срочные: города</b>\n\nОтметьте города, где бот ищет срочные новости. "
                     "Изменения сохраняются сразу.")


def _cities_kb() -> list:
    folders = _urgent_folders()
    items = [(f['id'], short_city_name(f['name'])) for f in folders]
    return pick_kb(items, _enabled(folders), "urg_cty", [[btn_callback("Готово", "urg_home")]], CITY_COLUMNS)


# --- срочная -----------------------------------------------------------------------

def _card_kb(post_id: int, scope) -> list:
    return [
        [btn_callback("Далее", f"urg_next|{post_id}|{scope}"),
         btn_callback("Опубликовать", f"urg_pub|{post_id}|{scope}")],
        [btn_callback("Редактировать", f"urg_edit|{post_id}|{scope}")],
        [btn_callback("К списку", "urg_home")],
    ]


async def _render_card(bot, chat_id: int, user_id: int, post: dict, scope, msg_mid=None, note: str = None):
    """Срочная на экране; нет её - экран «Срочные» (итог note - первой строкой)."""
    if not post:
        await show_home(bot, chat_id, user_id, msg_mid, note)
        return
    folder = db.get_folder_by_id(post.get('folder_id'))
    city = folder['name'] if folder else 'Неизвестный город'
    counts = db.urgent_queue_counts()
    left = sum(counts.values()) if scope == ALL else counts.get(scope, 0)
    news_at = clock.to_msk(post['news_at']).strftime("%H:%M")
    # Текст экранирован, форматирование админа видно, первые 900 символов (#91, #92).
    text = render(
        post.get('text'), post.get('text_markup'),
        before=with_note(note, Markup("<b>СРОЧНАЯ</b> — {}\n\n").format(city)),
        after=Markup("\n\nКлючевое слово: <b>{}</b>\nВремя новости: {} МСК\nВ очереди: {}").format(
            post.get('word') or "", news_at, left),
        max_visible=URGENT_PREVIEW_CHARS,
    )
    kb_att = inline_keyboard(_card_kb(post['id'], scope))

    from utils.post_sender import get_media_urls, send_with_media
    media_urls = get_media_urls(post) or []

    async def show(attachments):
        if msg_mid:
            return await bot.edit_message(msg_mid, text, attachments=attachments)
        return await bot.send_message(chat_id=chat_id, text=text, attachments=attachments)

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


async def _show_next(bot, chat_id: int, user_id: int, scope, after: dict = None, msg_mid=None, note=None):
    """Следующая срочная очереди scope: без after - самая свежая, с after -
    первая строго старше неё."""
    post = db.next_urgent(_folder_of(scope), after=after)
    await _render_card(bot, chat_id, user_id, post, scope, msg_mid=msg_mid, note=note)


async def _show_same(bot, chat_id: int, user_id: int, post_id: int, scope, msg_mid=None, note=None):
    """Та же срочная (после отмены и правки), если она ещё ждёт решения;
    иначе - следующая."""
    post = db.get_urgent(post_id)
    if post and (post['urgent_status'] != 'ready' or is_stale(post)):
        await _show_next(bot, chat_id, user_id, scope, after=post, msg_mid=msg_mid, note=note)
        return
    await _render_card(bot, chat_id, user_id, post, scope, msg_mid=msg_mid, note=note)


def register(dp: MaxDispatcher) -> None:

    def _admin(update: Update):
        user_id = update.user_id
        return user_id if user_id and is_admin(user_id) else None

    @dp.on_message("/urgent")
    async def cmd_urgent(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await show_home(bot, update.chat_id or user_id, user_id)

    async def _open_home(update: Update, bot, note: str = None) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await bot.answer_callback(update.callback_id)
        await show_home(bot, update.chat_id or user_id, user_id, update.message_id, note)

    @dp.on_callback("urg_open")
    async def cb_urg_open(update: Update, bot) -> None:
        """Кнопка уведомления: уведомление становится экраном «Срочные» и
        больше не удаляется как уведомление."""
        user_id = _admin(update)
        if not user_id:
            return
        saved = db.get_bot_message(notice_key(user_id))
        if saved and str(saved['message_id']) == str(update.message_id):
            db.delete_bot_message(notice_key(user_id))
        await _open_home(update, bot)

    @dp.on_callback("urg_home")
    async def cb_urg_home(update: Update, bot) -> None:
        await _open_home(update, bot)

    @dp.on_callback("urg_notify")
    async def cb_urg_notify(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        notify = not db.urgent_admin(user_id)['notify']
        db.set_urgent_notify(user_id, notify)
        if not notify:
            await delete_notice(bot, user_id)
        await _open_home(update, bot)

    @dp.on_callback("urg_cities")
    async def cb_urg_cities(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await bot.answer_callback(update.callback_id)
        await _edit_or_send(bot, update.chat_id or user_id, update.message_id, CITIES_TEXT,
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
        await _edit_or_send(bot, update.chat_id or user_id, update.message_id, CITIES_TEXT,
                            [inline_keyboard(_cities_kb())])

    @dp.on_callback("urg_all")
    async def cb_urg_all(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await bot.answer_callback(update.callback_id)
        await _show_next(bot, update.chat_id or user_id, user_id, ALL, msg_mid=update.message_id)

    @dp.on_callback("urg_city|")
    async def cb_urg_city(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await bot.answer_callback(update.callback_id)
        await _show_next(bot, update.chat_id or user_id, user_id, _scope(update.callback_data, 1),
                         msg_mid=update.message_id)

    @dp.on_callback("urg_next|")
    async def cb_urg_next(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        payload = update.callback_data or ""
        post_id, scope = int(payload.split("|")[1]), _scope(payload)
        current = db.get_urgent(post_id)
        # Только из очереди: "Далее" со старого экрана не снимает срочную, которую
        # тем временем публикует или опубликовал другой админ (23.10).
        if current and db.skip_urgent(post_id, user_id):
            db.dismiss_duplicate_urgent(post_id)
            # 01.09: то же решение человека, что и "Заменить" в автопилоте -
            # отклонённый вручную текст не должен прийти повторно от другого
            # источника.
            if current.get('folder_id') is not None and current.get('text'):
                try:
                    db._save_fingerprint(current['folder_id'], current['text'])
                except Exception as e:
                    log.warning(f"[URGENT] отпечаток срочной {post_id} не сохранён: {type(e).__name__}: {e}")
        await bot.answer_callback(update.callback_id)
        await _show_next(bot, update.chat_id or user_id, user_id, scope, after=current, msg_mid=update.message_id)

    @dp.on_callback("urg_pub|")
    async def cb_urg_pub(update: Update, bot) -> None:
        """Подтверждение перед публикацией - саму отправку не делает."""
        user_id = _admin(update)
        if not user_id:
            return
        payload = update.callback_data or ""
        post_id, scope = int(payload.split("|")[1]), _scope(payload)
        post = db.get_urgent(post_id)
        if not post:
            await bot.answer_callback(update.callback_id, "Пост не найден")
            return
        if post['urgent_status'] == 'ready' and is_stale(post):
            await bot.answer_callback(update.callback_id, STALE_NOTE)
            await _show_next(bot, update.chat_id or user_id, user_id, scope, after=post,
                             msg_mid=update.message_id, note=STALE_NOTE)
            return
        channels = db.get_publish_channels_by_folder(post['folder_id'])
        if not channels:
            await bot.answer_callback(update.callback_id, "Нет каналов для публикации")
            return
        confirm_kb = [
            [btn_callback("Да, опубликовать", f"urg_pub_confirm|{post_id}|{scope}")],
            [btn_callback("Отмена", f"urg_pub_cancel|{post_id}|{scope}")],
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
        if not user_id:
            return
        cb_id, msg_mid, chat_id = update.callback_id, update.message_id, update.chat_id or user_id
        payload = update.callback_data or ""
        post_id, scope = int(payload.split("|")[1]), _scope(payload)

        post = db.get_urgent(post_id)

        async def progress(channels: int) -> None:
            await press.progress(bot, f"Публикую в {channels} канал(ов)…")

        result = await publish_urgent(bot, post_id, user_id, progress=progress)
        outcome = result["outcome"]
        if outcome in ("missing", "no_channels"):
            await bot.answer_callback(cb_id, "Пост не найден" if outcome == "missing" else "Нет каналов для публикации")
            return
        if outcome in ("stale", "taken", "already"):
            note = {"stale": STALE_NOTE,
                    "taken": "⚠️ Эту срочную уже публикуют, опубликовали или сняли",
                    "already": "⚠️ Этот пост уже опубликован или публикуется - повторно не отправлен"}[outcome]
            await bot.answer_callback(cb_id, note)
            await _show_next(bot, chat_id, user_id, scope, after=post, msg_mid=msg_mid, note=note)
            return
        if outcome == "failed":
            note = "❌ Не удалось опубликовать, пост остался в очереди"
            await bot.answer_callback(cb_id, note)
            await _show_same(bot, chat_id, user_id, post_id, scope, msg_mid=msg_mid, note=note)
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
        await _show_next(bot, chat_id, user_id, scope, after=post, msg_mid=msg_mid, note=notice)

    @dp.on_callback("urg_pub_cancel|")
    async def cb_urg_pub_cancel(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        payload = update.callback_data or ""
        await bot.answer_callback(update.callback_id, "Отменено")
        await _show_same(bot, update.chat_id or user_id, user_id, int(payload.split("|")[1]), _scope(payload),
                         msg_mid=update.message_id)

    @dp.on_callback("urg_edit|")
    async def cb_urg_edit(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        payload = update.callback_data or ""
        post_id, scope = int(payload.split("|")[1]), _scope(payload)
        msg_mid, chat_id = update.message_id, update.chat_id or user_id

        post = db.get_post_by_id(post_id)
        if not post:
            await bot.answer_callback(update.callback_id, "Пост не найден")
            return

        set_state(user_id, UrgentStates.waiting_edit_text)
        prompt_text = render(post.get('text'), post.get('text_markup'), max_visible=3500)
        prompt_kb = [[btn_callback("Отмена", f"urg_edit_cancel|{post_id}|{scope}")]]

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

        user_editing_urgent_id[user_id] = {'post_id': post_id, 'prompt_mid': prompt_mid, 'scope': scope}
        await bot.answer_callback(update.callback_id)

    @dp.on_callback("urg_edit_cancel|")
    async def cb_urg_edit_cancel(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        payload = update.callback_data or ""
        clear_state(user_id)
        user_editing_urgent_id.pop(user_id, None)
        await bot.answer_callback(update.callback_id, "Отменено")
        await _show_same(bot, update.chat_id or user_id, user_id, int(payload.split("|")[1]), _scope(payload),
                         msg_mid=update.message_id)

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
        try:
            db.update_post_text(post_id, text, dump_markup(markup))
        except Exception as e:
            log.error(f"[URGENT_FSM] Ошибка UPDATE: {e}")
            return True
        if data.get('prompt_mid'):
            try:
                await bot.delete_message(data['prompt_mid'])
            except Exception:
                pass
        await _show_same(bot, update.chat_id or user_id, user_id, post_id, data.get('scope', ALL))
        return True

    @dp.on_callback("urg_close")
    async def cb_urg_close(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await show_main(bot, update, user_id)
