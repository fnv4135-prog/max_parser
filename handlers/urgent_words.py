# handlers/urgent_words.py
"""
Экран «Срочные слова» (#81, срочные 1.1, решения владельца 05-06.11):
«Срочные» - «Настройки» - «Срочные слова». Правило поиска -
utils/urgent_words.py, список - таблица urgent_words (database.py).

  Срочные слова - один список на все города, правят все админы. Список
                  текстом, кнопки «- слово» по две в ряд, «Добавить»,
                  «Исключения», «Закрыть», «Назад» (в «Настройки»).
  Исключения    - фразы, которые отменяют срочность: вырезаются из текста до
                  поиска слов. Устроен так же, «Назад» - к словам.

«Добавить» - сообщение со словами через запятую или с новой строки, фразы из
нескольких слов можно. Перед сохранением - замер за MEASURE_DAYS дней по
постам городов, где срочные включены: сколько постов слово нашло бы и
сколько из них одобрил ИИ, три примера; у исключения - сколько срочных оно
убрало бы. Замер идёт в отдельном потоке; дольше MEASURE_SECONDS - экран
сохранения без него. Сохраняет только «Сохранить».

Новое слово действует на новые посты; убранное не трогает срочные, уже
стоящие на экране. Каждая правка - строка [URGENT_WORDS] в логе (кто и что),
на экран журнал не выводится (06.11).
"""
import asyncio
import logging
import re
import secrets

from database import db
from handlers._kb import grid, is_admin, set_screen
from max_api import Markup, MaxDispatcher, Update, btn_callback, inline_keyboard, message_id_of
from state import UrgentStates, clear_state, in_state, set_state, user_urgent_words_input, user_urgent_words_pending
from utils import urgent_words as rule
from utils.urgent_words import KIND_EXCLUDE, KIND_WORD

log = logging.getLogger(__name__)

MEASURE_DAYS = 7
MEASURE_SECONDS = 2.0
EXAMPLES = 3
EXAMPLE_CHARS = 80
WORDS_PER_MESSAGE = 20
LIST_CHARS = 3000                 # текст экрана в MAX - до 4000 знаков
BUTTON_CHARS = 20
_SPLIT = re.compile(r"[,;\n]+")
_CODE = {KIND_WORD: "w", KIND_EXCLUDE: "x"}
_KIND = {code: kind for kind, code in _CODE.items()}

EXCLUDE_HELP = ("Фразы, из-за которых пост не считается срочным, даже если в нём есть срочное слово. "
                "Пример: «пожарные учения» - пост про учения не попадёт в срочные из-за слова «пожар».")


# --- экраны -----------------------------------------------------------------------

def _list_screen(kind: str, note: str = None) -> tuple:
    words = db.get_urgent_words(kind)
    if kind == KIND_WORD:
        title, empty = "Срочные слова", "Список пуст: новые посты срочными не становятся."
        intro = "Пост срочный, если с одного из слов начинается слово текста. Один список на все города."
    else:
        title, empty, intro = "Исключения", "Список пуст.", EXCLUDE_HELP
    shown, size = [], 0
    for w in words:
        size += len(w) + 3
        if size > LIST_CHARS:
            break
        shown.append(f"• {w}")
    body = "\n".join(shown) or empty
    if len(shown) < len(words):
        body += f"\n… и ещё {len(words) - len(shown)} - все на кнопках ниже"
    text = Markup("<b>{}</b> ({})\n\n{}\n\n{}").format(title, len(words), intro, body)
    if note:
        text = Markup("{}\n\n").format(note) + text
    code = _CODE[kind]
    buttons = [btn_callback(f"- {w if len(w) <= BUTTON_CHARS else w[:BUTTON_CHARS - 1] + '…'}",
                            f"urg_wdel|{code}|{w}") for w in words]
    rows = grid(buttons, footer_rows=2, columns=2)        # больше 56 слов - больше столбцов (лимит MAX - 30 рядов)
    if kind == KIND_WORD:
        rows.append([btn_callback("Добавить", "urg_wadd|w"), btn_callback("Исключения", "urg_excl")])
        rows.append([btn_callback("Закрыть", "urg_close"), btn_callback("Назад", "urg_settings")])
    else:
        rows.append([btn_callback("Добавить", "urg_wadd|x")])
        rows.append([btn_callback("Закрыть", "urg_close"), btn_callback("Назад", "urg_words")])
    return text, rows


