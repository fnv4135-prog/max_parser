# utils/urgent_words.py
"""
Срочные слова и исключения (#81, срочные 1.1, решения владельца 05-06.11).

Одно правило поиска на всё: отбор нового поста (db.match_urgent_word), замер
на экране «Срочные слова» (handlers/urgent_words.py) и тесты. Базу модуль не
знает: списки приходят параметрами.

  слово       - срочное, если с него начинается слово текста: «пожар»
                находит «пожара» и «Пожар», но не середину другого слова.
                Фраза из нескольких слов - так же, пробелы между словами
                любые. Минимальной длины нет («чс», «мчс»).
  исключение  - фраза, которая срочность отменяет: вырезается из текста до
                поиска слов («пожарные учения» - пост про учения не срочный
                из-за слова «пожар»). Находится по тому же правилу.

Текст и слова сравниваются как у ИИ-фильтра: строчные, «ё» как «е»
(utils/filter_settings.normalize_text).
"""
import re

from utils.filter_settings import normalize_phrase, normalize_text

KIND_WORD, KIND_EXCLUDE = "word", "exclude"
KINDS = (KIND_WORD, KIND_EXCLUDE)

# Список до 1.1 (handlers/urgent.py). Переносится в базу один раз - миграцией;
# если админы удалят все слова, сам он не вернётся.
DEFAULT_WORDS = (
    "дтп", "авария", "пожар", "чс", "срочно", "экстренно",
    "взрыв", "эвакуация", "погиб", "задержан", "обрушение",
    "затопление", "стрельба", "взрывчатка", "теракт",
)

MAX_LENGTH = 40               # длиннее - не слово, а кусок текста
_ALLOWED = re.compile(r"[0-9a-zа-я][0-9a-zа-я -]*")


def normalize(raw: str) -> str:
    """Как слово хранится: строчные, «ё» -> «е», пробелы между словами по
    одному, без пробелов по краям."""
    return normalize_phrase(raw or "")


def problem(word: str) -> str | None:
    """Почему слово (уже нормализованное) не годится; None - годится."""
    if not word:
        return "пустое"
    if len(word) > MAX_LENGTH:
        return f"длиннее {MAX_LENGTH} знаков"
    if not _ALLOWED.fullmatch(word):
        return "только буквы, цифры, пробел и дефис"
    return None


def _pattern(phrase: str) -> str:
    """С начала слова; пробел фразы - любые пробелы и переносы текста."""
    return r"(?<!\w)" + r"\s+".join(re.escape(part) for part in phrase.split())


def cut(text: str, excludes) -> str:
    """Нормализованный текст без фраз-исключений."""
    lowered = normalize_text(text)
    for phrase in excludes:
        lowered = re.sub(_pattern(phrase), " ", lowered)
    return lowered


def hits(text: str | None, words, excludes=()) -> list:
    """Все слова из words, которые есть в тексте после вырезания исключений
    (замер на экране слов)."""
    if not text:
        return []
    lowered = cut(text, excludes)
    return [word for word in words if re.search(_pattern(word), lowered)]


def match(text: str | None, words, excludes=()) -> str | None:
    """Первое срочное слово (по порядку words), которое есть в тексте после
    вырезания исключений; None - пост не срочный."""
    if not text:
        return None
    lowered = cut(text, excludes)
    for word in words:
        if re.search(_pattern(word), lowered):
            return word
    return None
