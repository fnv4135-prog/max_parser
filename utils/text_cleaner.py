"""
utils/text_cleaner.py — очистка текста постов от чужих подписей.
"""

import re
from typing import List


# ---------------------------------------------------------------------------
# Паттерны
# ---------------------------------------------------------------------------

_RE_URL = re.compile(
    r'https?://\S+|t\.me/\S+|vk\.com/\S+|vk\.ru/\S+|vk\.cc/\S+|max\.ru/\S+|dzen\.ru/\S+'
    r'|\b\w[\w\-]*\.\s?(?:ru|com|net|org|info|рф)/\S*'
    r'|\b\w[\w\-]*\.\s?(?:ru|com|net|org|info|рф)\b',
    re.IGNORECASE
)

# Markdown-ссылки [текст](url) и [текст|url]
_RE_MD_LINK_PAREN  = re.compile(r'\[([^\]]+)\]\([^)]+\)')
_RE_MD_LINK_PIPE   = re.compile(r'\[([^\]]+)\|[^\]]+\]')

_SIGNATURE_PHRASES = [
    r'источник\s*:',
    r'мы в макс', r'мы в max',
    r'мы в мах',
    r'канал\w*\s+в\s+(?:max|мах|макс)\b',  # каналы/канале/канала в max/мах/макс
    r'читайте новости.{0,30}в max',
    r'читайте новости.{0,30}в мах',
    r'читайте новости.{0,30}в макс',
    r'новости.{0,20}с мест событий в',
    r'следите за новостями в max',
    r'следите за новостями в мах',
    r'вся правда о жизни в',
    r'если тг плохо грузит',
    r'если telegram плохо грузит',
    r'заходи в max',
    r'заходи в мах',
    r'для любителей экстрима.{0,30}мах',
    r'для любителей экстрима.{0,30}max',
    r'платим за эксклюзив',
    r'подписаться', r'подписывайтесь', r'подпишись',
    r'поделиться новостью',
    r'читать далее', r'читать полностью',
    r'наш канал', r'наш сайт', r'главный канал', r'без цензуры',
    r'наш max', r'наш мах', r'наш макс',
    r'присоединяйтесь', r'переходите',
    # --- новые ---
    r'к посту прикреплено видео',
    r'больше публикаций в нашем',
    r'все новости можно отследить в канале',
    r'подпишись,?\s+чтобы не пропустить',
    r'оперативн\w+\s+канал\w*\s+для\s+отслеживания',  # ед./мн. число
    r'радар\s*\d*\s*регион',
    r'мониторинг угроз',
    r'вс[её]\s+о\s+происшествиях',
    r'подписаться на канал',
    r'наши каналы есть в',
    r'дорогие подписчики',
    r'напоминаем,?\s+что наши',
    # --- 05.10, #53: строки, повторяющиеся в постах одного источника ---
    r'подпишитесь',                                  # «Подпишитесь на club…» (не «подпишите договор»)
    r'публикуем в нашем (?:max|макс)',               # «Больше ЖЕСТИ публикуем в нашем MAX»
    r'дублируем в (?:max|макс)',                     # «Всё дублируем в MAX — канал …»
    r'вс[её] посты уже в (?:max|макс)',
    r'пишите в (?:max|макс)',
    r'телеграм не грузится',
    r'вс[её] новости тут',
    r'присылайте свои фото',
    r'в наш (?:чат-?)?бот\b',                         # не «в наш ботанический сад»
    r'бот-предложк',
    r'ещ[её] больше вакансий',
    r'в посте есть вложения',
    r'будь в курсе \|',                              # «[Будь в курсе | Ярославль»
    r'есть что рассказать или показать',             # Вологда: «…городу, пишите - в тг или в…»
    r'^\W*видео в комментариях\W*$',                 # видео осталось в ВК, в MAX его нет
    # --- 06.10, #79: самореклама, которую раньше ловили слова "розыгрыш"/"выиграйте"
    r'в нашем (?:max|макс)\b',                       # "Розыгрыш в нашем МАКС", "Смотрите в нашем MAX"
]