def _parse(raw: str, kind: str) -> tuple:
    """(что пойдёт в базу, строки про то, что не пойдёт)."""
    current = set(db.get_urgent_words(kind))
    pieces = [p.strip() for p in _SPLIT.split(raw or "") if p.strip()]
    take, refused = [], []
    for piece in pieces[:WORDS_PER_MESSAGE]:
        word = rule.normalize(piece)
        if word in take:
            continue
        why = rule.problem(word) or ("уже есть" if word in current else None)
        (refused.append(f"✗ {word or piece} - {why}") if why else take.append(word))
    if len(pieces) > WORDS_PER_MESSAGE:
        refused.append(f"✗ ещё {len(pieces) - WORDS_PER_MESSAGE} не разобрано: не больше "
                       f"{WORDS_PER_MESSAGE} за раз")
    return take, refused


def _example(text: str) -> str:
    line = " ".join((text or "").split())
    return line if len(line) <= EXAMPLE_CHARS else line[:EXAMPLE_CHARS - 1] + "…"


def _measure(take: list, kind: str, words: list, excludes: list) -> dict:
    """Замер за MEASURE_DAYS дней по постам городов, где срочные включены.
    Слово: {слово: (нашло бы постов, из них одобрил ИИ, примеры)}.
    Исключение: {фраза: (срочных убрало бы, из них одобрил ИИ, примеры)}.
    Идёт в отдельном потоке: неделя постов - десятки тысяч текстов."""
    result = {w: [0, 0, []] for w in take}
    for post in db.urgent_posts_for_measure(MEASURE_DAYS):
        if kind == KIND_WORD:
            found = rule.hits(post['text'], take, excludes)
        elif rule.match(post['text'], words, excludes):
            found = [p for p in take if not rule.match(post['text'], words, [*excludes, p])]
        else:
            found = []
        for word in found:
            counts = result[word]
            counts[0] += 1
            counts[1] += post['approved']
            if len(counts[2]) < EXAMPLES:
                counts[2].append(_example(post['text']))
    return {w: tuple(c) for w, c in result.items()}


async def _preview(user_id: int, kind: str, raw: str) -> tuple:
    """Разбор присланного и замер: что изменится; сохраняет только «Сохранить»."""
    back = [[btn_callback("Назад", "urg_words" if kind == KIND_WORD else "urg_excl"), btn_callback("Главное меню", "back_to_main_menu")]]
    take, refused = _parse(raw, kind)
    head = Markup("<b>Добавить: {}</b>\n\n").format("срочные слова" if kind == KIND_WORD else "исключения")
    if not take:
        return head + "Нечего сохранять:\n" + "\n".join(refused), back
    lines = []
    try:
        measured = await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(
            None, _measure, take, kind, db.get_urgent_words(KIND_WORD), db.get_urgent_words(KIND_EXCLUDE)),
            MEASURE_SECONDS)
    except asyncio.TimeoutError:
        log.warning(f"[URGENT_WORDS] замер не успел за {MEASURE_SECONDS:.0f} с - экран без замера")
        measured = None
    for word in take:
        if measured is None:
            lines.append(f"✓ {word}")
            continue
        found, approved, examples = measured[word]
        if kind == KIND_WORD:
            line = f"✓ {word} - за {MEASURE_DAYS} дн. нашло бы постов: {found}, из них ИИ одобрил {approved}"
        else:
            line = f"✓ {word} - за {MEASURE_DAYS} дн. убрало бы из срочных постов: {found}"
        lines.append(line + "".join(f"\n   «{e}»" for e in examples))
    if measured is None:
        lines.append(f"Замер не успел за {MEASURE_SECONDS:.0f} с - сохранение без него.")
    token = secrets.token_hex(4)
    user_urgent_words_pending[user_id] = {"token": token, "kind": kind, "words": take}
    return head + "\n".join(lines + refused), [[btn_callback("Сохранить", f"urg_wsave|{token}")],
                                               [btn_callback("Отмена", f"urg_wcancel|{_CODE[kind]}")]]


def _reset(user_id: int) -> None:
    if in_state(user_id, UrgentStates.waiting_words):
        clear_state(user_id)
    user_urgent_words_input.pop(user_id, None)
    user_urgent_words_pending.pop(user_id, None)


