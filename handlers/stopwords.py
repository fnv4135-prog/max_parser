# handlers/stopwords.py
import logging
from max_api import MaxDispatcher, btn_callback, inline_keyboard
from handlers._kb import is_admin, extract_mid, show_main
from database import Database
from state import set_state, clear_state, in_state, StopWordStates
from utils.delete_utils import delete_message_later

log = logging.getLogger(__name__)
db = Database()


def _sw_text(words: list) -> str:
    if not words:
        return "<b>Стоп-слова</b>\n\nСписок пуст."
    words_text = "\n".join(f"• {w}" for w in words)
    return f"<b>Стоп-слова</b> ({len(words)} шт.):\n\n{words_text}"


def _sw_kb(words: list) -> list:
    rows = []
    row = []
    for w in words:
        short = w[:20] + "..." if len(w) > 20 else w
        row.append(btn_callback(f"- {short}", f"sw_del|{w[:50]}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn_callback("Добавить", "sw_add")])
    rows.append([btn_callback("Закрыть", "sw_close")])
    return rows


def register(dp: MaxDispatcher) -> None:

    @dp.on_message("/stopwords")
    async def cmd_stopwords(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        chat_id = bot.extract_chat_id(update) or user_id
        cmd_mid = bot.extract_message_id(update)
        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass
        words = db.get_stop_words()
        await bot.send_message(
            chat_id=chat_id,
            text=_sw_text(words),
            attachments=[inline_keyboard(_sw_kb(words))],
            format="html",
        )

    @dp.on_callback("sw_add")
    async def cb_sw_add(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)
        set_state(user_id, StopWordStates.waiting_add)
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "Введите стоп-слово или фразу.\nМожно несколько через запятую:\n\n"
                    "<code>реклама, скидка, купить</code>",
                    attachments=[inline_keyboard([[btn_callback("Отмена", "sw_cancel_add")]])],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("sw_cancel_add")
    async def cb_sw_cancel_add(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)
        clear_state(user_id)
        words = db.get_stop_words()
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, _sw_text(words),
                    attachments=[inline_keyboard(_sw_kb(words))],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    @dp.on_callback("sw_del|")
    async def cb_sw_del(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        word    = payload.split("|", 1)[1] if "|" in payload else ""
        msg_mid = bot.extract_message_id(update)
        if db.remove_stop_word(word):
            await bot.answer_callback(cb_id, f"Удалено: {word}")
        else:
            await bot.answer_callback(cb_id, "Не найдено", notification=True)
            return
        words = db.get_stop_words()
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid, _sw_text(words),
                    attachments=[inline_keyboard(_sw_kb(words))],
                    format="html",
                )
            except Exception: pass

    @dp.on_callback("sw_close")
    async def cb_sw_close(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id = bot.extract_callback_id(update)
        clear_state(user_id)
        await show_main(bot, update, user_id)
        await bot.answer_callback(cb_id)

    @dp.on_message(None)
    async def fsm_sw_add(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        if not in_state(user_id, StopWordStates.waiting_add):
            return

        text    = (bot.extract_text(update) or "").strip()
        chat_id = bot.extract_chat_id(update) or user_id
        cmd_mid = bot.extract_message_id(update)

        clear_state(user_id)

        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        if not text:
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

        if parts:
            resp = await bot.send_message(chat_id=chat_id, text="\n".join(parts))
            mid = extract_mid(resp)
            if mid: delete_message_later(bot, mid, delay=4)

        return True