# Подписи пишут вперемешку латиницей и кириллицей: «MAX», «мах», «Mах». Перед
# сравнением с фразами строка приводится к одному виду: нижний регистр, ё -> е,
# латинские буквы, похожие на русские, -> русские (max -> мах). Текст поста при
# этом не меняется. Фразы приводятся тем же способом при сборке, поэтому
# «max» в списке выше означает и «max», и «мах», и любую их смесь.
_LATIN_LOOKALIKES = str.maketrans('aceopxykmhtb', 'асеорхукмнтв')


def _fold(text: str) -> str:
    return text.lower().replace('ё', 'е').translate(_LATIN_LOOKALIKES)


def _fold_pattern(pattern: str) -> str:
    """Приводит фразу так же, как _fold, не трогая экранирование (\\b, \\s, \\W)."""
    return re.sub(r'(?<!\\)[A-Za-zА-ЯЁё]', lambda m: _fold(m.group()), pattern)


def _compile_folded(phrases: List[str]) -> 're.Pattern[str]':
    return re.compile('|'.join(_fold_pattern(p) for p in phrases))


_RE_SIGNATURE = _compile_folded(_SIGNATURE_PHRASES)

# Фразы, по которым строка - реклама, где бы она ни стояла. Только то, что в
# новостях почти не встречается, и только с начала слова (\b).
#
# 06.10 (#79, часть 1): раньше здесь были и общие слова - акция, купить,
# звоните, конкурс, приз, розыгрыш, запись на, на N месяцев, без процентов,
# продам, сдам, скидка, платёж по ипотеке. Замер на сыром тексте 2541 поста:
# из 123 вырезанных ими строк ~100 были новостями ("Реакция горожан...",
# "фракция", "победитель конкурса педагогов", "позвоните, если нашли
# бельчонка", "мошенники используют запись на приём"). Эти слова больше
# строку не режут. Рекламный пост целиком отсеивает ИИ-фильтр; рекламный
# хвост поста по-прежнему ловят ссылки, телефоны, стрелки и подписи.
_AD_PHRASES = [
    r'промокод',
    r'бесплатный замер', r'расч[её]т стоимости',
    r'рассрочк[аи]',
    r'первоначальный взнос',
    r'жд[её]м вас за покупками',
    r'гарантия лучшей цены',
    r'скидки до \d+',
    r'оставьте заявку',
    r'нашли .{0,30} дешевле',
    r'сделаем предложение',
    r'гарантия на .{0,20} устройств',
]
_RE_AD = _compile_folded([r'\b' + p for p in _AD_PHRASES])

_RE_PHONE = re.compile(r'[\+7|8][\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}')
_RE_HASHTAG_LINE = re.compile(r'^(\s*#\w+\s*)+$')

# Упоминание источника (@username) — самопиар вида "@news161ru пообщался с..."
_RE_MENTION = re.compile(r'@\w+')

# Строка заканчивается стрелкой/каналом — «Вам на А🔽», «Жми 👇» и т.п.
# За стрелкой может стоять невидимый модификатор оттенка кожи (👇🏻 = 👇 + 🏻)
# или вариационный селектор (☝️ = ☝ + U+FE0F); без них «👇🏻👇🏻👇🏻» не ловилось (05.10).
_RE_ARROW_TAIL = re.compile(r'(?:[🔽🔼👇👆➡⬇⬆▼▲☝][\U0001F3FB-\U0001F3FF\uFE0F]*)+\s*$')

# Внутренний адрес ВКонтакте: id2277318, club131652206, public123. По нему
# находится автор или группа, это та же ссылка на чужой канал. Вырезается
# только сам адрес, соседние слова остаются (05.10, #53).
_RE_VK_ADDRESS = re.compile(r'\b(?:id|club|public)\d+\b')

# После вырезания адреса от строки остались одни символы или одно слово с
# двоеточием («📸», «Фото:») — такая строка больше ничего не говорит.
_RE_EMPTY_REMAINDER = re.compile(r'^\W*(?:\w+\s*:)?\W*$')

