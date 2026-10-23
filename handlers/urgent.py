# handlers/urgent.py
"""
Срочные новости — посты с ключевыми словами.
Команды: /urgent
Меню: кнопка "Срочные"

Навигация построена на keyset-принципе (курсор = сам текущий пост, не позиция
в списке) -- см. баг с дрейфом индекса при живом поступлении срочных,
27.07.2026. "Далее" помечает пост skipped и переходит к следующему; отдельной
кнопки "Пропустить" больше нет -- она объединена с "Далее".
"""
import logging
from max_api import Markup, MaxDispatcher, Update, btn_callback, inline_keyboard, message_id_of, press
from handlers._kb import is_admin, show_main, with_note
from database import db
from state import set_state, clear_state, in_state, UrgentStates, user_editing_urgent_id
from utils.delete_utils import delete_message_later
from utils.message_text import admin_text, dump_markup, render

log = logging.getLogger(__name__)
URGENT_PREVIEW_CHARS = 900   # сколько текста срочной видно на экране
_DEFAULT_URGENT_WORDS = [
    "дтп", "авария", "пожар", "чс", "срочно", "экстренно",
    "взрыв", "эвакуация", "погиб", "задержан", "обрушение",
    "затопление", "стрельба", "взрывчатка", "теракт",
]


# Повторное нажатие, пока предыдущее обрабатывается, отсекает диспетчер для
# всех кнопок бота (max_api/press.py, 23.10): двойной тап не гоняет очередь
# вхолостую и не шлёт пост в каналы дважды.


def _ensure_defaults():
    words = db.get_urgent_words()
    if not words:
        for w in _DEFAULT_URGENT_WORDS:
            db.add_urgent_word(w)


def _urgent_kb(post_id: int) -> list:
    return [
        [btn_callback("Далее", f"urg_next|{post_id}"),
         btn_callback("Опубликовать", f"urg_pub|{post_id}")],
        [btn_callback("Редактировать", f"urg_edit|{post_id}")],
        [btn_callback("Закрыть", "urg_close")],
    ]


async def _render_urgent(bot, chat_id: int, post: dict, msg_mid: str = None, note: str = None):
    """Отрисовывает переданный пост (или 'очередь пуста', если post falsy).
    Какой именно пост показать -- решает вызывающий код, эта функция только рендерит.
    note - итог предыдущего действия первой строкой ("✅ Опубликовано в 3 канала")."""
    if not post:
        text = with_note(note, "Нет новых срочных новостей.")
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, text, attachments=[
                    inline_keyboard([[btn_callback("Закрыть", "urg_close")]])
                ])
            except Exception:
                await bot.send_message(chat_id=chat_id, text=text)
        else:
            await bot.send_message(chat_id=chat_id, text=text)
        return

    folder = db.get_folder_by_id(post.get('folder_id'))
    city   = folder['name'] if folder else 'Неизвестный город'
    urgent_word  = post.get('urgent_word', '')
    total = db.get_urgent_count()

    # Текст экранирован, форматирование админа видно, первые 900 символов (#91, #92).
    nav_text = render(
        post.get('text'), post.get('text_markup'),
        before=with_note(note, Markup("<b>СРОЧНАЯ</b> — {}\n\n").format(city)),
        after=Markup("\n\nКлючевое слово: <b>{}</b>\nВсего в очереди: {}").format(urgent_word or "", total),
        max_visible=URGENT_PREVIEW_CHARS,
    )

    kb_att = inline_keyboard(_urgent_kb(post['id']))

    from utils.post_sender import get_media_urls, send_with_media
    media_urls = get_media_urls(post) or []

    async def show(attachments):
        if msg_mid:
            return await bot.edit_message(msg_mid, nav_text, attachments=attachments)
        return await bot.send_message(chat_id=chat_id, text=nav_text, attachments=attachments)

    if msg_mid:
        try:
            await send_with_media(bot, media_urls, show, extra=[kb_att])
        except Exception as e:
            log.warning(f"[URGENT] edit_message не удался (mid={msg_mid}), пробую без медиа: {type(e).__name__}: {e}")
            try:
                await bot.edit_message(msg_mid, nav_text, attachments=[kb_att])
            except Exception as e2:
                log.error(f"[URGENT] fallback тоже не удался, экран не обновился: {type(e2).__name__}: {e2}")
    else:
        await send_with_media(bot, media_urls, show, extra=[kb_att])


