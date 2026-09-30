"""
utils/post_sender.py — единая логика публикации постов в MAX-каналы.

Особенности MAX API:
  - Текст и подпись к фото — одно поле text, лимит 4000 символов.
  - Нет media_group: несколько фото — несколько attachments в одном сообщении.
  - Медиа загружается через двухшаговый upload (payload) или по URL (если публичный).
  - Для изображений payload — JSON-объект от MAX после загрузки.
  - Для видео — токен (строка).

Два сценария отправки:
  1. Нет медиа, текст ≤ 4000       → обычное сообщение
  2. Есть медиа, full_text ≤ 4000  → фото(ы) + текст одним сообщением
"""

import asyncio
import json
import logging
import os
import time
from typing import List, Optional, Union

from max_api import MaxBot, attachment_image, attachment_video

log = logging.getLogger(__name__)

TEXT_LIMIT = 4000


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def get_media_urls(post: dict) -> List[Union[str, dict]]:
    """
    Извлекает список медиа из поста.
    Элемент может быть:
      - строка (URL, токен, payload JSON)
      - dict (например, {"type":"video","id":"..."})
    """
    media_urls_raw = post.get('media_urls')
    if media_urls_raw:
        try:
            urls = (json.loads(media_urls_raw)
                    if isinstance(media_urls_raw, str)
                    else media_urls_raw)
            if isinstance(urls, list) and urls:
                return urls
        except (json.JSONDecodeError, TypeError):
            pass
    image_url = post.get('image_url')
    return [image_url] if image_url else []


def _is_video(item) -> bool:
    return isinstance(item, dict) and item.get('type') == 'video'


def _media_id(item) -> str:
    if isinstance(item, dict):
        return item.get('id', item.get('file_id', ''))
    return str(item) if item else ''


# ---------------------------------------------------------------------------
# Загрузка медиа в MAX (двухшаговая для изображений)
# ---------------------------------------------------------------------------

# path -> token. Один и тот же физический файл может показываться много раз
# (Пред./След., повторное открытие поста) -- без кеша каждый показ заново
# грузил видео на сервера MAX. Живёт в памяти процесса, сбрасывается рестартом.
_video_token_cache: dict = {}


async def _upload_item(bot: MaxBot, item: Union[str, dict]) -> Optional[dict]:
    if isinstance(item, dict):
        if item.get('type') == 'video':
            path = item.get('path', '')
            if not path or not os.path.isfile(path):
                log.warning(f"[UPLOAD_ITEM] Видео не найдено: {path}")
                return None
            cached_token = _video_token_cache.get(path)
            if cached_token:
                log.info(f"[UPLOAD_ITEM] Видео из кеша, без повторной заливки: {path}")
                return attachment_video(cached_token)
            token = await bot.upload_video(path)
            if token:
                _video_token_cache[path] = token
                return attachment_video(token)
            log.warning(f"[UPLOAD_ITEM] upload_video вернул None для {path}")
            return None
        return attachment_image(item)

    if isinstance(item, str):
        return attachment_image(item)

    return None


async def _upload_one_with_retry(bot: MaxBot, item: Union[str, dict]) -> Optional[dict]:
    """Грузит один элемент с ретраем (2 попытки, как раньше). Вынесено отдельной
    корутиной, чтобы несколько вложений одного поста грузились параллельно
    через asyncio.gather, а не по очереди."""
    att = None
    for attempt in range(2):
        try:
            att = await _upload_item(bot, item)
            if att:
                break
        except Exception as e:
            log.warning(f"[UPLOAD_ALL] attempt {attempt+1} error: {e}")
            if attempt == 0:
                await asyncio.sleep(1)
    if not att:
        log.warning(f"[UPLOAD_ALL] Не удалось загрузить: {str(item)[:80]}")
    return att


