# utils/media_items.py
"""
Элементы списка медиа поста и правило срока токенов MAX (#48).

Медиа поста (posts.media_urls, scheduled_posts.media_list) - JSON-список.
Элемент бывает:
  "https://..."                      фото ссылкой (VK, RSS): MAX скачивает его
                                     сам в момент отправки - это медленно;
  "<токен>"                          фото, загруженное в MAX (TG, редактор);
  {"type": "photo", "url", "token", "token_at"}
                                     фото ссылкой, заранее загруженное в MAX;
  {"type": "video", "path"}          видеофайл на диске (TG, VK);
  {"type": "video", "path", "token", "token_at"}
                                     он же, заранее загруженный в MAX;
  {"type": "video", "token"}         видео без файла - прислано админом в
                                     редакторе поста. Старые записи редактора
                                     хранили токен в "id", он читается так же.

Правило срока одно на всё. Токен рядом с исходником (ссылкой или файлом)
используется, пока он моложе TOKEN_TTL; старше - бот берёт исходник. Сколько
живут токены MAX, документация не говорит; видео проверено на 15 часах (#35),
а на случай, если токен умрёт раньше, отправка один раз повторяется с
исходников (post_sender.send_with_media). Токен без исходника заменить нечем,
он используется всегда, как и раньше.
"""
import time

TOKEN_TTL = 24 * 3600

# Заранее загруженные токены фото выключены 02.10.2026: пост 1800545
# (Воронеж) ушёл в канал с двумя серыми прямоугольниками вместо фото, хотя
# токенам было несколько часов. MAX принял сообщение без ошибки, поэтому
# повтор из исходника не сработал. Пока причина не найдена, фото снова уходят
# ссылкой (как до #54), а фоновая загрузка берёт только видео. Сохранённые
# токены фото не используются; ссылка лежит рядом с ними, данные не меняются.
# Включать обратно - только с проверкой, что токен действительно показывается.
PHOTO_TOKENS = False


def is_video(item) -> bool:
    return isinstance(item, dict) and item.get("type") == "video"


def is_photo_url(item) -> bool:
    return isinstance(item, str) and item.startswith(("http://", "https://"))


def source_of(item) -> str | None:
    """Откуда загрузить заново: ссылка фото или путь к видео. None - неоткуда."""
    if is_photo_url(item):
        return item
    if isinstance(item, dict):
        if is_video(item):
            return item.get("path") or None
        if item.get("type") == "photo":
            return item.get("url") or None
    return None


def _stored_token(item) -> str | None:
    if isinstance(item, str):
        return None if is_photo_url(item) else (item or None)
    if not isinstance(item, dict):
        return None
    if item.get("token"):
        return item["token"]
    if is_video(item) and not item.get("path"):
        return item.get("id") or None
    return None


def token_age(item, now: float | None = None) -> float | None:
    """Возраст токена, который может протухнуть (лежит рядом с исходником).
    None - такого токена нет."""
    if not (isinstance(item, dict) and source_of(item) and item.get("token")):
        return None
    return (now or time.time()) - float(item.get("token_at") or 0)


def _photo_with_source(item) -> bool:
    return is_photo_url(item) or (isinstance(item, dict) and item.get("type") == "photo")


def usable_token(item, now: float | None = None) -> str | None:
    """Токен, который можно отправить прямо сейчас, или None."""
    if not PHOTO_TOKENS and _photo_with_source(item):
        return None
    token = _stored_token(item)
    if not token:
        return None
    if source_of(item) is None:
        return token                      # исходника нет - токен постоянный
    return token if token_age(item, now) < TOKEN_TTL else None


def needs_upload(item, now: float | None = None) -> bool:
    """Есть исходник, но нет свежего токена - работа для фоновой загрузки."""
    if not PHOTO_TOKENS and _photo_with_source(item):
        return False
    return source_of(item) is not None and usable_token(item, now) is None


def with_token(item, token: str, now: float | None = None) -> dict:
    """Элемент с новым токеном. Исходник сохраняется, чтобы загрузить заново,
    когда токен устареет."""
    stamp = now or time.time()
    if is_video(item):
        return {**item, "token": token, "token_at": stamp}
    return {"type": "photo", "url": source_of(item), "token": token, "token_at": stamp}