# Последняя строка поста «источник СВЕТ💡Сургут ХМАО»: репостер называет чужой
# канал. Только последняя строка и только короткая: «Источник в полиции
# сообщил…» посреди новости остаётся, законченная фраза с точкой в конце тоже,
# «Источники …» тоже (05.10, #53). «Источник: …» с двоеточием режет
# _SIGNATURE_PHRASES в любом месте, как и раньше.
_RE_SOURCE_CREDIT = re.compile(r'^\W*источник\s')
SOURCE_CREDIT_MAX_CHARS = 60

# Защитные паттерны
_RE_PHOTO_CREDIT = re.compile(r'^📸')
_RE_LOCATION     = re.compile(r'^📍')

# Строка — разделитель «—» или «–» отдельно (после удаления подписей)
_RE_DASH_ONLY = re.compile(r'^\s*[—–-]{1,3}\s*$')

# Строка содержит только ссылку + источник-разделитель (Вести-Кузбасс | Новости | url)
_RE_SOURCE_LINE = re.compile(
    r'^[^a-zA-Zа-яА-Я0-9]*'           # необязательный мусор в начале
    r'[\w\s\-«»"\']+\|[\w\s\-|]+\|?\s*'  # "Источник | Раздел |"
    r'\S+\.(?:ru|com|net|org|info|рф)'  # домен в конце
    r'\s*$',
    re.IGNORECASE
)


def _is_source_credit(line: str) -> bool:
    s = line.strip()
    return (len(s) <= SOURCE_CREDIT_MAX_CHARS
            and not s.endswith(('.', '!', '?', '…'))         # законченная фраза — это новость
            and bool(_RE_SOURCE_CREDIT.match(_fold(s))))


def _is_protected(line: str) -> bool:
    s = line.strip()
    return bool(_RE_PHOTO_CREDIT.match(s) or _RE_LOCATION.match(s))


def _line_has_url(line: str) -> bool:
    return bool(_RE_URL.search(line) or _RE_MD_LINK_PAREN.search(line) or _RE_MD_LINK_PIPE.search(line))


def _line_word_count(line: str) -> int:
    """Количество слов в строке после удаления ссылок и спецсимволов."""
    clean = _RE_MD_LINK_PAREN.sub('', line)
    clean = _RE_MD_LINK_PIPE.sub('', clean)
    clean = _RE_URL.sub('', clean)
    return len(clean.split())


def _should_remove_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    if _is_protected(s):
        return False

    # Разделитель «—» отдельной строкой — удаляем (часто остаётся после вырезания подписи)
    if _RE_DASH_ONLY.match(s):
        return True

    # Строка вида «Источник | Раздел | domain.ru» — удаляем целиком
    if _RE_SOURCE_LINE.match(s):
        return True

    # Маркеры подписей и рекламы — удаляем всю строку
    folded = _fold(s)
    if _RE_SIGNATURE.search(folded):
        return True
    if _RE_AD.search(folded):
        return True
    if _RE_PHONE.search(s):
        return True
    if _RE_HASHTAG_LINE.match(s):
        return True

    # Строка заканчивается стрелкой/направлением без полезного контента
    if _RE_ARROW_TAIL.search(s) and _line_word_count(s) <= 4:
        return True

    # Строка содержит ссылку — проверяем есть ли смысловой контент БЕЗ ссылки
    if _line_has_url(s):
        words_without_url = _line_word_count(s)
        if words_without_url <= 3:
            # Мало слов без ссылки — удаляем всю строку
            return True
        # Есть смысловой контент — оставляем строку, ссылку уберём inline

    # @упоминание само по себе не убивает строку - вырезается точечно в
    # _strip_links_inline; но если БЕЗ него в строке почти ничего не остаётся,
    # это тот же случай "мало слов", что и с URL - убираем целиком
    if _RE_MENTION.search(s):
        words_without_mention = len(_RE_MENTION.sub('', s).split())
        if words_without_mention <= 3:
            return True

    return False


