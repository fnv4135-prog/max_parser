# utils/filter_settings.py
"""
Настройки ИИ-фильтра одного города и правило слов региона (#26).

Настройки живут в базе (database.py, «ИИ-фильтр»), меняет их владелец в боте
(handlers/ai_filter.py). Сюда - то, что не зависит от базы и от бота:
  - FilterSettings - что фильтр знает о городе. Его передают в
    utils/ai_filter.classify_post; по плану ядра (bots-core
    docs/architecture.md, «Порядок перехода», шаг 2) так же бот будет
    передавать настройки ИИ-фильтру ядра;
  - правило слов региона: как слово ищется в тексте (с начала слова, дальше -
    только допустимое окончание), как оно нормализуется и какие слова не
    годятся. Одно правило для фильтра, для экрана (замер «сколько постов это
    слово спасло бы») и для переноса настроек из кода в базу.

Слово региона только отменяет отказ модели «чужой регион» и никогда не
отклоняет пост сам: лишнее слово пропускает в канал чужие новости, тихо.
Поэтому слово короче WORD_MIN_CHARS или из нескольких слов не принимается, а
перед сохранением экран показывает, где оно сработало бы за неделю.
"""
import re
from dataclasses import dataclass, field

MODE_OFF, MODE_REGION, MODE_AD_ONLY = "off", "region", "ad_only"
MODES = (MODE_OFF, MODE_REGION, MODE_AD_ONLY)
MODE_NAMES = {MODE_OFF: "выключен", MODE_REGION: "реклама и регион", MODE_AD_ONLY: "только реклама"}

WORD_MIN_CHARS = 4          # короче - срабатывает на обычных словах (до 04.11 были "гай", "ухт" - оставлены)
WORD_MAX_CHARS = 30
EXCLUDE_MIN_CHARS = 5
MARKER, EXCLUDE = "marker", "exclude"       # виды слов региона в базе (ai_region_words.kind)
# Что ответила модель о посте (posts.ai_model_says), до поправки словами
# региона: по нему правка слов пересчитывает вердикт без модели.
MODEL_AD, MODEL_FOREIGN = "ad", "region"


@dataclass(frozen=True)
class FilterSettings:
    """Что ИИ-фильтр знает о городе. mode - MODE_REGION (реклама и чужой
    регион) или MODE_AD_ONLY (агрегатор без своего региона, только реклама);
    выключенный город настроек не имеет (None). city и region - в промпт
    модели, markers - слова своего региона, excludes - фразы, которые
    вырезаются из текста до поиска слов ("нижний новгород" для Новгородской
    области). version - номер правки настроек города и его региона
    ("город.регион", растёт с каждой правкой): вердикт, посчитанный по старым
    настройкам, не записывается (database.save_ai_verdict)."""
    folder_id: int
    mode: str
    city: str = ""
    region: str = ""
    markers: tuple = ()
    excludes: tuple = ()
    version: str = field(default="", compare=False)

    @property
    def is_aggregator(self) -> bool:
        return self.mode == MODE_AD_ONLY


# Допустимые окончания после слова. Нужны, чтобы "коми" не срабатывало на
# "комитет" и "комиссия": "тет" и "ссия" в этот список не входят. Это
# грамматика, а не город: общая для всех регионов, правится в коде.
MARKER_ENDINGS = frozenset({
    "",
    "а", "е", "и", "о", "у", "ы", "ь", "ю", "я", "й",
    "ов", "ев", "ей", "ии", "ию", "ия", "ам", "ах", "ами", "ями", "ой", "ом", "ем",
    "ая", "ое", "ый", "ий", "ую", "ые", "ых", "ым", "ыми", "ого", "его", "ому", "ему", "их", "им", "ими",
    "ский",  # 25.08: голое "-ский" без падежного окончания не находилось ни в одной папке
    "ск", "ска", "ске", "ски", "ску", "ском", "ской", "ская", "скую", "ские", "ских", "скому", "скими", "ского",
    "ское",
    "цк", "цка", "цке", "цки", "цку", "цком", "цкой", "цкая", "цкую", "цкие", "цких", "цкого", "цкому", "цкое",
    "ьск", "ьска", "ьске", "ьски", "ьску", "ьский", "ьская", "ьское", "ьскую", "ьской", "ьском", "ьские",
    "ьских", "ьского", "ьскому",
    "ец", "цы", "ца", "цу", "цев", "цем", "цам", "цами", "цах",
    "чане", "чан", "чанин", "чанам", "чанами", "чанах",
    "овцы", "овцев", "овцам", "инец", "инц", "инцы", "инцев",
})

TEXT_WORD = re.compile(r"[а-яa-z0-9-]+")        # после замены "ё" на "е"
_WORD_CHARS = re.compile(r"[а-яa-z0-9-]+")
_PHRASE_CHARS = re.compile(r"[а-яa-z0-9 -]+")


def normalize_text(text: str) -> str:
    """Как фильтр видит текст: строчные, "ё" как "е"."""
    return (text or "").lower().replace("ё", "е")