async def _show_next_urgent(bot, chat_id: int, after_post: dict = None, msg_mid: str = None, note: str = None):
    """Показывает следующий пост в очереди. Без after_post -- самый новый
    (точка входа в раздел). С after_post -- первый строго старше него по
    (parsed_at, id) -- keyset-навигация, не зависит от того, сколько новых
    срочных прилетело между вызовами."""
    if after_post is None:
        post = db.get_next_urgent_post()
    else:
        post = db.get_next_urgent_post(after_post.get('parsed_at'), after_post['id'])
    await _render_urgent(bot, chat_id, post, msg_mid=msg_mid, note=note)


async def _show_same_urgent(bot, chat_id: int, post_id: int, msg_mid: str = None, note: str = None):
    """Показывает конкретный пост по id (не 'следующий', а именно этот) --
    используется после отмены/сохранения правки, где нужно вернуться туда же,
    откуда пришли, а не двигаться по очереди дальше."""
    post = db.get_post_by_id(post_id)
    await _render_urgent(bot, chat_id, post, msg_mid=msg_mid, note=note)


def register(dp: MaxDispatcher) -> None:

    @dp.on_message("/urgent")
    async def cmd_urgent(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        chat_id = update.chat_id or user_id
        _ensure_defaults()
        count = db.get_urgent_count()
        if count == 0:
            resp = await bot.send_message(chat_id=chat_id, text="Нет новых срочных новостей.")
            mid = message_id_of(resp)
            if mid: delete_message_later(bot, mid, delay=10)
            return
        await _show_next_urgent(bot, chat_id)

    @dp.on_callback("urg_next|")
    async def cb_urg_next(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        post_id = int(payload.split("|")[1])
        msg_mid = update.message_id
        chat_id = update.chat_id or user_id

        current = db.get_post_by_id(post_id)
        # Только из очереди: "Далее" со старого экрана не снимает срочную, которую
        # тем временем публикует или опубликовал другой админ (23.10).
        if current and db.skip_urgent(post_id):
            db.dismiss_duplicate_urgent(post_id)
            # 01.09: то же решение человека, что и "Заменить" в автопилоте -
            # отклонённый вручную текст не должен прийти повторно от другого
            # источника. ИИ-отказы (urgent_worker в scheduler/jobs.py) не трогаем -
            # доверяем той же модели, что уже отбирает посты в автопилот,
            # и не хотим тратить лишний вызов ollama на заведомо отклонённое.
            folder_id = current.get('folder_id')
            text = current.get('text')
            if folder_id is not None and text:
                try:
                    db._save_fingerprint(folder_id, text)
                except Exception as e:
                    log.warning(f"cb_urg_next: не удалось сохранить отпечаток поста {post_id}: {e}")
        await bot.answer_callback(cb_id)
        await _show_next_urgent(bot, chat_id, after_post=current, msg_mid=msg_mid)

    @dp.on_callback("urg_pub|")
    async def cb_urg_pub(update: Update, bot) -> None:
        """Показывает подтверждение перед публикацией -- саму отправку не делает."""
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        post_id = int(payload.split("|")[1])
        msg_mid = update.message_id

        post = db.get_post_by_id(post_id)
        if not post:
            await bot.answer_callback(cb_id, "Пост не найден")
            return

        channels = db.get_publish_channels_by_folder(post['folder_id'])
        if not channels:
            await bot.answer_callback(cb_id, "Нет каналов для публикации")
            return

        confirm_text = f"Опубликовать в {len(channels)} канал(ов)?"
        confirm_kb = [
            [btn_callback("Да, опубликовать", f"urg_pub_confirm|{post_id}")],
            [btn_callback("Отмена", f"urg_pub_cancel|{post_id}")],
        ]
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, confirm_text, attachments=[inline_keyboard(confirm_kb)])
            except Exception as e:
                log.warning(f"cb_urg_pub: edit_message не удался (mid={msg_mid}): {e}")
        await bot.answer_callback(cb_id)

    @dp.on_callback("urg_pub_confirm|")
    async def cb_urg_pub_confirm(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        post_id = int(payload.split("|")[1])
        msg_mid = update.message_id
        chat_id = update.chat_id or user_id

        post = db.get_post_by_id(post_id)
        if not post:
            await bot.answer_callback(cb_id, "Пост не найден")
            return

        channels = db.get_publish_channels_by_folder(post['folder_id'])
        if not channels:
            await bot.answer_callback(cb_id, "Нет каналов для публикации")
            return

        # Забрать срочную на публикацию: второй админ или запоздавшее нажатие
        # её не опубликует второй раз (23.10).
        if not db.claim_urgent(post_id):
            note = "⚠️ Эту срочную уже публикуют, опубликовали или сняли"
            await bot.answer_callback(cb_id, note)
            await _show_next_urgent(bot, chat_id, after_post=post, msg_mid=msg_mid, note=note)
            return
        from scheduler.delivery import publish_now
        try:
            await press.progress(bot, f"Публикую в {len(channels)} канал(ов)…")
            # Та же доставка, что у плана: сверка, повторы, итог в базе (#81).
            result = await publish_now(bot, post, [(ch['channel_id'], ch.get('signature')) for ch in channels],
                                       folder_id=post['folder_id'])
        except BaseException:
            db.resolve_urgent(post_id)          # не висеть в 'publishing' до перезапуска
            raise
        if result["already"]:
            db.resolve_urgent(post_id)
            note = "⚠️ Этот пост уже опубликован или публикуется - повторно не отправлен"
            await bot.answer_callback(cb_id, note)
            await _show_next_urgent(bot, chat_id, after_post=post, msg_mid=msg_mid, note=note)
            return
        if not (result["sent"] or result["retrying"]):
            log.error(f"[URGENT] пост {post_id} не опубликован ни в один канал - остаётся в очереди")
            db.release_urgent(post_id)
            note = "❌ Не удалось опубликовать, пост остался в очереди"
            await bot.answer_callback(cb_id, note)
            await _show_same_urgent(bot, chat_id, post_id, msg_mid=msg_mid, note=note)
            return
        db.set_urgent_status(post_id, 'published')
        dismissed = db.dismiss_duplicate_urgent(post_id)
        notice = f"✅ Опубликовано в {len(result['sent'])} канал(ов)"
        if result["retrying"]:
            notice += f", ещё {len(result['retrying'])} - повтор в ближайшие минуты"
        if result["failed"]:
            notice += f", не удалось: {len(result['failed'])}"
        if dismissed:
            notice += f", ещё {dismissed} дублей снято из очереди"
        await bot.answer_callback(cb_id, notice)
        # Итог - сразу: следующая срочная ниже ещё грузит своё медиа.
        await press.progress(bot, "Открываю следующую…", result=notice)
        await _show_next_urgent(bot, chat_id, after_post=post, msg_mid=msg_mid, note=notice)

    @dp.on_callback("urg_pub_cancel|")
    async def cb_urg_pub_cancel(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        post_id = int(payload.split("|")[1])
        msg_mid = update.message_id
        chat_id = update.chat_id or user_id
        await bot.answer_callback(cb_id, "Отменено")
        await _show_same_urgent(bot, chat_id, post_id, msg_mid=msg_mid)

    @dp.on_callback("urg_edit|")
    async def cb_urg_edit(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        post_id = int(payload.split("|")[1])
        msg_mid = update.message_id
        chat_id = update.chat_id or user_id

        post = db.get_post_by_id(post_id)
        if not post:
            await bot.answer_callback(cb_id, "Пост не найден")
            return

        set_state(user_id, UrgentStates.waiting_edit_text)

        prompt_text = render(post.get('text'), post.get('text_markup'), max_visible=3500)
        prompt_kb = [[
            btn_callback("Отмена", f"urg_edit_cancel|{post_id}")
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
                log.warning(f"cb_urg_edit: edit_message не удался (mid={msg_mid}): {e}")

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
                log.error(f"cb_urg_edit: send_message fallback не удался: {e}")

        user_editing_urgent_id[user_id] = {
            'post_id': post_id,
            'prompt_mid': final_prompt_mid,
        }
        await bot.answer_callback(cb_id)

    @dp.on_callback("urg_edit_cancel|")
    async def cb_urg_edit_cancel(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        post_id = int(payload.split("|")[1])
        clear_state(user_id)
        user_editing_urgent_id.pop(user_id, None)
        msg_mid = update.message_id
        chat_id = update.chat_id or user_id
        await bot.answer_callback(cb_id, "Отменено")
        await _show_same_urgent(bot, chat_id, post_id, msg_mid=msg_mid)

    @dp.on_message(None)
    async def fsm_urg_edit_text(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, UrgentStates.waiting_edit_text):
            return

        text, markup = admin_text(update)
        chat_id = update.chat_id or user_id

        data       = user_editing_urgent_id.pop(user_id, {})
        post_id    = data.get('post_id')
        prompt_mid = data.get('prompt_mid')

        clear_state(user_id)

        if not post_id or not text:
            return True

        try:
            db.update_post_text(post_id, text, dump_markup(markup))
        except Exception as e:
            log.error(f"[URGENT_FSM] Ошибка UPDATE: {e}")
            return True

        if prompt_mid:
            try: await bot.delete_message(prompt_mid)
            except Exception: pass

        await _show_same_urgent(bot, chat_id, post_id)
        return True

    @dp.on_callback("urg_close")
    async def cb_urg_close(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        await show_main(bot, update, user_id)
        await bot.answer_callback(cb_id)
