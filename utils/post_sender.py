"""
utils/post_sender.py — единая логика публикации постов в MAX-каналы.

Особенности MAX API:
  - Текст и подпись к фото — одно поле text, лимит 4000 единиц UTF-16 вместе
    с тегами (utils/message_text.py собирает и укладывает текст в лимит).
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
from typing import List, Union

from max_api import MaxAPIError, MaxBot, attachment_image, attachment_video
from utils import media_items
from utils.message_text import render, signature_after, size

log = logging.getLogger(__name__)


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
    return media_items.is_video(item)


# ---------------------------------------------------------------------------
# Загрузка медиа в MAX
# ---------------------------------------------------------------------------

# path -> (token, время загрузки). Видео, которого нет в плане и пуле замен
# ("Срочные", список постов), фоновая загрузка не трогает; без кеша каждое
# листание грузило бы файл в MAX заново. Тот же срок, что у токенов в базе
# (media_items.TOKEN_TTL). Живёт в памяти процесса.
_video_token_cache: dict = {}


def _cached_video_token(path: str, now: float) -> tuple:
    token, at = _video_token_cache.get(path, (None, 0.0))
    if token and now - at < media_items.TOKEN_TTL:
        return token, now - at
    return None, None


async def _upload_item(bot: MaxBot, item: Union[str, dict], use_tokens: bool = True) -> tuple:
    """Вложение для одного элемента медиа: (attachment или None, возраст токена).

    Возраст есть, только если отправляется токен, который мог протухнуть
    (сохранённый рядом с исходником или из кеша видео); по нему send_with_media
    решает, стоит ли повторять отправку с исходников.
    use_tokens=False - такие токены не берутся, всё грузится из исходников."""
    now = time.time()
    if use_tokens or media_items.source_of(item) is None:
        token = media_items.usable_token(item, now)
        if token:
            age = media_items.token_age(item, now)
            att = attachment_video(token) if _is_video(item) else attachment_image(token)
            return att, age

    if _is_video(item):
        path = item.get('path', '')
        if not path or not os.path.isfile(path):
            log.warning(f"[UPLOAD_ITEM] Видео не найдено: {path}")
            return None, None
        if use_tokens:
            token, age = _cached_video_token(path, now)
            if token:
                return attachment_video(token), age
        token = await bot.upload_video(path)
        if token:
            _video_token_cache[path] = (token, now)
            return attachment_video(token), None
        log.warning(f"[UPLOAD_ITEM] upload_video вернул None для {path}")
        return None, None

    source = media_items.source_of(item)
    if source:
        return attachment_image(source), None      # ссылка: MAX скачает сам
    if isinstance(item, dict):
        return attachment_image(item), None        # готовый payload
    return None, None


async def _upload_one_with_retry(bot: MaxBot, item: Union[str, dict], use_tokens: bool = True) -> tuple:
    """Грузит один элемент с ретраем (2 попытки, как раньше). Вынесено отдельной
    корутиной, чтобы несколько вложений одного поста грузились параллельно
    через asyncio.gather, а не по очереди."""
    att, age = None, None
    for attempt in range(2):
        try:
            att, age = await _upload_item(bot, item, use_tokens)
            if att:
                break
        except Exception as e:
            log.warning(f"[UPLOAD_ALL] attempt {attempt+1} error: {e}")
            if attempt == 0:
                await asyncio.sleep(1)
    if not att:
        log.warning(f"[UPLOAD_ALL] Не удалось загрузить: {str(item)[:80]}")
    return att, age


async def _upload_all(bot: MaxBot, media_urls: List) -> List[dict]:
    """Загружает все медиа поста параллельно, не по очереди. Максимум 10 вложений, retry при ошибке."""
    attachments, _ = await upload_all_timed(bot, media_urls)
    return attachments


async def upload_all_timed(bot: MaxBot, media_urls: List, use_tokens: bool = True) -> tuple:
    """То же, что _upload_all, плюс замер (#48): (вложения, timing).

    timing: photos, videos, failed - количество; photo_s, video_s - самая долгая
    загрузка своего типа (идут параллельно, поэтому важен максимум); total_s -
    всё вместе; token_ages - возраст отправляемых токенов, которые могли
    протухнуть. Фото ссылкой "загружается" мгновенно, а скачивает его сам MAX
    при отправке - это время попадает в показ сообщения.
    """
    items = media_urls[:10]
    timing = {"photos": 0, "videos": 0, "failed": 0, "photo_s": 0.0, "video_s": 0.0, "total_s": 0.0,
              "token_ages": []}
    if not items:
        return [], timing

    async def one(item):
        started = time.monotonic()
        att, age = await _upload_one_with_retry(bot, item, use_tokens)
        return item, att, age, time.monotonic() - started

    started = time.monotonic()
    results = await asyncio.gather(*[one(item) for item in items])
    for item, att, age, took in results:
        kind = "video" if _is_video(item) else "photo"
        timing[kind + "s"] += 1
        timing[kind + "_s"] = max(timing[kind + "_s"], took)
        if not att:
            timing["failed"] += 1
        elif age is not None:
            timing["token_ages"].append(age)
    timing["total_s"] = time.monotonic() - started
    return [att for _, att, _, _ in results if att], timing


def is_media_error(e: Exception) -> bool:
    """MAX не смог скачать фото по ссылке: "[400] proto.payload: Failed to
    upload image" (#112). Другой пост в тот же канал уйдёт. Видео, которое MAX
    долго обрабатывает (attachment.not.ready), сюда не относится: оно не
    сломано, а медленное."""
    return (isinstance(e, MaxAPIError) and e.code == "proto.payload"
            and (e.message or "").strip().rstrip(".").lower() == "failed to upload image")


def is_refusal(e: Exception) -> bool:
    """MAX ответил отказом (4xx): сообщение не создано, отправить заново
    безопасно. Сеть, срок, 5xx - исход неизвестен: сообщение могло появиться,
    и повтор вслепую дал бы дубль (#81)."""
    return isinstance(e, MaxAPIError) and 400 <= e.status < 500


async def send_with_media(bot: MaxBot, media_urls: List, send, extra: list = (), uploaded: tuple = None) -> tuple:
    """Загружает медиа и вызывает send(attachments) - правку или отправку
    сообщения. Возвращает (то, что вернул send, timing).

    Если MAX отказал, всё грузится заново из исходников и send вызывается ещё
    раз, один раз:
    - среди вложений были токены, которые могли протухнуть (#48) - на любую
      ошибку: какую ошибку MAX отдаёт на протухший токен, не задокументировано;
      строка [MEDIA_TOKEN_EXPIRED] с возрастом токенов покажет их срок жизни;
    - MAX не скачал фото по ссылке (is_media_error), а заново загрузить есть
      откуда (#112): разовый сбой скачивания. Строка [MEDIA_RETRY].
    Вторая ошибка уходит вызывающему - его запасной вариант (показ без медиа,
    замена поста в слоте плана) остаётся последним рубежом. Повтор - только на
    отказ MAX (is_refusal): после обрыва или срока сообщение могло уже
    появиться, это решает доставка сверкой с каналом (#81).

    uploaded - уже готовый результат upload_all_timed, если вызывающему нужно
    загрузить медиа раньше, чем он будет готов отправлять."""
    attachments, timing = uploaded if uploaded is not None else await upload_all_timed(bot, media_urls)
    try:
        return await send(attachments + list(extra)), timing
    except Exception as e:
        if not is_refusal(e):
            raise
        ages = timing.get("token_ages") or []
        if ages:
            log.warning(f"[MEDIA_TOKEN_EXPIRED] tokens={len(ages)} oldest={max(ages) / 3600:.1f}h "
                        f"newest={min(ages) / 3600:.1f}h, retrying from sources: {type(e).__name__}: {e}")
        elif is_media_error(e) and any(media_items.source_of(item) for item in media_urls[:10]):
            log.warning(f"[MEDIA_RETRY] media={len(media_urls)}, retrying from sources: {e}")
        else:
            raise
        attachments, retry_timing = await upload_all_timed(bot, media_urls, use_tokens=False)
        retry_timing["retried"] = True
        return await send(attachments + list(extra)), retry_timing


# ---------------------------------------------------------------------------
# Главная функция публикации
# ---------------------------------------------------------------------------

async def try_send_post(
    bot: MaxBot,
    channel_id: int,
    post: dict,
    signature: str = None,
) -> Exception | None:
    """Публикует пост в MAX-канал. None - отправлен, иначе ошибка, из-за
    которой не ушёл: по ней план решает, заменить ли пост (is_media_error, #112)."""
    media_urls = get_media_urls(post)
    text = post.get('text') or ''
    # Текст экранирован, форматирование админа применено, подпись целиком;
    # обрезается только сам текст, по границе, а не посреди тега (#91, #92).
    try:
        full_text = render(text, post.get('text_markup'), after=signature_after(signature))
    except ValueError as e:              # the signature alone does not fit: nothing sensible to send
        log.error(f"[SEND] post_id={post.get('id')}, channel={channel_id}: {e}")
        return e

    log.info(f"[SEND] post_id={post.get('id')}, channel={channel_id}, "
             f"text_len={len(text)}, full_len={size(full_text)}, media={len(media_urls)}")

    try:
        if not media_urls:
            await bot.send_message(chat_id=channel_id, text=full_text,
                                   disable_link_preview=True)
            return None

        async def send(attachments):
            if not attachments:
                log.warning("[SEND] Медиа не загружено — шлём только текст")
                return await bot.send_message(chat_id=channel_id, text=full_text,
                                              disable_link_preview=True)
            return await bot.send_message(chat_id=channel_id, text=full_text,
                                          attachments=attachments)

        await send_with_media(bot, media_urls, send)
        return None
    except Exception as e:
        log.error(f"[SEND] Ошибка отправки в {channel_id}: {e}")
        return e


async def send_post(
    bot: MaxBot,
    channel_id: int,
    post: dict,
    signature: str = None,
) -> bool:
    """Публикует пост в MAX-канал. Возвращает True при успехе."""
    return await try_send_post(bot, channel_id, post, signature) is None