def normalize_word(word: str) -> str:
    """Слово региона так, как оно хранится: строчные, "ё" -> "е", без пробелов
    по краям. До 04.11 слова с "ё" ("королёв") не находились никогда: текст
    приводился к "е", а слово нет."""
    return normalize_text(word).strip()


def normalize_phrase(phrase: str) -> str:
    return " ".join(normalize_text(phrase).split())


def word_problem(word: str) -> str | None:
    """Почему слово не годится в слова региона (None - годится). Слово уже
    нормализовано (normalize_word)."""
    if not word:
        return "пустое слово"
    if " " in word:
        return "одно слово без пробелов: фраза из двух слов в тексте не находится"
    if not _WORD_CHARS.fullmatch(word):
        return "только русские или латинские буквы, цифры и дефис"
    if len(word) < WORD_MIN_CHARS:
        return f"короче {WORD_MIN_CHARS} букв - будет срабатывать на обычных словах"
    if len(word) > WORD_MAX_CHARS:
        return f"длиннее {WORD_MAX_CHARS} букв"
    return None


def phrase_problem(phrase: str) -> str | None:
    """Почему фраза не годится в исключения (None - годится). Фраза уже
    нормализована (normalize_phrase). Исключение - из двух слов и больше
    («нижний новгород», «владимир путин»): одно слово вырезало бы и слово
    своего региона («новгород» убрал бы «новгородской»)."""
    if not _PHRASE_CHARS.fullmatch(phrase):
        return "только буквы, цифры, дефис и пробелы"
    if " " not in phrase:
        return "нужна фраза из двух слов и больше: одно слово вырезало бы и слова своего региона"
    if len(phrase) < EXCLUDE_MIN_CHARS:
        return f"короче {EXCLUDE_MIN_CHARS} букв"
    return None


def text_words(text: str, excludes=()) -> list:
    """Слова текста так, как их видит поиск слов региона: строчные, "ё" как
    "е", фразы excludes вырезаны (с начала слова), у слова через дефис - и
    каждая часть."""
    t = normalize_text(text)
    for phrase in excludes:
        t = re.sub(r"(?<!\w)" + re.escape(phrase), " ", t)
    words = []
    for word in TEXT_WORD.findall(t):
        words.append(word)
        if "-" in word:
            words += [p for p in word.split("-") if p]
    return words


def stems_in(words, stems: set) -> set:
    """Какие слова региона (stems) находятся среди слов текста (text_words):
    слово текста = слово региона + допустимое окончание. Перебираются места
    разреза слова, а не все слова региона: на замере по неделе постов это в
    разы быстрее."""
    found = set()
    for word in words:
        for cut in range(len(word), 0, -1):
            if word[cut:] in MARKER_ENDINGS and word[:cut] in stems:
                found.add(word[:cut])
    return found


def find_marker(text: str, markers, excludes=()) -> str | None:
    """Слово региона, найденное в тексте, или None (самое длинное из
    найденных). Слово находится в начале слова текста, если дальше -
    допустимое окончание (MARKER_ENDINGS); у слова через дефис проверяется и
    каждая часть. Фразы excludes вырезаются до поиска."""
    if not markers or not text:
        return None
    found = stems_in(text_words(text, excludes), set(markers))
    return max(found, key=lambda s: (len(s), s)) if found else None


def says_from(text) -> tuple:
    """Что ответила модель (MODEL_AD, MODEL_FOREIGN) - из posts.ai_model_says
    ("ad,region"; "" - ни то ни другое)."""
    return tuple(k for k in (text or "").split(",") if k)


def decide(says, marker_found: bool) -> bool:
    """Прошёл ли пост, по ответу модели: реклама - отказ; чужой регион -
    отказ, если в тексте нет слова своего региона. Одно правило для проверки
    поста (utils/ai_filter.classify_post) и для пересчёта после правки слов
    (database.set_ai_region_words)."""
    return MODEL_AD not in says and (MODEL_FOREIGN not in says or marker_found)


LIFT, REVOKE, RECHECK = "lift", "revoke", "recheck"


def review_verdict(text: str, rejected: bool, says, before: FilterSettings, after: FilterSettings) -> str | None:
    """Что правка слов региона (before -> after) меняет в вердикте поста:
    LIFT - отказ снят, REVOKE - одобрение стало отказом, RECHECK - вердикт
    сбросить, пусть проверит модель; None - ничего. says - хранимый ответ
    модели (says_from(posts.ai_model_says)) или None - не известен (пост
    проверен до #26): тогда пересмотреть можно только одобрение, которое могло
    держаться на слове - оно и уходит на перепроверку."""
    found = bool(find_marker(text, after.markers, after.excludes))
    if says is None:
        if not rejected and not found and find_marker(text, before.markers, before.excludes):
            return RECHECK
        return None
    passed = decide(says, found)
    if passed == (not rejected):
        return None
    return LIFT if passed else REVOKE