def _strip_links_inline(line: str) -> str:
    """Убирает ссылки из строки оставляя текст."""
    # [текст](url) → текст
    line = _RE_MD_LINK_PAREN.sub(r'\1', line)
    # [текст|url] → текст
    line = _RE_MD_LINK_PIPE.sub(r'\1', line)
    # Прямые URL
    line = _RE_URL.sub('', line)
    # @упоминание вырезаем точечно, не всю строку целиком (см. _should_remove_line)
    line = _RE_MENTION.sub('', line)
    # id123 / club123 / public123 — так же точечно
    line = _RE_VK_ADDRESS.sub('', line)
    # Хэштеги
    line = re.sub(r'#\w+', '', line)
    line = re.sub(r'\s{2,}', ' ', line)  # схлопываем двойной пробел после вырезания
    return line.strip()


# ---------------------------------------------------------------------------
# Удаление "хвоста" поста — подписи/CTA каналов, которые не ловятся по словам
# ---------------------------------------------------------------------------
#
# Идея: строчные правила выше (сигнатуры/реклама/ссылка+мало слов) ловят конкретные
# формулировки, но авторы каналов пишут подписи каждый раз по-разному — новый список
# фраз до бесконечности не покрывает всё. Вместо слов используем форму: подпись почти
# всегда стоит ПОСЛЕДНИМ абзацем поста и она короткая. Идём с конца текста абзац за
# абзацем; пока абзац короткий — считаем его хвостом и убираем целиком, дошли до
# первого "длинного" абзаца — останавливаемся, всё что выше не трогаем.
#
# Это правило включается только если в посте ЕСТЬ хотя бы один абзац длиннее порога,
# который сам по себе не является уже известным (по старым правилам) мусором — иначе
# короткий пост целиком (или пост, где всё "мясо" короче порога) рискует быть стёрт
# полностью вместо того, чтобы просто потерять подпись.

TRAILING_JUNK_MAX_WORDS = 15


def _paragraph_word_count(para_lines: List[str]) -> int:
    """Слова во всём абзаце сразу (подпись markdown-ссылки считается текстом)."""
    joined = ' '.join(para_lines)
    clean = _RE_MD_LINK_PAREN.sub(r'\1', joined)
    clean = _RE_MD_LINK_PIPE.sub(r'\1', clean)
    clean = _RE_URL.sub('', clean)
    return len(clean.split())


def _looks_like_signature(para_lines: List[str]) -> bool:
    """Абзац похож на подпись/CTA - есть маркер сигнатуры, рекламы, ссылка на
    канал/URL, @упоминание, эмодзи-стрелка или разделитель. Нужно для короткого
    правила ниже: раньше ЛЮБОЙ короткий хвостовой абзац считался мусором, включая
    обычные новостные концовки вроде "Пострадавших нет." - теперь короткий абзац
    без единого такого признака хвостом не считается."""
    joined = ' '.join(para_lines)
    folded = _fold(joined)
    if _RE_SIGNATURE.search(folded) or _RE_AD.search(folded) or _RE_PHONE.search(joined):
        return True
    if _RE_MENTION.search(joined) or _line_has_url(joined):
        return True
    if any(_RE_DASH_ONLY.match(l.strip()) or _RE_ARROW_TAIL.search(l) for l in para_lines):
        return True
    return False


def _is_trailing_junk_paragraph(para_lines: List[str], short_rule_active: bool) -> bool:
    joined = ' '.join(l.strip() for l in para_lines if l.strip())
    if not joined:
        return False
    if any(_is_protected(l) for l in para_lines):
        return False  # 📸/📍 никогда не трогаем
    if all(_should_remove_line(l) for l in para_lines):
        return True
    if (short_rule_active
            and _paragraph_word_count(para_lines) <= TRAILING_JUNK_MAX_WORDS
            and _looks_like_signature(para_lines)):
        return True
    return False


def _group_paragraphs(lines: List[str]) -> List[List[int]]:
    """Индексы строк, сгруппированные в абзацы (разделитель — пустая строка)."""
    paragraphs: List[List[int]] = []
    current: List[int] = []
    for i, line in enumerate(lines):
        if line.strip() == '':
            if current:
                paragraphs.append(current)
                current = []
        else:
            current.append(i)
    if current:
        paragraphs.append(current)
    return paragraphs


