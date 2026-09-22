import asyncio
import logging
import os
import json
import hashlib
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional

import aiohttp
from telethon import TelegramClient
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest
from telethon.tl.types import Channel, Message

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Синглтон TelegramClient — один на весь процесс.
# Решает "database is locked": Telethon пишет в parser_session.session,
# и два одновременных TelegramClient с одним session_name вызывают deadlock.
# ---------------------------------------------------------------------------
_tg_client: Optional["TelegramClient"] = None
_tg_lock = asyncio.Lock()          # защита от гонки при инициализации
_tg_parse_lock = asyncio.Lock()    # только один парсинг TG одновременно


async def get_tg_client(api_id: int, api_hash: str, phone: str,
                         session_name: str = "parser_session") -> "TelegramClient":
    """Возвращает переиспользуемый TelegramClient, создаёт при первом вызове."""
    global _tg_client
    async with _tg_lock:
        if _tg_client is None or not _tg_client.is_connected():
            logger.info("TG: создаём новый клиент...")
            _tg_client = TelegramClient(session_name, api_id, api_hash)
            await _tg_client.connect()
            if not await _tg_client.is_user_authorized():
                logger.warning("⚠️ Telegram: требуется авторизация")
                await _tg_client.start(phone=phone)
                logger.info("✅ Telegram: авторизация успешна")
            else:
                logger.info("✅ Telegram: сессия активна (переиспользуем)")
        return _tg_client


@dataclass
class TGPost:
    post_id: str
    title: str
    text: str
    url: str
    author: str
    author_url: str
    published_at: Optional[datetime]
    image_url: Optional[str]
    media_urls: List[str] = None
    source: str = "telegram"

    def __post_init__(self):
        if self.media_urls is None:
            self.media_urls = [self.image_url] if self.image_url else []