def register(dp: MaxDispatcher) -> None:

    def _admin(update: Update):
        user_id = update.user_id
        return user_id if user_id and is_admin(user_id) else None

    async def _show(update: Update, bot, user_id: int, text, kb) -> None:
        chat_id = update.chat_id or user_id
        if update.message_id:
            try:
                await bot.edit_message(update.message_id, text, attachments=[inline_keyboard(kb)])
                return
            except Exception as e:
                log.warning(f"[URGENT_WORDS] экран не обновился (mid={update.message_id}): {type(e).__name__}: {e}")
        resp = await bot.send_message(chat_id=chat_id, text=text, attachments=[inline_keyboard(kb)])
        await set_screen(bot, user_id, message_id_of(resp))

    @dp.on_any_press
    def leave_words_input(update: Update) -> None:
        """Ушёл с экрана слов другой кнопкой - начатый ввод отменён: иначе
        следующее сообщение, о другом, стало бы срочными словами."""
        if update.user_id and not (update.callback_data or "").startswith(("urg_wsave|", "urg_wadd|")):
            _reset(update.user_id)

    @dp.on_callback("urg_words")
    async def cb_words(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await bot.answer_callback(update.callback_id)
        await _show(update, bot, user_id, *_list_screen(KIND_WORD))

    @dp.on_callback("urg_excl")
    async def cb_excludes(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        await bot.answer_callback(update.callback_id)
        await _show(update, bot, user_id, *_list_screen(KIND_EXCLUDE))

    @dp.on_callback("urg_wcancel|")
    async def cb_cancel(update: Update, bot) -> None:
        user_id = _admin(update)
        kind = _KIND.get((update.callback_data or "").split("|")[-1])
        if not user_id or not kind:
            return
        await bot.answer_callback(update.callback_id, "Отменено")
        await _show(update, bot, user_id, *_list_screen(kind))

    @dp.on_callback("urg_wdel|")
    async def cb_remove(update: Update, bot) -> None:
        """Убрать слово - сразу, как у стоп-слов: срочные на экране не трогает."""
        user_id = _admin(update)
        parts = (update.callback_data or "").split("|", 2)
        kind = _KIND.get(parts[1]) if len(parts) == 3 else None
        if not user_id or not kind:
            return
        word = parts[2]
        if db.remove_urgent_word(word, kind):
            log.info(f"[URGENT_WORDS] админ {user_id}: {'' if kind == KIND_WORD else 'исключение '}- «{word}»")
            note = f"✅ Убрано: {word}"
        else:
            note = f"⚠️ Уже нет в списке: {word}"
        await bot.answer_callback(update.callback_id, note)
        await _show(update, bot, user_id, *_list_screen(kind, note))

    @dp.on_callback("urg_wadd|")
    async def cb_add(update: Update, bot) -> None:
        user_id = _admin(update)
        kind = _KIND.get((update.callback_data or "").split("|")[-1])
        if not user_id or not kind:
            return
        set_state(user_id, UrgentStates.waiting_words)
        user_urgent_words_input[user_id] = {"kind": kind, "mid": update.message_id}
        what = "срочные слова" if kind == KIND_WORD else "фразы-исключения"
        await bot.answer_callback(update.callback_id)
        await _show(update, bot, user_id,
                    Markup("Пришлите {} - через запятую или каждое с новой строки. Фразы из нескольких "
                           "слов можно.\n\nПример: <code>{}</code>").format(
                        what, "пожар, мчс, режим ЧС" if kind == KIND_WORD else "пожарные учения, пожарная безопасность"),
                    [[btn_callback("Отмена", f"urg_wcancel|{_CODE[kind]}")]])

    @dp.on_message(None)
    async def fsm_words(update: Update, bot):
        user_id = _admin(update)
        if not user_id or not in_state(user_id, UrgentStates.waiting_words):
            return
        data = user_urgent_words_input.pop(user_id, {})
        clear_state(user_id)
        kind = data.get("kind")
        if kind not in _CODE:
            return True
        text, kb = await _preview(user_id, kind, update.text or "")
        mid = data.get("mid")
        if mid:
            try:
                await bot.edit_message(mid, text, attachments=[inline_keyboard(kb)])
                return True
            except Exception as e:
                log.warning(f"[URGENT_WORDS] экран замера не показан на месте (mid={mid}): {type(e).__name__}: {e}")
        resp = await bot.send_message(chat_id=update.chat_id or user_id, text=text, attachments=[inline_keyboard(kb)])
        await set_screen(bot, user_id, message_id_of(resp))
        return True

    @dp.on_callback("urg_wsave|")
    async def cb_save(update: Update, bot) -> None:
        user_id = _admin(update)
        if not user_id:
            return
        token = (update.callback_data or "").split("|")[-1]
        pending = user_urgent_words_pending.pop(user_id, None)
        if not pending or pending["token"] != token:
            await bot.answer_callback(update.callback_id, "Этот экран устарел - добавьте слова заново")
            await _show(update, bot, user_id, *_list_screen(KIND_WORD))
            return
        kind = pending["kind"]
        added = db.add_urgent_words(pending["words"], kind)
        for word in added:
            log.info(f"[URGENT_WORDS] админ {user_id}: {'' if kind == KIND_WORD else 'исключение '}+ «{word}»")
        note = f"✅ Добавлено: {', '.join(added)}" if added else "⚠️ Эти слова уже есть"
        await bot.answer_callback(update.callback_id, note)
        await _show(update, bot, user_id, *_list_screen(kind, note))
