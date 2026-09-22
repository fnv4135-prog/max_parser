"""
VK Parser — парсинг групп через VK API
С поддержкой скачивания фото и видео локально
"""

import asyncio
import aiohttp
import hashlib
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional
import logging

logger = logging.getLogger(__name__)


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

    def __post_init__(self):
        if self.media_urls is None:
            self.media_urls = [self.image_url] if self.image_url else []


class VKParser:
    """Парсер групп ВКонтакте через API с локальным сохранением фото и видео"""

    API_URL = "https://api.vk.com/method"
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
        """Вызов VK API с обработкой rate limit. Возвращает (result, err_code)."""
        params["access_token"] = self.token
        params["v"] = self.API_VERSION

        url = f"{self.API_URL}/{method}"

        for attempt in range(retries):
            try:
                async with self.session.get(url, params=params, timeout=30) as resp:
                    data = await resp.json()

                    if "error" in data:
                        error = data["error"]
                        error_code = error.get('error_code')

                        if error_code == 6:
                            wait_time = 1.5 * (attempt + 1)
                            logger.warning(f"VK rate limit, жду {wait_time} сек...")
                            await asyncio.sleep(wait_time)
                            continue

                        logger.error(f"VK API ошибка: {error_code} - {error.get('error_msg')}")
                        return None, error_code

                    return data.get("response"), None
            except Exception as e:
                logger.error(f"Ошибка запроса VK API: {e}")
                if attempt < retries - 1:
                    await asyncio.sleep(1)
                    continue
                return None, None

        return None, None

    def _extract_group_id(self, group_url: str) -> str:
        group_url = group_url.replace("https://vk.com/", "")
        group_url = group_url.replace("https://vk.ru/", "")
        group_url = group_url.replace("vk.com/", "")
        group_url = group_url.replace("vk.ru/", "")
        group_url = group_url.rstrip("/")
        return group_url

    async def get_group_info(self, group_id: str):
        screen_name = self._extract_group_id(group_id)
        result, err_code = await self._api_call("groups.getById", {
            "group_id": screen_name,
            "fields": "description,members_count"
        })
        if result and len(result) > 0:
            return result[0], err_code
        return None, err_code

    async def _download_vk_video(self, owner_id: int, video_id: int, access_key: str,
                                  post_id: str, max_duration: int = 90, max_size_mb: int = 50) -> Optional[str]:
        """Скачивает видео из VK. Возвращает локальный путь или None."""
        try:
            videos_str = f"{owner_id}_{video_id}"
            params = {"videos": videos_str, "extended": 1}
            if access_key:
                params["access_key"] = access_key

            response, _err = await self._api_call("video.get", params)
            if not response:
                return None, err_code

            items = response.get("items", [])
            if not items:
                return None, err_code

            video = items[0]
            duration = video.get("duration", 0)
            if duration > max_duration:
                logger.info(f"VK видео слишком длинное: {duration}с > {max_duration}с")
                return None, err_code

            files = video.get("files", {})
            video_url = (files.get("mp4_480") or files.get("mp4_360") or
                         files.get("mp4_240") or files.get("mp4_144"))
            if not video_url:
                logger.info(f"VK видео: нет прямых ссылок для {post_id}")
                return None, err_code

            file_hash = hashlib.md5(f"{post_id}_vkvideo".encode()).hexdigest()[:12]
            existing = next((
                os.path.join(self.media_path, f)
                for f in os.listdir(self.media_path)
                if f.startswith(file_hash)
            ), None)
            if existing:
                return os.path.abspath(existing)

            file_path = os.path.join(self.media_path, f"{file_hash}.mp4")
            logger.info(f"VK: скачиваю видео {duration}с для {post_id}...")
            async with self.session.get(video_url, timeout=120) as resp:
                if resp.status != 200:
                    logger.warning(f"VK видео HTTP {resp.status}")
                    return None, err_code
                size = 0
                with open(file_path, 'wb') as f:
                    async for chunk in resp.content.iter_chunked(1024 * 1024):
                        size += len(chunk)
                        if size > max_size_mb * 1024 * 1024:
                            logger.warning(f"VK видео слишком большое: >{max_size_mb}MB")
                            os.remove(file_path)
                            return None, err_code
                        f.write(chunk)

            logger.info(f"VK: видео скачано {os.path.basename(file_path)}")
            return os.path.abspath(file_path)
        except Exception as e:
            logger.warning(f"Не удалось скачать VK видео: {e}")
            return None, err_code

    async def get_wall_posts(self, group_id: str, count: int = 20) -> List[VKPost]:
        screen_name = self._extract_group_id(group_id)

        group_info, info_err = await self.get_group_info(screen_name)
        if not group_info:
            logger.warning(f"VK: группа {group_id} недоступна, пропускаем")
            return [], info_err

        owner_id = -group_info["id"]
        group_name = group_info.get("name", screen_name)

        max_retries = 3
        for attempt in range(max_retries):
            result, err_code = await self._api_call("wall.get", {
                "owner_id": owner_id,
                "count": count,
                "filter": "owner"
            })

            if result is not None:
                break

            if attempt < max_retries - 1:
                logger.warning(f"VK: повторная попытка для {group_id} через 2 секунды...")
                await asyncio.sleep(2.0)
            else:
                logger.error(f"VK: не удалось получить посты для {group_id} после {max_retries} попыток")
                return [], None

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
            pub_date = datetime.fromtimestamp(item["date"]) if "date" in item else None

            # Пропускаем репосты без текста
            attachments = item.get("attachments", [])
            if not text and "copy_history" in item:
                return None, err_code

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

            # Видео — первое найденное, скачиваем
            for att in attachments:
                if att["type"] == "video":
                    v = att["video"]
                    video_path = await self._download_vk_video(
                        owner_id=v.get("owner_id"),
                        video_id=v.get("id"),
                        access_key=v.get("access_key", ""),
                        post_id=post_id
                    )
                    if video_path:
                        media_urls.append({'type': 'video', 'path': video_path})
                    break

            # image_url — первый элемент (строка или path из dict)
            image_url = None
            if media_urls:
                first = media_urls[0]
                image_url = first.get('path') if isinstance(first, dict) else first

            from utils.text_cleaner import clean_text, is_ad_post
            if is_ad_post(text):
                return None, err_code
            text = clean_text(text)
            if not text and not media_urls:
                return None, err_code

            return VKPost(
                    post_id=post_id,
                    title=title,
                    text=text[:10000],
                    url=url,
                    author=group_name,
                    author_url=f"https://vk.com/{group_screen_name}",
                    published_at=pub_date,
                    image_url=image_url,
                    media_urls=media_urls
                )
        except Exception as e:
            logger.error(f"Ошибка конвертации VK поста: {e}")
            return None, None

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
