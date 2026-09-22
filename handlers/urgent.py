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
from max_api import MaxDispatcher, btn_callback, inline_keyboard
from handlers._kb import is_admin, extract_mid, build_list_kb, show_main
from database import Database
from state import set_state, clear_state, in_state, UrgentStates, user_editing_urgent_id
from utils.delete_utils import delete_message_later

log = logging.getLogger(__name__)
db = Database()

_DEFAULT_URGENT_WORDS = [
    "дтп", "авария", "пожар", "чс", "срочно", "экстренно",
    "взрыв", "эвакуация", "погиб", "задержан", "обрушение",
    "затопление", "стрельба", "взрывчатка", "теракт",
]


_urgent_processing: set = set()
# Пока user_id внутри этого множества -- игнорируем повторные клики по Срочным
# (навигация и публикация), чтобы двойной тап не гонял индекс вхолостую и не
# слал пост в каналы дважды. Снимается в finally, не залипает при исключении.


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


async def _render_urgent(bot, chat_id: int, post: dict, msg_mid: str = None):
    """Отрисовывает переданный пост (или 'очередь пуста', если post falsy).
    Какой именно пост показать -- решает вызывающий код, эта функция только рендерит."""
    if not post:
        text = "Нет новых срочных новостей."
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
    text_preview = (post.get('text') or '')[:900]
    urgent_word  = post.get('urgent_word', '')
    total = db.get_urgent_count()

    nav_text = (
        f"<b>СРОЧНАЯ</b> — {city}\n\n"
        f"{text_preview}"
        f"{'...' if len(post.get('text') or '') > 900 else ''}\n\n"
        f"Ключевое слово: <b>{urgent_word}</b>\n"
        f"Всего в очереди: {total}"
    )

    kb_att = inline_keyboard(_urgent_kb(post['id']))

    from utils.post_sender import get_media_urls, _upload_all
    media_urls = get_media_urls(post) or []
    attachments = []
    if media_urls:
        try:
            uploaded = await _upload_all(bot, media_urls)
            attachments.extend(uploaded)
        except Exception as e:
            log.warning(f"[URGENT] Медиа: {e}")
    attachments.append(kb_att)

    if msg_mid:
        try:
            await bot.edit_message(msg_mid, nav_text, attachments=attachments, format="html")
        except Exception as e:
            log.warning(f"[URGENT] edit_message не удался (mid={msg_mid}), пробую без медиа: {type(e).__name__}: {e}")
            try:
                await bot.edit_message(msg_mid, nav_text, attachments=[kb_att], format="html")
            except Exception as e2:
                log.error(f"[URGENT] fallback тоже не удался, экран не обновился: {type(e2).__name__}: {e2}")
    else:
        await bot.send_message(chat_id=chat_id, text=nav_text, attachments=attachments, format="html")


async def _show_next_urgent(bot, chat_id: int, after_post: dict = None, msg_mid: str = None):
    """Показывает следующий пост в очереди. Без after_post -- самый новый
    (точка входа в раздел). С after_post -- первый строго старше него по
    (parsed_at, id) -- keyset-навигация, не зависит от того, сколько новых
    срочных прилетело между вызовами."""
    if after_post is None:
        post = db.get_next_urgent_post()
    else:
        post = db.get_next_urgent_post(after_post.get('parsed_at'), after_post['id'])
    await _render_urgent(bot, chat_id, post, msg_mid=msg_mid)


async def _show_same_urgent(bot, chat_id: int, post_id: int, msg_mid: str = None):
    """Показывает конкретный пост по id (не 'следующий', а именно этот) --
    используется после отмены/сохранения правки, где нужно вернуться туда же,
    откуда пришли, а не двигаться по очереди дальше."""
    post = db.get_post_by_id(post_id)
    await _render_urgent(bot, chat_id, post, msg_mid=msg_mid)


