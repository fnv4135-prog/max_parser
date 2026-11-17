"""
VK Parser — парсинг групп через VK API.
Фото берутся ссылками, видео - описанием из вложения; скачивает его
utils/vk_video.py уже для нового поста (#24).
"""

import asyncio
import aiohttp
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional
import logging

from bots_core import sources as address_book
from bots_core import vk_identity
from utils import clock
from utils.vk_video import video_ref

logger = logging.getLogger(__name__)

# Коды ошибок VK API, на которые реагирует бот (#22). 6 - больше 3 запросов в
# секунду: проходит через секунду-другую, поэтому ждём и повторяем. 29 - суточная
# квота метода на ключ исчерпана: до сброса квоты любой запрос этого метода
# вернёт ту же ошибку, повторять бессмысленно.
ERROR_TOO_MANY_PER_SECOND = 6
ERROR_DAILY_QUOTA = 29
# Отказ по группе: 15 - доступ к стене закрыт, 100 - группы нет
ERROR_ACCESS_DENIED = 15
ERROR_BAD_PARAMETER = 100
BOT_NAME = "max_parser"                  # кто записал в общую книжку групп


@dataclass
class VKPost:
    """Структура поста из ВК"""
    post_id: str
    title: str
    text: str
    url: str
    author: str
    author_url: str
    published_at: Optional[datetime]
    image_url: Optional[str]  # первое фото (для обратной совместимости)
    media_urls: List[str] = None  # все медиа (фото + видео)
    source: str = "vk"
    video: Optional[dict] = None  # описание видео из вложения, качается позже (utils/vk_video.py)
    text_raw: str = ""  # текст до очистки (posts.text_raw, #53)

    def __post_init__(self):
        if self.media_urls is None:
            self.media_urls = [self.image_url] if self.image_url else []