def _find_trailing_junk_lines(lines: List[str]) -> set:
    paragraphs = _group_paragraphs(lines)

    short_rule_active = any(
        _paragraph_word_count([lines[i] for i in p]) > TRAILING_JUNK_MAX_WORDS
        and not all(_should_remove_line(lines[i]) for i in p)
        for p in paragraphs
    )

    force_remove: set = set()
    for para_idx in reversed(paragraphs):
        para_lines = [lines[i] for i in para_idx]
        if _is_trailing_junk_paragraph(para_lines, short_rule_active):
            force_remove.update(para_idx)
        else:
            break  # первый настоящий абзац снизу — дальше вверх не идём
    return force_remove


# ---------------------------------------------------------------------------
# Фильтр рекламных постов
# ---------------------------------------------------------------------------

_AD_POST_MARKERS = re.compile(
    r'erid\s*[:：]|#реклама\b|^\s*реклама\s*$',
    re.IGNORECASE | re.MULTILINE
)

def is_ad_post(text: str) -> bool:
    """Возвращает True если пост является рекламой (erid, #реклама и т.д.)"""
    if not text:
        return False
    return bool(_AD_POST_MARKERS.search(text))


# Незакрытая markdown-ссылка в самом конце текста - "[текст](" без парной ")".
# Найдено 25.08 на живом посте: источник отправил рекламную ссылку, которую
# Telegram обрезал/смодерировал, мы честно скопировали обрубок. _RE_MD_LINK_PAREN
# требует закрывающую ")", поэтому такой обрубок не считается ссылкой вообще и
# проходит мимо всех правил ниже нетронутым. Ограничено концом текста намеренно -
# "[слово]" без открывающей "(" после могло быть легитимной пометкой источника.
_RE_MD_LINK_BROKEN_TAIL = re.compile(r'\[[^\]]*\]\(\s*$')



# ---------------------------------------------------------------------------
# Эвристический детектор промо-подвала — 11.09. Работает на уровне абзацев,
# не на отдельных фразах: не нужно знать формулировки заранее, ловит любой
# вариант по набору сигналов. Вызывается ПЕРВЫМ шагом clean_text(), ДО всех
# остальных чисток — иначе @username и URL были бы уже удалены предыдущими
# шагами и не могли бы служить сигналами.
# ---------------------------------------------------------------------------

_PROMO_MARKERS = [
    'подпис', 'канал', 'новости тут', 'присылайте', 'наш чат',
    'наша группа', 'реклам', 'сотрудничеств', 'по вопросам',
]
_PROMO_ARROWS = set('☝👇👆➡⬇⬆🔽🔼▼▲👉👈')
_RE_ONLY_EMOJI_LINE = re.compile(
    r'^[\s\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0000FE0F'
    r'\U0001F1E6-\U0001F1FF☝👇👆➡⬇⬆🔽🔼▼▲👉👈]+$'
)