def register(dp: MaxDispatcher) -> None:

    @dp.on_message("/urgent")
    async def cmd_urgent(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        chat_id = bot.extract_chat_id(update) or user_id
        cmd_mid = bot.extract_message_id(update)
        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass
        _ensure_defaults()
        count = db.get_urgent_count()
        if count == 0:
            resp = await bot.send_message(chat_id=chat_id, text="Нет новых срочных новостей.")
            mid = extract_mid(resp)
            if mid: delete_message_later(bot, mid, delay=10)
            return
        await _show_next_urgent(bot, chat_id)

    @dp.on_callback("urg_next|")
    async def cb_urg_next(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        if user_id in _urgent_processing:
            log.warning(f"[ANTIFLOOD] urg_next заблокирован повторный клик: user_id={user_id}")
            await bot.answer_callback(cb_id, "Секунду, ещё обрабатываю предыдущее...", notification=True)
            return
        payload = bot.extract_callback_data(update) or ""
        post_id = int(payload.split("|")[1])
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        _urgent_processing.add(user_id)
        try:
            current = db.get_post_by_id(post_id)
            if current:
                db.set_urgent_status(post_id, 'skipped')
                db.dismiss_duplicate_urgent(post_id)
                # 01.09: то же решение человека, что и "Заменить" в автопилоте -
                # отклонённый вручную текст не должен прийти повторно от другого
                # источника. ИИ-отказы (внутри notify_urgent_post) не трогаем -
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
        finally:
            _urgent_processing.discard(user_id)

    @dp.on_callback("urg_pub|")
    async def cb_urg_pub(update: dict, bot) -> None:
        """Показывает подтверждение перед публикацией -- саму отправку не делает."""
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        post_id = int(payload.split("|")[1])
        msg_mid = bot.extract_message_id(update)

        post = db.get_post_by_id(post_id)
        if not post:
            await bot.answer_callback(cb_id, "Пост не найден", notification=True)
            return

        channels = db.get_publish_channels_by_folder(post['folder_id'])
        if not channels:
            await bot.answer_callback(cb_id, "Нет каналов для публикации", notification=True)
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
    async def cb_urg_pub_confirm(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        if user_id in _urgent_processing:
            log.warning(f"[ANTIFLOOD] urg_pub_confirm заблокирован повторный клик: user_id={user_id}")
            await bot.answer_callback(cb_id, "Секунду, публикация уже идёт...", notification=True)
            return
        payload = bot.extract_callback_data(update) or ""
        post_id = int(payload.split("|")[1])
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        post = db.get_post_by_id(post_id)
        if not post:
            await bot.answer_callback(cb_id, "Пост не найден", notification=True)
            return

        channels = db.get_publish_channels_by_folder(post['folder_id'])
        if not channels:
            await bot.answer_callback(cb_id, "Нет каналов для публикации", notification=True)
            return

        _urgent_processing.add(user_id)
        try:
            from utils.post_sender import send_post
            success = 0
            for ch in channels:
                try:
                    ok = await send_post(bot, int(ch['channel_id']), post, signature=ch.get('signature'))
                    if ok:
                        success += 1
                        db.mark_as_posted(post_id)
                        db.add_to_history(post_id, ch['channel_id'])
                except Exception as e:
                    log.error(f"[URGENT] Ошибка публикации: {e}")

            db.set_urgent_status(post_id, 'published')
            dismissed = db.dismiss_duplicate_urgent(post_id)
            notice = f"Опубликовано в {success} канал(ов)"
            if dismissed:
                notice += f", ещё {dismissed} дублей снято из очереди"
            await bot.answer_callback(cb_id, notice)
            await _show_next_urgent(bot, chat_id, after_post=post, msg_mid=msg_mid)
        finally:
            _urgent_processing.discard(user_id)

    @dp.on_callback("urg_pub_cancel|")
    async def cb_urg_pub_cancel(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        post_id = int(payload.split("|")[1])
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id
        await bot.answer_callback(cb_id, "Отменено")
        await _show_same_urgent(bot, chat_id, post_id, msg_mid=msg_mid)

    @dp.on_callback("urg_edit|")
    async def cb_urg_edit(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        post_id = int(payload.split("|")[1])
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        post = db.get_post_by_id(post_id)
        if not post:
            await bot.answer_callback(cb_id, "Пост не найден", notification=True)
            return

        set_state(user_id, UrgentStates.waiting_edit_text)

        prompt_text = f"{(post.get('text') or '')[:3500]}"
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
                final_prompt_mid = extract_mid(resp)
            except Exception as e:
                log.error(f"cb_urg_edit: send_message fallback не удался: {e}")

        user_editing_urgent_id[user_id] = {
            'post_id': post_id,
            'prompt_mid': final_prompt_mid,
        }
        await bot.answer_callback(cb_id)

    @dp.on_callback("urg_edit_cancel|")
    async def cb_urg_edit_cancel(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        post_id = int(payload.split("|")[1])
        clear_state(user_id)
        user_editing_urgent_id.pop(user_id, None)
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id
        await bot.answer_callback(cb_id, "Отменено")
        await _show_same_urgent(bot, chat_id, post_id, msg_mid=msg_mid)

    @dp.on_message(None)
    async def fsm_urg_edit_text(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, UrgentStates.waiting_edit_text):
            return

        text    = (bot.extract_text(update) or "").strip()
        chat_id = bot.extract_chat_id(update) or user_id
        cmd_mid = bot.extract_message_id(update)

        data       = user_editing_urgent_id.pop(user_id, {})
        post_id    = data.get('post_id')
        prompt_mid = data.get('prompt_mid')

        clear_state(user_id)

        if not post_id or not text:
            return True

        try:
            conn = db.get_conn()
            conn.execute("UPDATE posts SET text = ? WHERE id = ?", (text, post_id))
            conn.commit()
            conn.close()
        except Exception as e:
            log.error(f"[URGENT_FSM] Ошибка UPDATE: {e}")
            return True

        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        if prompt_mid:
            try: await bot.delete_message(prompt_mid)
            except Exception: pass

        await _show_same_urgent(bot, chat_id, post_id)
        return True

    @dp.on_callback("urg_close")
    async def cb_urg_close(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        await show_main(bot, update, user_id)
        await bot.answer_callback(cb_id)
