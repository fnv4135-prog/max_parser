# utils/ad_media.py
"""
Медиа рекламы: один владелец формата для записи и чтения.

Реклама хранит не файлы, а токены MAX: файл загружен в MAX в тот момент, когда
админ прислал его боту. Поэтому вложения собираются из токенов напрямую, без
общего загрузчика utils/post_sender.py (тот работает с файлами новостей на диске).

Раньше формат записывал handlers/ad.py, а читал scheduler/jobs.py со своими
допущениями: видео уходило в загрузчик, который искал путь к файлу, и молча
пропадало из отложенной рекламы (#35). Теперь запись и чтение живут здесь.

В памяти (handlers/ad.py):  [{"type": "image" | "video", "token": "..."}]
В scheduled_posts.media_list: JSON [{"type": ..., "file_id": "..."}]
"""
import json
import logging

from max_api import attachment_image, attachment_video

log = logging.getLogger(__name__)


def to_attachments(media: list) -> list:
    """Вложения MAX из списка {"type", "token"}."""
    return [
        attachment_video(m["token"]) if m.get("type") == "video" else attachment_image(m["token"])
        for m in media
        if m.get("token")
    ]


def dump(media: list) -> str | None:
    """Список {"type", "token"} -> значение для scheduled_posts.media_list."""
    if not media:
        return None
    return json.dumps([{"type": m["type"], "file_id": m["token"]} for m in media])


def load(media_json: str | None) -> list:
    """scheduled_posts.media_list -> список {"type", "token"}.

    Кроме file_id понимает id, token и url: так записи, сделанные до #35, тоже
    читаются. Битый JSON не роняет отправку: реклама уйдёт текстом, в лог
    пишется ошибка.
    """
    if not media_json:
        return []
    try:
        items = json.loads(media_json)
    except (json.JSONDecodeError, TypeError):
        log.error(f"[AD] invalid media_list: {media_json!r}")
        return []
    media = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        token = item.get("file_id") or item.get("id") or item.get("token") or item.get("url")
        if token:
            media.append({"type": "video" if item.get("type") == "video" else "image", "token": token})
    return media