def _strip_promo_tail(text: str) -> str:
    """Эвристически определяет и отрезает промо-подвал в конце поста.

    Идёт с конца по абзацам (разделитель \n\n). Для каждого хвостового
    абзаца считает сигналы. Если сигналов >= 2 — абзац считается промо и
    отрезается. Абзац из одних эмодзи/стрелок — отрезается безусловно.
    Останавливается при первом содержательном абзаце (< 2 сигналов).

    Для многострочных абзацев (содержат \n) дополнительная проверка:
    если первая строка — содержательная (< 2 сигналов сама по себе),
    это смешанный блок (контент + промо внутри одного абзаца), оставляем
    его линейному чистильщику (_find_trailing_junk_lines).

    Сигналы:
      - содержит @username
      - содержит ссылку (t.me/, max.ru/, vk.com/, vk.ru/)
      - содержит маркерное слово промо-подвала
      - содержит стрелку-указатель
      - абзац короткий (≤ 150 символов)
      - абзац целиком CAPS (при наличии ≥ 5 букв)
    """
    if not text or '\n\n' not in text:
        return text

    paragraphs = text.split('\n\n')
    if len(paragraphs) <= 1:
        return text

    cut_from = len(paragraphs)

    for i in range(len(paragraphs) - 1, 0, -1):
        para = paragraphs[i].strip()
        if not para:
            cut_from = i
            continue

        # Абзац из одних эмодзи/стрелок/пробелов — мусор безусловно
        if _RE_ONLY_EMOJI_LINE.match(para):
            cut_from = i
            continue

        # Многострочный абзац: если первая строка — содержательная (< 2 сигналов
        # сама по себе), это смешанный блок (контент + промо внутри одного абзаца).
        # Оставляем его линейному чистильщику (_find_trailing_junk_lines),
        # который уже прекрасно разбирает такие случаи построчно.
        if '\n' in para:
            first_line = para.split('\n')[0].strip()
            fl_signals = 0
            fl_lower = first_line.lower()
            if re.search(r'@[a-zA-Z0-9_]{2,}', first_line): fl_signals += 1
            if any(x in fl_lower for x in ('t.me/', 'max.ru/', 'vk.com/', 'vk.ru/')): fl_signals += 1
            if any(m in _fold(first_line) for m in _PROMO_MARKERS): fl_signals += 1
            if any(c in first_line for c in _PROMO_ARROWS): fl_signals += 1
            if fl_signals < 2:
                break

        signals = 0
        para_lower = para.lower()

        # @username
        if re.search(r'@[a-zA-Z0-9_]{2,}', para):
            signals += 1

        # Ссылки
        if any(x in para_lower for x in ('t.me/', 'max.ru/', 'vk.com/', 'vk.ru/')):
            signals += 1

        # Маркерные слова (в смешанной раскладке тоже: «пoдпис» с латинской o)
        if any(m in _fold(para) for m in _PROMO_MARKERS):
            signals += 1

        # Стрелки-указатели
        if any(c in para for c in _PROMO_ARROWS):
            signals += 1

        # Короткий абзац
        if len(para) <= 150:
            signals += 1

        # Весь абзац CAPS
        letters = re.sub(r'[^а-яёa-zА-ЯЁA-Z]', '', para)
        if letters and len(letters) >= 5 and letters == letters.upper():
            signals += 1

        if signals >= 2:
            cut_from = i
        else:
            break

    if cut_from < len(paragraphs):
        result = '\n\n'.join(paragraphs[:cut_from])
        return result if result.strip() else text
    return text

def clean_text(text: str) -> str:
    """Очищает текст поста от подписей, ссылок, рекламы."""
    if not text:
        return text

    # 0. Эвристический детектор промо-подвала (до всех остальных чисток)
    text = _strip_promo_tail(text)

    # Обрубленная в конце markdown-ссылка - режем сразу, до всех остальных правил
    text = _RE_MD_LINK_BROKEN_TAIL.sub('', text).rstrip()

    # Убираем Markdown bold/italic и одиночные **
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text, flags=re.DOTALL)
    text = re.sub(r'__(.+?)__', r'\1', text)
    text = re.sub(r'\*\*', '', text)
    lines = text.split('\n')

    trailing_junk = _find_trailing_junk_lines(lines)

    cleaned: List[str] = []
    for i, line in enumerate(lines):
        if i in trailing_junk:
            continue
        if _should_remove_line(line):
            continue
        # Убираем ссылки inline для оставшихся строк
        had_vk_address = bool(_RE_VK_ADDRESS.search(line))
        line = _strip_links_inline(line)
        if had_vk_address and _RE_EMPTY_REMAINDER.match(line):
            continue                     # «📸 id2277318» -> «📸»: строка целиком
        cleaned.append(line)

    # Схлопываем множественные пустые строки
    result_lines: List[str] = []
    empty_count = 0
    for line in cleaned:
        if line.strip() == '':
            empty_count += 1
            if empty_count <= 1:
                result_lines.append('')
        else:
            empty_count = 0
            result_lines.append(line)

    # Убираем пустые строки в конце
    while result_lines and result_lines[-1].strip() == '':
        result_lines.pop()

    # «источник …» последней строкой — чужой канал (см. _RE_SOURCE_CREDIT)
    if result_lines and _is_source_credit(result_lines[-1]):
        result_lines.pop()
        while result_lines and result_lines[-1].strip() == '':
            result_lines.pop()

    return '\n'.join(result_lines).strip()
