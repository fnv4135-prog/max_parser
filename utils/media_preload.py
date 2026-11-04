# utils/media_preload.py
"""
Фоновая загрузка медиа в MAX заранее (#48).

Зачем. Замер [REVIEW_TIMING] 01.10: посты из Telegram открываются за 0,1 с,
из VK - 1,7 с с 3-4 фото и 3,5 с с 5-9 фото, до 12 с. Фото VK уходят в MAX
ссылкой, и MAX скачивает их в момент показа; фото Telegram загружены заранее.
MAX сам советует загружать файлы заранее и переиспользовать токен, а отправку
ссылкой называет менее надёжной (dev.max.ru, "Отправка медиа").

Что делает проход (scheduler/jobs.py, раз в PASS_SECONDS, по одному):
  - берёт посты, которые админ увидит в автопилоте: план, затем пул замен
    (database.get_posts_for_preload);
  - у кого есть медиа без свежего токена (media_items.needs_upload), до
    POSTS_PER_PASS постов: фото скачивает и загружает в MAX (только в папках
    из PHOTO_PRELOAD_FOLDERS, #60), видео загружает с диска; рядом с
    исходником кладёт токен и время;
  - записывает в пост и его слоты плана (database.replace_post_media), только
    если медиа за это время не меняли;
  - что не загрузилось, остаётся как было; пост с неудачей пробует снова
    через RETRY_AFTER_SECONDS.
Итог прохода - одна строка [MEDIA_PRELOAD].
"""
import logging
import os
import tempfile
import time
from collections import Counter

import aiohttp

import config
from utils import media_items

log = logging.getLogger(__name__)

PASS_SECONDS = 120
POSTS_PER_PASS = 20
PHOTO_MAX_BYTES = 20 * 1024 * 1024
DOWNLOAD_TIMEOUT = 30
RETRY_AFTER_SECONDS = 3600

_EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}

# post id -> время неудачи. В памяти процесса, перезапуск её сбрасывает.
_failed_at: dict = {}


def _photo_token(payload) -> str | None:
    """Токен из ответа загрузки фото: первый элемент payload["photos"] (так же
    разбирает tg_parser)."""
    photos = payload.get("photos") if isinstance(payload, dict) else None
    if isinstance(photos, dict):
        first = next(iter(photos.values()), None)
        if isinstance(first, dict):
            return first.get("token") or None
    return None


async def _download(session: aiohttp.ClientSession, url: str) -> tuple:
    """(байты, расширение) или (None, причина).

    Тело читается целиком: resp.read() ждёт весь ответ, а если связь
    оборвалась раньше, бросает aiohttp.ClientPayloadError (документация
    aiohttp, ClientResponse.read). Раньше здесь был content.read(n) - он
    отдаёт то, что успело прийти, и большие фото уходили в MAX обрезанными:
    MAX принимает такой файл без ошибки, в канале серое (#60)."""
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)) as resp:
        if resp.status != 200:
            return None, f"http {resp.status}"
        kind = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if kind not in _EXTENSIONS:
            return None, f"not an image: {kind or '-'}"
        if (resp.content_length or 0) > PHOTO_MAX_BYTES:
            return None, "too big"                  # не качаем то, что не возьмём
        data = await resp.read()
    if not data:
        return None, "empty"
    if len(data) > PHOTO_MAX_BYTES:
        return None, "too big"
    return data, _EXTENSIONS[kind]


async def _upload_photo(bot, session, url: str) -> tuple:
    """(токен, None) или (None, причина)."""
    data, ext = await _download(session, url)
    if data is None:
        return None, ext
    fd, path = tempfile.mkstemp(suffix=ext)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        token = _photo_token(await bot.upload_image_file(path))
    finally:
        os.unlink(path)
    return (token, None) if token else (None, "no token in MAX reply")


async def _upload_video(bot, path: str) -> tuple:
    if not os.path.isfile(path):
        return None, "file is gone"
    token = await bot.upload_video(path)
    return (token, None) if token else (None, "no token in MAX reply")


