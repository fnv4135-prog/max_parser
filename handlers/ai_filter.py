# handlers/ai_filter.py
"""
Экраны ИИ-фильтра (#26): Города -> город -> «ИИ-фильтр». Меняет настройки
только владелец (OWNER_ID в .env), админы видят их без кнопок правки -
проверяет каждый обработчик сам, а не только скрытые кнопки.

  Город   - режим (выключен / реклама и регион / только реклама), регион,
            название для модели; «Слова региона».
  Регионы - выбор региона города; «Новый регион».
  Регион  - города, которые на него ссылаются, слова и исключения. Добавить
            или убрать: владелец присылает слова сообщением, бот показывает,
            где каждое слово сработало бы за MEASURE_DAYS дней (в своих
            городах и в чужих), и сохраняет только после «Сохранить».

После правки - пересмотр вердиктов (scheduler/ai_settings.py). Что меняется
и кем - журнал ai_settings_log.
"""
import asyncio
import functools
import logging
import re
import secrets

from database import AI_EXCLUDE, AI_MARKER, db
from handlers._kb import CITY_COLUMNS, grid, is_admin, is_owner, set_screen, short_city_name, with_note
from max_api import Markup, MaxDispatcher, Update, btn_callback, inline_keyboard, message_id_of
from state import AiFilterStates, clear_state, in_state, set_state, user_ai_input, user_ai_pending
from utils.filter_settings import (MODE_AD_ONLY, MODE_NAMES, MODE_OFF, MODE_REGION, MODES, normalize_phrase,
                                   normalize_word, phrase_problem, stems_in, text_words, word_problem)

log = logging.getLogger(__name__)
MEASURE_DAYS = 7
WORDS_PER_MESSAGE = 20         # больше - экран с замером не помещается в сообщение MAX
SCREEN_WORDS_CHARS = 2400      # список слов на экране региона; сообщение MAX - до 4000 знаков
OWNER_ONLY = "Менять настройки ИИ-фильтра может только владелец"
CHANGED = "Настройки изменились, пока экран был открыт - проверьте ещё раз"
NAME_MAX_CHARS = 80           # название города или региона для модели
KIND_NAMES = {AI_MARKER: "слова региона", AI_EXCLUDE: "исключения"}
_SPLIT = re.compile(r"[,;\n]+")


def _folder_name(folder_id: int) -> str:
    folder = db.get_folder_by_id(folder_id)
    return folder['name'] if folder else f"Город #{folder_id}"


async def _show(bot, chat_id: int, msg_mid, text, kb, user_id: int | None = None) -> None:
    """Экран настроек правкой msg_mid; не вышло или его нет - новым сообщением,
    оно становится рабочим экраном админа user_id (1.1)."""
    if msg_mid:
        try:
            await bot.edit_message(msg_mid, text, attachments=[inline_keyboard(kb)])
            return
        except Exception as e:
            log.warning(f"[AI_SETTINGS] экран не обновился (mid={msg_mid}), шлю новым: {type(e).__name__}: {e}")
    resp = await bot.send_message(chat_id=chat_id, text=text, attachments=[inline_keyboard(kb)])
    if user_id:
        await set_screen(bot, user_id, message_id_of(resp))


# --- город ---------------------------------------------------------------------------

def _city_screen(folder_id: int, user_id: int, note: str = None) -> tuple:
    city = db.ai_city(folder_id)
    region = db.ai_region(city['region_id']) if city['region_id'] else None
    lines = [f"Режим: {MODE_NAMES[city['mode']]}"]
    if city['mode'] != MODE_AD_ONLY:
        lines.append(f"Регион: {region['name']} (слов: {len(region['markers'])})" if region else "Регион: не выбран")
        lines.append(f"Название для модели: {city['city'] or 'не задано'}")
    if not is_owner(user_id):
        lines.append(f"\n{OWNER_ONLY}.")
    text = with_note(note, Markup("<b>ИИ-фильтр — {}</b>\n\n{}").format(_folder_name(folder_id), "\n".join(lines)))
    kb = []
    if is_owner(user_id):
        kb.append([btn_callback(f"Режим: {MODE_NAMES[city['mode']]}", f"aif|modes|{folder_id}")])
        if city['mode'] != MODE_AD_ONLY:
            kb.append([btn_callback(f"Регион: {region['name'] if region else 'выбрать'}", f"aif|regions|{folder_id}")])
            kb.append([btn_callback(f"Название: {city['city'] or 'задать'}", f"aif|cityname|{folder_id}")])
    if region:
        kb.append([btn_callback("Слова региона", f"aif|reg|{region['id']}|{folder_id}")])
    kb.append([btn_callback("Назад", f"city_{folder_id}"), btn_callback("Главное меню", "back_to_main_menu")])
    return text, kb