class TelegramParser:
    """
    Парсер Telegram каналов через Telethon.
    Использует синглтон TelegramClient (_tg_client) — одно подключение
    на весь процесс, защищённое asyncio.Lock от параллельных парсингов.
    """

    def __init__(self, api_id: int, api_hash: str, phone: str,
                 session_name: str = "parser_session",
                 media_path: str = None,
                 bot=None):
        self.api_id = api_id
        self.api_hash = api_hash
        self.phone = phone
        self.session_name = session_name
        self.bot = bot
        self.client: Optional[TelegramClient] = None

    async def __aenter__(self):
        # Берём блокировку: пока один парсинг не завершится, второй ждёт
        await _tg_parse_lock.acquire()
        try:
            self.client = await get_tg_client(
                self.api_id, self.api_hash, self.phone, self.session_name
            )
        except Exception:
            _tg_parse_lock.release()
            raise
        return self

    async def __aexit__(self, *args):
        # Клиент НЕ закрываем — он живёт весь процесс
        self.client = None
        _tg_parse_lock.release()

    def _extract_channel_username(self, channel_input: str) -> str:
        channel_input = channel_input.replace("https://t.me/", "")
        channel_input = channel_input.replace("http://t.me/", "")
        channel_input = channel_input.replace("t.me/", "")
        channel_input = channel_input.replace("@", "")
        channel_input = channel_input.rstrip("/")
        return channel_input

    async def _upload_to_telegraph(self, file_path: str) -> Optional[str]:
        """
        Загружает изображение на Telegraph, возвращает HTTPS URL.
        """
        url = "https://telegra.ph/upload"
        try:
            with open(file_path, 'rb') as f:
                files = {'file': f}
                async with aiohttp.ClientSession() as session:
                    async with session.post(url, data=files) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            if isinstance(data, list) and len(data) > 0:
                                return "https://telegra.ph" + data[0]['src']
                        else:
                            text = await resp.text()
                            logger.error(f"Telegraph upload failed: {resp.status} {text}")
            return None
        except Exception as e:
            logger.error(f"_upload_to_telegraph error: {e}")
            return None

    async def _download_and_upload_photo(self, message, channel_username):
        fd, tmp_path = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        try:
            downloaded = await message.download_media(file=tmp_path)
            if not downloaded:
                return None
            payload = await self.bot.upload_image_file(tmp_path)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

        if not payload or not isinstance(payload, dict):
            logger.warning("[TG] upload_image_file вернул пустой payload")
            return None

        # MAX возвращает {"photos": {"<id>": {"token": "..."}}}
        photos = payload.get('photos')
        if isinstance(photos, dict):
            first = next(iter(photos.values()), None)
            if isinstance(first, dict) and first.get('token'):
                logger.info(f"[TG] Фото загружено, token получен")
                return first['token']

        logger.error(f"[TG] Неожиданная структура payload: {payload}")
        return None

    async def _message_to_post(self, message: Message, channel_name: str, channel_username: str) -> Optional[TGPost]:
        try:
            if not message.text and not message.media and not message.photo:
                return None

            text = message.text or message.message or ""
            title = text.split("\n")[0][:100] if text else "Медиа"
            url = f"https://t.me/{channel_username}/{message.id}"
            post_id = f"tg_{channel_username}_{message.id}"

            media_urls = []
            if message.photo:
                https_url = await self._download_and_upload_photo(message, channel_username)
                if https_url:
                    media_urls.append(https_url)
                else:
                    logger.warning(f"Не удалось получить фото для поста {post_id}")

            if message.video and text:
                text = text.rstrip() + "\n\n🎬 К посту прикреплено видео"

            image_url = media_urls[0] if media_urls else None
            return TGPost(
                post_id=post_id,
                title=title,
                text=text[:10000],
                url=url,
                author=channel_name,
                author_url=f"https://t.me/{channel_username}",
                published_at=message.date,
                image_url=image_url,
                media_urls=media_urls
            )
        except Exception as e:
            logger.error(f"Ошибка конвертации сообщения: {e}")
            return None

    async def _album_to_post(self, messages: List[Message], channel_name: str, channel_username: str) -> Optional[TGPost]:
        try:
            if not messages:
                return None
            first = messages[0]
            text = ""
            for m in messages:
                if m.text or m.message:
                    text = m.text or m.message
                    break
            title = text.split("\n")[0][:100] if text else "Альбом"
            url = f"https://t.me/{channel_username}/{first.id}"
            post_id = f"tg_{channel_username}_{first.id}"

            media_urls = []
            for msg in messages[:10]:
                if msg.photo:
                    https_url = await self._download_and_upload_photo(msg, channel_username)
                    if https_url:
                        media_urls.append(https_url)

            if not text and not media_urls:
                return None

            has_video = any(m.video for m in messages)
            if has_video and text:
                text = text.rstrip() + "\n\n🎬 К посту прикреплено видео"

            image_url = media_urls[0] if media_urls else None
            return TGPost(
                post_id=post_id,
                title=title,
                text=text[:10000],
                url=url,
                author=channel_name,
                author_url=f"https://t.me/{channel_username}",
                published_at=first.date,
                image_url=image_url,
                media_urls=media_urls
            )
        except Exception as e:
            logger.error(f"Ошибка конвертации альбома: {e}")
            return None

    async def get_channel_posts(self, channel: str, limit: int = 20) -> List[TGPost]:
        username = self._extract_channel_username(channel)
        try:
            if username.startswith("joinchat/"):
                invite_hash = username.split("/")[-1]
                entity = await self.client.get_entity(f"https://t.me/joinchat/{invite_hash}")
            else:
                entity = await self.client.get_entity(username)

            if not isinstance(entity, Channel):
                logger.warning(f"{channel} — не канал")
                return []

            channel_name = entity.title
            channel_username = entity.username or str(entity.id)

            all_messages = []
            async for msg in self.client.iter_messages(entity, limit=limit * 3):
                all_messages.append(msg)

            albums = {}
            singles = []
            for msg in all_messages:
                if msg.grouped_id:
                    albums.setdefault(msg.grouped_id, []).append(msg)
                else:
                    singles.append(msg)

            posts = []
            for msg in singles:
                post = await self._message_to_post(msg, channel_name, channel_username)
                if post:
                    posts.append(post)
            for group_msgs in albums.values():
                group_msgs.sort(key=lambda m: m.id)
                post = await self._album_to_post(group_msgs, channel_name, channel_username)
                if post:
                    posts.append(post)

            posts.sort(key=lambda p: p.published_at or datetime.min, reverse=True)
            return posts[:limit]
        except Exception as e:
            logger.error(f"Ошибка парсинга {channel}: {e}")
            return []

    async def parse_multiple_channels(self, channels: List[str], posts_per_channel: int = 10) -> List[TGPost]:
        all_posts = []
        for channel in channels:
            try:
                posts = await self.get_channel_posts(channel, posts_per_channel)
                all_posts.extend(posts)
                logger.info(f"✓ {channel}: {len(posts)} постов")
                await asyncio.sleep(0.5)
            except Exception as e:
                logger.error(f"✗ {channel}: ошибка - {e}")
        return all_posts

    async def join_channel(self, channel: str) -> bool:
        try:
            username = self._extract_channel_username(channel)
            if username.startswith("joinchat/"):
                invite_hash = username.split("/")[-1]
                await self.client(ImportChatInviteRequest(invite_hash))
            else:
                entity = await self.client.get_entity(username)
                await self.client(JoinChannelRequest(entity))
            logger.info(f"✅ Подписан на {channel}")
            return True
        except Exception as e:
            logger.error(f"❌ Не удалось подписаться на {channel}: {e}")
            return False