async def _upload_item(bot, session, item) -> tuple:
    """(вид, исходник, токен, причина): загружает один элемент из исходника."""
    kind = "video" if media_items.is_video(item) else "photo"
    source = media_items.source_of(item)
    try:
        if kind == "video":
            token, reason = await _upload_video(bot, source)
        else:
            token, reason = await _upload_photo(bot, session, source)
    except Exception as e:
        token, reason = None, f"{type(e).__name__}: {e}"
    return kind, source, token, reason


async def preload_media(bot, session, media: list, stats: Counter, photos: bool = True) -> list:
    """Новый список медиа: у того, что нуждалось в загрузке и загрузилось, есть
    свежий токен; остальное как было. photos=False - фото не трогаются."""
    now = time.time()
    result = []
    for item in media:
        if not media_items.needs_upload(item, now, photos):
            result.append(item)
            continue
        kind, source, token, reason = await _upload_item(bot, session, item)
        if token:
            stats[kind + "_ok"] += 1
            result.append(media_items.with_token(item, token, now))
        else:
            stats[kind + "_failed"] += 1
            log.warning(f"[MEDIA_PRELOAD] {kind} {source[:100]}: {reason}")
            result.append(item)
    return result


async def upload_all(bot, media: list, keep_photo_tokens: bool = True,
                     session_factory=aiohttp.ClientSession) -> tuple:
    """Всё медиа поста - в MAX (срочные, #81). Загружается каждый элемент, у
    которого нет свежего токена MAX: здесь загрузка - проверка, что MAX
    примет медиа, до показа админу. keep_photo_tokens=False (папка не в
    PHOTO_PRELOAD_FOLDERS, #60) - фото проверяется так же, но токен не
    записывается: при отправке такие фото по-прежнему уходят ссылкой.
    Возвращает (новый список медиа, причины неудач); причин нет - всё медиа
    в MAX."""
    now = time.time()
    result, failures = [], []
    async with session_factory() as session:
        for item in media:
            if media_items.in_max(item, now):
                result.append(item)
                continue
            if media_items.source_of(item) is None:
                failures.append("no source")
                result.append(item)
                continue
            kind, source, token, reason = await _upload_item(bot, session, item)
            if token:
                keep = keep_photo_tokens or media_items.is_video(item)
                result.append(media_items.with_token(item, token, now) if keep else item)
            else:
                failures.append(f"{kind} {source[:100]}: {reason}")
                result.append(item)
    return result, failures


def _parse(raw: str):
    import json
    try:
        media = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return media if isinstance(media, list) else None


async def run_pass(bot, db, session_factory=aiohttp.ClientSession) -> Counter:
    """Один проход. Возвращает счётчики (их же пишет в лог, если была работа)."""
    stats = Counter()
    now = time.time()
    for post_id in [k for k, t in _failed_at.items() if now - t > RETRY_AFTER_SECONDS]:
        del _failed_at[post_id]

    todo = []
    for post in db.get_posts_for_preload():
        if post["id"] in _failed_at:
            continue
        media = _parse(post["media_urls"])
        photos = config.folder_enabled(media_items.PHOTO_SWITCH, post["folder_id"])
        if media and any(media_items.needs_upload(m, now, photos) for m in media):
            todo.append((post, media, photos))
            if len(todo) == POSTS_PER_PASS:
                break
    if not todo:
        return stats

    started = time.monotonic()
    async with session_factory() as session:
        for post, media, photos in todo:
            failed_before = stats["photo_failed"] + stats["video_failed"]
            new_media = await preload_media(bot, session, media, stats, photos)
            if stats["photo_failed"] + stats["video_failed"] > failed_before:
                _failed_at[post["id"]] = now
            if new_media == media:
                continue
            if db.replace_post_media(post["id"], post["media_urls"], new_media):
                stats["posts"] += 1
            else:
                stats["conflicts"] += 1          # медиа поменяли, пока шла загрузка
    stats["seconds"] = round(time.monotonic() - started)
    log.info("[MEDIA_PRELOAD] " + " ".join(f"{k}={stats[k]}" for k in (
        "posts", "photo_ok", "photo_failed", "video_ok", "video_failed", "conflicts", "seconds")))
    return stats