def _modes_kb(folder_id: int) -> list:
    current = db.ai_city(folder_id)['mode']
    rows = [[btn_callback(("● " if mode == current else "") + MODE_NAMES[mode][:1].upper() + MODE_NAMES[mode][1:],
                          f"aif|mode|{folder_id}|{mode}")] for mode in MODES]
    return rows + [[btn_callback("Назад", f"aif|city|{folder_id}"), btn_callback("Главное меню", "back_to_main_menu")]]


def _regions_kb(folder_id: int) -> list:
    buttons = [btn_callback(short_city_name(r['name']) if len(r['name']) > 24 else r['name'],
                            f"aif|setreg|{folder_id}|{r['id']}") for r in db.ai_regions()]
    footer = [[btn_callback("Новый регион", f"aif|newreg|{folder_id}")], [btn_callback("Назад", f"aif|city|{folder_id}"), btn_callback("Главное меню", "back_to_main_menu")]]
    return grid(buttons, len(footer), CITY_COLUMNS) + footer


def _regions_text(folder_id: int, note: str = None):
    return with_note(note, Markup("<b>ИИ-фильтр — {}</b>\n\nРегион города (что модель считает своим):").format(
        _folder_name(folder_id)))


def _new_region(user_id: int, folder_id: int, name: str) -> tuple:
    """Экран после ввода названия нового региона."""
    if not name or len(name) > NAME_MAX_CHARS:
        return _regions_text(folder_id, f"❌ Нужно непустое название до {NAME_MAX_CHARS} знаков"), _regions_kb(folder_id)
    try:
        region_id = db.add_ai_region(name, user_id)
    except ValueError as e:
        return _regions_text(folder_id, f"❌ {e}"), _regions_kb(folder_id)
    log.info(f"[AI_SETTINGS] владелец {user_id}: новый регион {region_id} {name!r}")
    return _region_screen(region_id, folder_id, user_id,
                          "✅ Регион создан. Добавьте слова, потом «Выбрать для города»")


# --- регион --------------------------------------------------------------------------

