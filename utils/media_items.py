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
import json
import time

import config

TOKEN_TTL = 24 * 3600

# Фото, загруженные в MAX заранее, управляются PHOTO_PRELOAD_FOLDERS в .env (#60):
#   - фоновая загрузка делает токены фото только для постов этих папок
#     (решает utils/media_preload, по folder_id поста);
#   - пустой переключатель - стоп-кран: токены фото не используются вообще,
#     даже уже сохранённые, фото уходят ссылкой. Отправка папку поста не
#     знает, поэтому стоп-кран общий, а не по папкам.
# История: 01.10 фото уходили в каналы серыми - скачивание обрезало большие
# файлы, а MAX принимает обрезанную картинку без ошибки (исправлено в
# media_preload._download). Токены, сделанные до исправления, старше TOKEN_TTL
# и сами не используются; если когда-нибудь срок станет дольше суток, их
# нужно отсечь отдельно.
PHOTO_SWITCH = "PHOTO_PRELOAD_FOLDERS"


def photo_tokens_on() -> bool:
    """Включены ли токены фото хотя бы для одной папки."""
    return bool(config.folder_switch(PHOTO_SWITCH))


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
    if _photo_with_source(item) and not photo_tokens_on():
        return None
    token = _stored_token(item)
    if not token:
        return None
    if source_of(item) is None:
        return token                      # исходника нет - токен постоянный
    return token if token_age(item, now) < TOKEN_TTL else None


def in_max(item, now: float | None = None) -> bool:
    """Элемент уже в MAX: токен без исходника или свежий токен рядом с
    исходником. Переключатель фото здесь не важен: он решает, отправлять ли
    токен (usable_token), а не есть ли он."""
    token = _stored_token(item)
    if not token:
        return False
    return source_of(item) is None or token_age(item, now) < TOKEN_TTL


def needs_upload(item, now: float | None = None, photos: bool = True) -> bool:
    """Есть исходник, но нет свежего токена - работа для фоновой загрузки.
    photos=False - фото не берутся (папка поста не в PHOTO_PRELOAD_FOLDERS)."""
    if _photo_with_source(item) and not (photos and photo_tokens_on()):
        return False
    return source_of(item) is not None and usable_token(item, now) is None


def with_token(item, token: str, now: float | None = None) -> dict:
    """Элемент с новым токеном. Исходник сохраняется, чтобы загрузить заново,
    когда токен устареет."""
    stamp = now or time.time()
    if is_video(item):
        return {**item, "token": token, "token_at": stamp}
    return {"type": "photo", "url": source_of(item), "token": token, "token_at": stamp}


# ---------------------------------------------------------------------------
# Выбор медиа админом (#81, срочные 1.1): «Ред. медиа» у срочной, слота плана
# и поста из /posts. Выбор - номера элементов полного списка медиа (с нуля, по
# порядку в посте); None - все. Сами элементы не копируются: фоновая загрузка
# продолжает менять их на токены MAX, а «Выбрать все» всегда возвращает
# исходное. Порядок медиа не меняется. Пустой список - только текст.
# ---------------------------------------------------------------------------

def load_pick(raw) -> list | None:
    """Выбор из базы (JSON-список номеров) или из памяти; None - все."""
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
    if not isinstance(raw, list):
        return None
    return sorted({i for i in raw if isinstance(i, int) and not isinstance(i, bool) and i >= 0})


def dump_pick(pick) -> str | None:
    return None if pick is None else json.dumps(sorted(set(pick)))


def apply_pick(items: list, pick) -> list:
    """Выбранные элементы в порядке поста. Номер за концом списка (медиа
    поста стало меньше) пропускается."""
    chosen = load_pick(pick)
    if chosen is None:
        return list(items)
    return [item for i, item in enumerate(items) if i in set(chosen)]


def toggle_pick(pick, total: int, key) -> list | None:
    """Нажатие на экране выбора: номер - поставить или снять галочку, "all" -
    выбрать все, "none" - снять все. Выбраны все - None: так выбор не
    отличается от поста, который не трогали."""
    chosen = set(range(total)) if load_pick(pick) is None else set(load_pick(pick)) & set(range(total))
    if key == "all":
        chosen = set(range(total))
    elif key == "none":
        chosen = set()
    elif isinstance(key, int) and 0 <= key < total:
        chosen ^= {key}
    return None if chosen == set(range(total)) else sorted(chosen)
