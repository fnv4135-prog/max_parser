"""
utils/dedup.py — отпечаток текста поста для защиты от повторной публикации
одного и того же (не рерайта, а буквально того же) события несколькими
источниками или спустя время.
"""

import hashlib
import re

# Порог осознанный: короткие шаблонные посты ("Доброе утро, Вологда!") могут
# законно повторяться изо дня в день - не должны считаться дублями. Заказчик
# жаловался на настоящие новости, не на рубрики.
MIN_WORDS_FOR_FINGERPRINT = 8

# Пунктуация + основные блоки эмодзи. \w уже покрывает кириллицу в Python 3
# без re.UNICODE (это флаг по умолчанию для str-паттернов).
_RE_STRIP = re.compile(
    r'[^\w\s]|[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]'
)
_RE_SPACE = re.compile(r'\s+')


def _normalize(text: str) -> str:
    if not text:
        return ''
    t = text.lower()
    t = _RE_STRIP.sub(' ', t)
    t = _RE_SPACE.sub(' ', t).strip()
    return t


def compute_fingerprint(text: str):
    """SHA-256 от нормализованного текста, либо None если текст слишком
    короткий после нормализации (см. MIN_WORDS_FOR_FINGERPRINT)."""
    norm = _normalize(text)
    if len(norm.split()) < MIN_WORDS_FOR_FINGERPRINT:
        return None
    return hashlib.sha256(norm.encode('utf-8')).hexdigest()