async def _upload_all(bot: MaxBot, media_urls: List) -> List[dict]:
    """Загружает все медиа поста параллельно, не по очереди. Максимум 10 вложений, retry при ошибке."""
    attachments, _ = await upload_all_timed(bot, media_urls)
    return attachments


async def upload_all_timed(bot: MaxBot, media_urls: List) -> tuple:
    """То же, что _upload_all, плюс замер (#48): (вложения, timing).

    timing: photos, videos, failed - количество; photo_s, video_s - самая долгая
    загрузка своего типа (идут параллельно, поэтому важен максимум); total_s -
    всё вместе. Фото из VK уходят в MAX ссылкой, их "загрузка" мгновенная, а
    скачивает их сам MAX при отправке - это время попадает в показ сообщения.
    """
    items = media_urls[:10]
    timing = {"photos": 0, "videos": 0, "failed": 0, "photo_s": 0.0, "video_s": 0.0, "total_s": 0.0}
    if not items:
        return [], timing

    async def one(item):
        started = time.monotonic()
        att = await _upload_one_with_retry(bot, item)
        return item, att, time.monotonic() - started

    started = time.monotonic()
    results = await asyncio.gather(*[one(item) for item in items])
    for item, att, took in results:
        kind = "video" if _is_video(item) else "photo"
        timing[kind + "s"] += 1
        timing[kind + "_s"] = max(timing[kind + "_s"], took)
        if not att:
            timing["failed"] += 1
    timing["total_s"] = time.monotonic() - started
    return [att for _, att, _ in results if att], timing


# ---------------------------------------------------------------------------
# Главная функция публикации
# ---------------------------------------------------------------------------

async def send_post(
    bot: MaxBot,
    channel_id: int,
    post: dict,
    signature: str = None,
) -> bool:
    """Публикует пост в MAX-канал. Возвращает True при успехе."""
    media_urls = get_media_urls(post)
    text = post.get('text') or ''
    sig_part = f"\n\n{signature}" if signature else ""
    # Обрезаем текст с учётом подписи чтобы full_text не превысил TEXT_LIMIT
    max_text = TEXT_LIMIT - len(sig_part)
    if len(text) > max_text:
        text = text[:max_text]
    full_text = text + sig_part

    log.info(f"[SEND] post_id={post.get('id')}, channel={channel_id}, "
             f"text_len={len(text)}, full_len={len(full_text)}, media={len(media_urls)}")

    if len(full_text) > TEXT_LIMIT:
        full_text = full_text[:TEXT_LIMIT]

    try:
        if not media_urls:
            await bot.send_message(chat_id=channel_id, text=full_text,
                                   format="html", disable_link_preview=True)
            return True

        attachments = await _upload_all(bot, media_urls)
        if not attachments:
            log.warning("[SEND] Медиа не загружено — шлём только текст")
            await bot.send_message(chat_id=channel_id, text=full_text,
                                   format="html", disable_link_preview=True)
            return True

        await bot.send_message(chat_id=channel_id, text=full_text,
                               attachments=attachments, format="html")
        return True
    except Exception as e:
        log.error(f"[SEND] Ошибка отправки в {channel_id}: {e}")
        return False


# ---------------------------------------------------------------------------
# Предпросмотр медиа в чате администратора
# ---------------------------------------------------------------------------

async def send_preview_media(
    bot: MaxBot,
    chat_id: int,
    media_urls: List,
) -> List[str]:
    """Отправляет медиа в чат админа для предпросмотра. Возвращает список mid."""
    if not media_urls:
        return []
    try:
        attachments = await _upload_all(bot, media_urls)
        if not attachments:
            return []
        result = await bot.send_message(chat_id=chat_id, text="", attachments=attachments)
        mid = result.get('message', {}).get('body', {}).get('mid')
        if mid:
            log.debug(f"[SEND] preview media sent, mid={mid}")
            return [str(mid)]
        return []
    except Exception as e:
        log.warning(f"[SEND] send_preview_media error: {e}")
        return []