def _region_screen(region_id: int, folder_id: int, user_id: int, note: str = None) -> tuple:
    region = db.ai_region(region_id)
    if region is None:
        return with_note(note, "Регион не найден."), [[btn_callback("Назад", f"aif|city|{folder_id}"), btn_callback("Главное меню", "back_to_main_menu")]]
    cities = ", ".join(_folder_name(f) for f in region['folders']) or "ни для одного города"
    parts = [Markup("<b>Регион: {}</b>").format(region['name']),
             Markup("Действует для: {}").format(cities)]
    if region['note']:
        parts.append(Markup("<i>{}</i>").format(region['note']))
    parts.append(Markup("Слова ({}): {}").format(len(region['markers']), _clip(region['markers'], SCREEN_WORDS_CHARS)))
    parts.append(Markup("Исключения: {}").format(_clip(region['excludes'], SCREEN_WORDS_CHARS // 4)))
    text = with_note(note, Markup("\n\n").join(parts))
    kb = []
    if is_owner(user_id):
        kb += [[btn_callback("Добавить слова", f"aif|words|{region_id}|{folder_id}|{AI_MARKER}|add"),
                btn_callback("Убрать слова", f"aif|words|{region_id}|{folder_id}|{AI_MARKER}|del")],
               [btn_callback("Добавить исключения", f"aif|words|{region_id}|{folder_id}|{AI_EXCLUDE}|add"),
                btn_callback("Убрать исключения", f"aif|words|{region_id}|{folder_id}|{AI_EXCLUDE}|del")]]
        if folder_id not in region['folders']:
            kb.append([btn_callback("Выбрать для города", f"aif|setreg|{folder_id}|{region_id}")])
    kb.append([btn_callback("Назад", f"aif|city|{folder_id}"), btn_callback("Главное меню", "back_to_main_menu")])
    return text, kb


def _measure(words: list, region: dict, kind: str) -> dict:
    """Замер за MEASURE_DAYS дней по постам городов, где фильтр проверяет
    регион. Слово региона: {слово: (нашлось в своих городах, в чужих)}.
    Исключение: {фраза: (у скольких постов своих городов слово региона
    перестало бы находиться, 0)}. Идёт в отдельном потоке: неделя постов -
    десятки тысяч текстов, бот в это время работает."""
    own = set(region['folders'])
    posts = db.ai_posts_for_measure(MEASURE_DAYS)
    counts = {w: [0, 0] for w in words}
    if kind == AI_MARKER:
        stems = set(words)
        for post in posts:
            for word in stems_in(text_words(post['text'], region['excludes']), stems):
                counts[word][0 if post['folder_id'] in own else 1] += 1
    else:
        markers = set(region['markers'])
        for post in posts:
            if post['folder_id'] not in own or not stems_in(text_words(post['text'], region['excludes']), markers):
                continue
            for phrase in words:
                if not stems_in(text_words(post['text'], [*region['excludes'], phrase]), markers):
                    counts[phrase][0] += 1
    return {w: tuple(c) for w, c in counts.items()}


def _parse(raw: str, region: dict, kind: str, add: bool) -> tuple:
    """(что пойдёт в базу, строки про то, что не пойдёт)."""
    current = set(region['markers'] if kind == AI_MARKER else region['excludes'])
    normalize, problem = (normalize_word, word_problem) if kind == AI_MARKER else (normalize_phrase, phrase_problem)
    pieces = [p.strip() for p in _SPLIT.split(raw) if p.strip()]
    take, refused = [], []
    for piece in pieces[:WORDS_PER_MESSAGE]:
        word = normalize(piece)
        if word in take:
            continue
        why = (None if word in current else "такого нет") if not add else (
            problem(word) or ("уже есть" if word in current else None))
        (refused.append(f"✗ {word} - {why}") if why else take.append(word))
    if len(pieces) > WORDS_PER_MESSAGE:
        refused.append(f"✗ ещё {len(pieces) - WORDS_PER_MESSAGE} не разобрано: не больше "
                       f"{WORDS_PER_MESSAGE} за раз")
    return take, refused


async def _preview(user_id: int, region_id: int, folder_id: int, kind: str, add: bool, raw: str) -> tuple:
    """Разбор присланных слов и замер: что изменится; «Сохранить» - только по
    этому экрану."""
    region = db.ai_region(region_id)
    back = [[btn_callback("Назад", f"aif|reg|{region_id}|{folder_id}"), btn_callback("Главное меню", "back_to_main_menu")]]
    if region is None:
        return "Регион не найден.", back
    take, refused = _parse(raw, region, kind, add)
    lines = []
    if add and take:
        measured = await asyncio.get_running_loop().run_in_executor(None, _measure, take, region, kind)
        for word in take:
            mine, others = measured[word]
            if kind == AI_EXCLUDE:
                lines.append(f"✓ {word} - за {MEASURE_DAYS} дн. слово региона перестало бы находиться "
                             f"в {mine} постах своих городов")
                continue
            elsewhere = [r for r in db.ai_word_regions(word) if r != region_id]
            warn = " (осторожно: в чужих городах чаще, чем в своих)" if others > max(3, mine) else ""
            also = (f"; уже есть в регионе: {', '.join(db.ai_region(r)['name'] for r in elsewhere)}"
                    if elsewhere else "")
            lines.append(f"✓ {word} - за {MEASURE_DAYS} дн. нашлось бы в своих городах {mine}, "
                         f"в чужих {others}{warn}{also}")
    else:
        lines = [f"✓ {w}" for w in take]
    head = Markup("<b>{}: {} — {}</b>\n\n").format("Добавить" if add else "Убрать", KIND_NAMES[kind], region['name'])
    if not take:
        return head + "Нечего сохранять:\n" + "\n".join(refused), back
    token = secrets.token_hex(4)
    user_ai_pending[user_id] = {"token": token, "region_id": region_id, "folder_id": folder_id, "kind": kind,
                                "add": add, "words": take, "version": region['version']}
    return head + "\n".join(lines + refused), [[btn_callback("Сохранить", f"aif|save|{token}")],
                                               [btn_callback("Отмена", f"aif|reg|{region_id}|{folder_id}")]]


def _clip(words: list, limit: int) -> str:
    """Список слов, не длиннее limit знаков: дальше - «…ещё N»."""
    shown, size = [], 0
    for i, word in enumerate(words):
        if size + len(word) + 2 > limit:
            return ", ".join(shown) + f", …ещё {len(words) - i}"
        shown.append(word)
        size += len(word) + 2
    return ", ".join(shown) or "нет"


GONE_FOLDER = "Город не найден - возможно, его удалили."


async def _folder_gone(bot, chat_id: int, msg_mid) -> None:
    await _show(bot, chat_id, msg_mid, GONE_FOLDER, [[btn_callback("К городам", "back_to_cities_main"), btn_callback("Главное меню", "back_to_main_menu")]])


def _reset(user_id: int, keep_pending: bool = False) -> None:
    """Любая кнопка экранов фильтра отменяет начатый ввод: иначе следующее
    сообщение владельца ушло бы в старый ввод (слова - не тому региону)."""
    clear_state(user_id)
    user_ai_input.pop(user_id, None)
    if not keep_pending:
        user_ai_pending.pop(user_id, None)


_INPUT_STATES = (AiFilterStates.waiting_city, AiFilterStates.waiting_region, AiFilterStates.waiting_words)


def register(dp: MaxDispatcher) -> None:

    def _admin(update: Update):
        user_id = update.user_id
        return user_id if user_id and is_admin(user_id) else None

    @dp.on_any_press
    def leave_filter_screens(update: Update) -> None:
        """Ушёл с экранов фильтра другой кнопкой (меню, город) - начатый ввод и
        замер отменены: иначе следующее сообщение, о другом, переименовало бы
        город или стало бы словами региона. Чужое состояние (не ввод фильтра)
        не трогается."""
        user_id = update.user_id
        if not user_id or (update.callback_data or "").startswith("aif|"):
            return
        if any(in_state(user_id, s) for s in _INPUT_STATES):
            clear_state(user_id)
        user_ai_input.pop(user_id, None)
        user_ai_pending.pop(user_id, None)

    def screen(prefix: str, ids: str = "", *, owner: bool = True, keep_pending: bool = False):
        """Обработчик кнопки экрана фильтра. ids - что лежит в кнопке после
        префикса: f - id города, r - id региона, по порядку; остальные части
        кнопки - в extra. Общее для всех кнопок: только админ (правка - только
        владелец, проверяется здесь, а не скрытой кнопкой), кнопка разобрана
        (испорченная или старого формата - молча игнорируется), город и регион
        существуют, начатый ввод отменён."""
        def decorator(func):
            @dp.on_callback(prefix)
            async def handler(update: Update, bot) -> None:
                user_id = _admin(update)
                if not user_id:
                    return
                if owner and not is_owner(user_id):
                    await bot.answer_callback(update.callback_id, OWNER_ONLY)
                    return
                parts = (update.callback_data or "")[len(prefix):].split("|")
                try:
                    values = [int(parts[i]) for i in range(len(ids))]
                except (ValueError, IndexError):
                    log.warning(f"[AI_SETTINGS] кнопка не разобрана: {update.callback_data!r}")
                    await bot.answer_callback(update.callback_id)
                    return
                _reset(user_id, keep_pending)
                chat_id = update.chat_id or user_id
                named = dict(zip(ids, values))
                if "f" in named and db.get_folder_by_id(named["f"]) is None:
                    await bot.answer_callback(update.callback_id)
                    await _folder_gone(bot, chat_id, update.message_id)
                    return
                if "r" in named and db.ai_region(named["r"]) is None:
                    await _city(update, bot, user_id, named["f"], "❌ Регион не найден")
                    return
                await func(update, bot, user_id, *values, parts[len(ids):])
            return handler
        return decorator

    async def _city(update: Update, bot, user_id: int, folder_id: int, note: str = None) -> None:
        text, kb = _city_screen(folder_id, user_id, note)
        await bot.answer_callback(update.callback_id)
        await _show(bot, update.chat_id or user_id, update.message_id, text, kb, user_id=user_id)

    async def _screen(update: Update, bot, user_id: int, text, kb) -> None:
        await bot.answer_callback(update.callback_id)
        await _show(bot, update.chat_id or user_id, update.message_id, text, kb, user_id=user_id)

    @screen("aif|city|", "f", owner=False)
    async def cb_city(update: Update, bot, user_id: int, folder_id: int, extra: list) -> None:
        await _city(update, bot, user_id, folder_id)

    @screen("aif|modes|", "f")
    async def cb_modes(update: Update, bot, user_id: int, folder_id: int, extra: list) -> None:
        await _screen(update, bot, user_id,
                      Markup("<b>ИИ-фильтр — {}</b>\n\nРежим фильтра:").format(_folder_name(folder_id)),
                      _modes_kb(folder_id))

    @screen("aif|mode|", "f")
    async def cb_mode(update: Update, bot, user_id: int, folder_id: int, extra: list) -> None:
        mode = extra[0] if extra else ""
        if mode not in MODES:
            await bot.answer_callback(update.callback_id)
            return
        city = db.ai_city(folder_id)
        if mode == MODE_REGION and not (city['region_id'] and city['city']):
            await _city(update, bot, user_id, folder_id, "⚠️ Сначала выберите регион и название для модели")
            return
        autopilot = db.get_autopilot_settings(folder_id) or {}
        if mode == MODE_OFF and city['mode'] != MODE_OFF and autopilot.get('is_enabled') and extra[1:2] != ["yes"]:
            await _screen(update, bot, user_id,
                          "В городе включён автопилот: без фильтра его посты пойдут в канал без проверки "
                          "на рекламу и чужой регион. Выключить фильтр?",
                          [[btn_callback("Да, выключить", f"aif|mode|{folder_id}|{MODE_OFF}|yes")],
                           [btn_callback("Отмена", f"aif|city|{folder_id}")]])
            return
        await _apply_city(update, bot, user_id, folder_id, mode=mode)

    async def _apply_city(update: Update, bot, user_id: int, folder_id: int, **changes) -> None:
        from scheduler.ai_settings import after_city_change
        try:
            old, reset = db.set_ai_city(folder_id, user_id, **changes)
        except ValueError as e:         # CHECK базы: режим "регион" без региона или названия
            log.warning(f"[AI_SETTINGS] город {folder_id}: {changes} не сохранено: {e}")
            await _city(update, bot, user_id, folder_id, "❌ Не сохранено: нужен регион и название для модели")
            return
        after_city_change(folder_id, old, reset)
        log.info(f"[AI_SETTINGS] владелец {user_id}: город {folder_id} {changes}")
        note = "✅ Сохранено" + (f", на перепроверку: {reset} постов" if reset else "")
        await _city(update, bot, user_id, folder_id, note)

    @screen("aif|regions|", "f")
    async def cb_regions(update: Update, bot, user_id: int, folder_id: int, extra: list) -> None:
        await _screen(update, bot, user_id, _regions_text(folder_id), _regions_kb(folder_id))

    @screen("aif|setreg|", "fr")
    async def cb_setreg(update: Update, bot, user_id: int, folder_id: int, region_id: int, extra: list) -> None:
        await _apply_city(update, bot, user_id, folder_id, region_id=region_id)

    async def _ask(update: Update, bot, user_id: int, state: str, prompt: str, back: str, **data) -> None:
        set_state(user_id, state)
        user_ai_input[user_id] = {**data, "mid": update.message_id}
        await _screen(update, bot, user_id, prompt, [[btn_callback("Отмена", back)]])

    @screen("aif|cityname|", "f")
    async def cb_cityname(update: Update, bot, user_id: int, folder_id: int, extra: list) -> None:
        await _ask(update, bot, user_id, AiFilterStates.waiting_city,
                   "Пришлите название города для модели, как в новостях: «Ростов-на-Дону», «Великий Новгород».",
                   f"aif|city|{folder_id}", folder_id=folder_id)

    @screen("aif|newreg|", "f")
    async def cb_newreg(update: Update, bot, user_id: int, folder_id: int, extra: list) -> None:
        await _ask(update, bot, user_id, AiFilterStates.waiting_region,
                   "Пришлите название региона для модели: «Ростовская область», «Республика Коми».",
                   f"aif|regions|{folder_id}", folder_id=folder_id)

    @screen("aif|reg|", "rf", owner=False)
    async def cb_reg(update: Update, bot, user_id: int, region_id: int, folder_id: int, extra: list) -> None:
        await _screen(update, bot, user_id, *_region_screen(region_id, folder_id, user_id))

    @screen("aif|words|", "rf")
    async def cb_words(update: Update, bot, user_id: int, region_id: int, folder_id: int, extra: list) -> None:
        kind, add = (extra + ["", ""])[0], (extra + ["", ""])[1] == "add"
        if kind not in KIND_NAMES:
            await bot.answer_callback(update.callback_id)
            return
        what = "слова" if kind == AI_MARKER else "фразы-исключения"
        hint = ("Слово - начало названия без окончания: «суворовск» найдёт «Суворовский», «Суворовском». "
                if kind == AI_MARKER and add else "")
        await _ask(update, bot, user_id, AiFilterStates.waiting_words,
                   f"Пришлите {what} через запятую или с новой строки, чтобы {'добавить' if add else 'убрать'}. "
                   f"{hint}Перед сохранением покажу, что изменится.",
                   f"aif|reg|{region_id}|{folder_id}", region_id=region_id, folder_id=folder_id, kind=kind, add=add)

    @screen("aif|save|", keep_pending=True)
    async def cb_save(update: Update, bot, user_id: int, extra: list) -> None:
        pending = user_ai_pending.pop(user_id, None)
        if not pending or pending["token"] != extra[0]:
            await bot.answer_callback(update.callback_id, CHANGED)
            return
        region_id, folder_id = pending["region_id"], pending["folder_id"]
        # Пересчёт вердиктов - секунды на большом регионе: не в цикле событий.
        done = await asyncio.get_running_loop().run_in_executor(None, functools.partial(
            db.set_ai_region_words, region_id, pending["kind"], pending["words"], pending["add"], user_id,
            version=pending["version"]))
        if done is None:                # регион правили, пока был открыт замер
            await _screen(update, bot, user_id, *_region_screen(region_id, folder_id, user_id, f"⚠️ {CHANGED}"))
            return
        log.info(f"[AI_SETTINGS] владелец {user_id}: регион {region_id} "
                 f"{'+' if pending['add'] else '-'}{pending['kind']} {done['changed']}")
        effects = [f"снят отказ «чужой регион» с {done['lifted']}" if done["lifted"] else "",
                   f"отклонено {done['revoked']} (держались на убранном слове)" if done["revoked"] else "",
                   f"на перепроверку моделью {done['recheck']}" if done["recheck"] else ""]
        effects = [e for e in effects if e]
        note = f"✅ Сохранено: {len(done['changed'])}" + (f"; постов: {', '.join(effects)}" if effects else "")
        await _screen(update, bot, user_id, *_region_screen(region_id, folder_id, user_id, note))


    @dp.on_message(None)
    async def fsm_ai_text(update: Update, bot) -> None:
        user_id = _admin(update)
        state_now = next((s for s in _INPUT_STATES if user_id and in_state(user_id, s)), None)
        if state_now is None:
            return
        data = user_ai_input.pop(user_id, {})
        clear_state(user_id)
        if not is_owner(user_id) or not data:
            return True
        chat_id, folder_id = update.chat_id or user_id, data["folder_id"]
        if db.get_folder_by_id(folder_id) is None:
            await _folder_gone(bot, chat_id, data.get("mid"))
            return True
        text = " ".join((update.text or "").split())
        if state_now == AiFilterStates.waiting_words:
            body, kb = await _preview(user_id, data["region_id"], folder_id, data["kind"], data["add"],
                                      update.text or "")
        elif state_now == AiFilterStates.waiting_city:
            if not text or len(text) > NAME_MAX_CHARS:
                body, kb = _city_screen(folder_id, user_id, f"❌ Нужно непустое название до {NAME_MAX_CHARS} знаков")
            else:
                from scheduler.ai_settings import after_city_change
                old, reset = db.set_ai_city(folder_id, user_id, city=text)
                after_city_change(folder_id, old, reset)
                body, kb = _city_screen(folder_id, user_id, "✅ Сохранено" + (f", на перепроверку: {reset} постов"
                                                                              if reset else ""))
        else:
            # Новый регион к городу не привязывается: без слов он сразу сбросил бы
            # вердикты города, и модель отклоняла бы всё, где регион назван иначе.
            # Сначала слова, потом «Выбрать для города».
            body, kb = _new_region(user_id, folder_id, text)
        await _show(bot, chat_id, data.get("mid"), body, kb, user_id=user_id)
        return True