class VKParser:
    """Парсер групп ВКонтакте через API с локальным сохранением фото и видео"""

    API_URL = "https://api.vk.ru/method"
    API_VERSION = "5.131"

    def __init__(self, token: str, media_path: str = "media/vk"):
        self.token = token
        self.media_path = media_path
        self.session: Optional[aiohttp.ClientSession] = None

        Path(self.media_path).mkdir(parents=True, exist_ok=True)

    async def __aenter__(self):
        self.session = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *args):
        if self.session:
            await self.session.close()

    async def _api_call(self, method: str, params: dict, retries: int = 3) -> tuple:
        """Вызов VK API. Возвращает (result, None) или (None, код ошибки).

        Единственное место, где запрос повторяется (#22): сетевой сбой и
        ошибка 6 - до retries попыток с паузой; любая другая ошибка VK
        отдаётся сразу, потому что повтор вернёт её же и только потратит
        квоту. Код ошибки - тот, что был на последней попытке: "network"
        или 6, если и она не прошла."""
        params["access_token"] = self.token
        params["v"] = self.API_VERSION

        url = f"{self.API_URL}/{method}"

        last_error = "network"
        for attempt in range(retries):
            last_attempt = attempt == retries - 1
            try:
                async with self.session.get(url, params=params, timeout=30) as resp:
                    data = await resp.json()

                    if "error" in data:
                        error = data["error"]
                        error_code = error.get('error_code')

                        if error_code == ERROR_TOO_MANY_PER_SECOND:
                            last_error = error_code
                            if last_attempt:
                                break
                            wait_time = 1.5 * (attempt + 1)
                            logger.warning(f"VK rate limit, жду {wait_time} сек...")
                            await asyncio.sleep(wait_time)
                            continue

                        logger.error(f"VK API ошибка: {error_code} - {error.get('error_msg')}")
                        return None, error_code

                    return data.get("response"), None
            except Exception as e:
                logger.error(f"Ошибка запроса VK API: {e}")
                last_error = "network"
                if not last_attempt:
                    await asyncio.sleep(1)

        return None, last_error

    async def _resolve_group(self, screen_name: str):
        """groups.getById и запись в общую книжку групп ядра."""
        result, err_code = await self._api_call("groups.getById", {"group_id": screen_name})
        if result:
            vk_identity.save_resolved_group(screen_name, result[0]["id"], result[0].get("name"), BOT_NAME)
            return result[0], err_code
        return None, err_code

    async def get_group_info(self, group_id: str):
        """Номер и имя группы. Сначала общая книжка групп ядра (её же ведёт
        news_parser): номер группы не меняется, и запрос к VK нужен только для
        новой группы - один запрос на источник вместо двух (#23, часть 3)."""
        screen_name = address_book.parse("vk", group_id).key
        cached = vk_identity.get_cached_group(screen_name)
        if cached:
            return {"id": cached.group_id, "name": cached.name or screen_name, "cached": True}, None
        return await self._resolve_group(screen_name)

    async def _wall(self, owner_id: int, count: int):
        # Повторы - только внутри _api_call (#22): раньше здесь был второй
        # цикл на 3 попытки при любой ошибке, и сетевой сбой давал до 9
        # запросов, а ошибка 15 - три одинаковых отказа.
        return await self._api_call("wall.get", {"owner_id": owner_id, "count": count, "filter": "owner"})

    async def get_wall_posts(self, group_id: str, count: int = 20) -> tuple:
        screen_name = address_book.parse("vk", group_id).key

        group_info, info_err = await self.get_group_info(screen_name)
        if not group_info:
            logger.warning(f"VK: группа {group_id} недоступна, пропускаем")
            return [], info_err

        owner_id = -group_info["id"]
        group_name = group_info.get("name", screen_name)

        result, err_code = await self._wall(owner_id, count)
        if result is None and err_code in (ERROR_ACCESS_DENIED, ERROR_BAD_PARAMETER) and group_info.get("cached"):
            # Номер из книжки: короткое имя могли отдать другой группе. Отказ
            # засчитывается только после проверки имени у VK.
            fresh, fresh_err = await self._resolve_group(screen_name)
            if not fresh:
                return [], fresh_err
            if fresh["id"] != group_info["id"]:
                owner_id, group_name = -fresh["id"], fresh.get("name", screen_name)
                result, err_code = await self._wall(owner_id, count)
        if result is None:
            logger.error(f"VK: не удалось получить посты для {group_id}: {err_code}")
            return [], err_code

        if not result or "items" not in result:
            return [], None

        posts = []
        for item in result["items"]:
            post = await self._item_to_post(item, group_name, screen_name)
            if post:
                posts.append(post)

        return posts, None

    async def _item_to_post(self, item: dict, group_name: str, group_screen_name: str) -> Optional[VKPost]:
        """Конвертируем item VK в VKPost со скачиванием фото и видео"""
        try:
            post_id = f"vk_{item['owner_id']}_{item['id']}"
            text = item.get("text", "")
            title = text.split("\n")[0][:100] if text else "Без заголовка"
            url = f"https://vk.com/wall{item['owner_id']}_{item['id']}"
            pub_date = clock.from_timestamp(item["date"]) if "date" in item else None

            # Пропускаем репосты без текста
            attachments = item.get("attachments", [])
            if not text and "copy_history" in item:
                return None

            # Фото — до 9 штук (оставляем место для одного видео)
            media_urls = []
            photo_idx = 0
            for att in attachments:
                if att["type"] == "photo":
                    sizes = att["photo"].get("sizes", [])
                    if sizes:
                        sizes.sort(key=lambda x: x.get("width", 0), reverse=True)
                        remote_url = sizes[0].get("url")
                        if remote_url:
                            media_urls.append(remote_url)
                            photo_idx += 1
                            if len(media_urls) >= 9:
                                break

            # Видео - первое найденное. Здесь не качаем и не спрашиваем API:
            # только запоминаем описание из вложения. Скачивание - в
            # scheduler/jobs.py и только для нового поста (#24).
            video = next((video_ref(att["video"]) for att in attachments if att["type"] == "video"), None)

            # image_url — первый элемент (строка или path из dict)
            image_url = None
            if media_urls:
                first = media_urls[0]
                image_url = first.get('path') if isinstance(first, dict) else first

            from utils.text_cleaner import Source, clean_text, is_ad_post
            if is_ad_post(text):
                return None
            text_raw = text
            # Источник: по номеру группы очиститель узнаёт подборку ссылок на её
            # посты, по названию - строку-подпись с ним (bots-core v0.4.0).
            text = clean_text(text, Source(str(item['owner_id']), group_name))
            if not text and not media_urls and not video:
                return None

            return VKPost(
                    post_id=post_id,
                    title=title,
                    text=text[:10000],
                    url=url,
                    author=group_name,
                    author_url=f"https://vk.com/{group_screen_name}",
                    published_at=pub_date,
                    image_url=image_url,
                    media_urls=media_urls,
                    video=video,
                    text_raw=text_raw[:10000],
                )
        except Exception as e:
            logger.error(f"Ошибка конвертации VK поста: {e}")
            return None

    async def parse_multiple_groups(self, groups: List[str], posts_per_group: int = 10) -> List[VKPost]:
        all_posts = []
        for group in groups:
            try:
                posts, _ = await self.get_wall_posts(group, posts_per_group)
                all_posts.extend(posts)
                await asyncio.sleep(1.0)
            except Exception as e:
                logger.error(f"✗ {group}: ошибка - {e}")
        return all_posts
