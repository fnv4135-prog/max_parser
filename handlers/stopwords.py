# handlers/stopwords.py
import logging
from max_api import Markup, MaxDispatcher, Update, btn_callback, inline_keyboard
from handlers._kb import grid, is_admin, open_menu, show_main, with_note
from database import db
from state import set_state, clear_state, in_state, StopWordStates

log = logging.getLogger(__name__)
def _sw_text(words: list) -> Markup:
    if not words:
        return Markup("<b>Стоп-слова</b>\n\nСписок пуст.")
    words_text = "\n".join(f"• {w}" for w in words)
    return Markup("<b>Стоп-слова</b> ({} шт.):\n\n{}").format(len(words), words_text)


def _sw_kb(words: list) -> list:
    buttons = [btn_callback(f"- {w[:20] + '...' if len(w) > 20 else w}", f"sw_del|{w[:50]}") for w in words]
    rows = grid(buttons, footer_rows=2, columns=2)         # больше 56 слов - больше столбцов (лимит MAX - 30 рядов)
    rows.append([btn_callback("Добавить", "sw_add")])
    rows.append([btn_callback("Закрыть", "sw_close")])
    return rows


def register(dp: MaxDispatcher) -> None:

    @dp.on_message("/stopwords")
    async def cmd_stopwords(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        words = db.get_stop_words()
        await open_menu(bot, update, user_id, _sw_text(words), _sw_kb(words))

    @dp.on_callback("sw_add")
    async def cb_sw_add(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        msg_mid = update.message_id
        set_state(user_id, StopWordStates.waiting_add)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    Markup("Введите стоп-слово или фразу.\nМожно несколько через запятую:\n\n"
                    "<code>реклама, скидка, купить</code>"),
                    attachments=[inline_keyboard([[btn_callback("Отмена", "sw_cancel_add")]])],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("sw_cancel_add")
    async def cb_sw_cancel_add(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        msg_mid = update.message_id
        clear_state(user_id)
        words = db.get_stop_words()
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, _sw_text(words),
                    attachments=[inline_keyboard(_sw_kb(words))],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("sw_del|")
    async def cb_sw_del(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id   = update.callback_id
        payload = update.callback_data or ""
        word    = payload.split("|", 1)[1] if "|" in payload else ""
        msg_mid = update.message_id
        if db.remove_stop_word(word):
            await bot.answer_callback(cb_id, f"Удалено: {word}")
        else:
            await bot.answer_callback(cb_id, "Не найдено")
            return
        words = db.get_stop_words()
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, _sw_text(words),
                    attachments=[inline_keyboard(_sw_kb(words))],
                )
            except Exception: pass

    @dp.on_callback("sw_close")
    async def cb_sw_close(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        cb_id = update.callback_id
        clear_state(user_id)
        await show_main(bot, update, user_id)
        await bot.answer_callback(cb_id)

    @dp.on_message(None)
    async def fsm_sw_add(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id): return
        if not in_state(user_id, StopWordStates.waiting_add):
            return

        text    = (update.text or "").strip()

        clear_state(user_id)

        if not text:
            words = db.get_stop_words()
            await open_menu(bot, update, user_id, _sw_text(words), _sw_kb(words))
            return True

        items = [w.strip().lower() for w in text.replace('،', ',').split(',') if w.strip()]
        added, dupes = [], []
        for w in items:
            if db.add_stop_word(w):
                added.append(w)
            else:
                dupes.append(w)

        parts = []
        if added:
            parts.append(f"Добавлено: {', '.join(added)}")
        if dupes:
            parts.append(f"Уже есть: {', '.join(dupes)}")

        # Итог - на экране стоп-слов с обновлённым списком (07.11: раньше
        # строка пропадала через 4 с, а экран оставался приглашением ввода).
        words = db.get_stop_words()
        await open_menu(bot, update, user_id, with_note("\n".join(parts) or None, _sw_text(words)), _sw_kb(words))
        return True
