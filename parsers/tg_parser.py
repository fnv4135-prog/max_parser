import asyncio
import logging
import os
import hashlib
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

import aiohttp
sys.path.insert(0, "/root/bots/shared")
import tg_identity  # noqa: E402 - общая книжка идентичности каналов (news_parser + max_parser)

from telethon import TelegramClient
from telethon.errors import ChannelPrivateError, FloodWaitError, RPCError
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest
from telethon.tl.types import Channel, Message, DocumentAttributeVideo, InputPeerChannel

from database import db
from utils import clock

logger = logging.getLogger(__name__)

_tg_client: Optional["TelegramClient"] = None
_tg_lock = asyncio.Lock()
_tg_parse_lock = asyncio.Lock()
_entity_cache: dict = {}

# Каналы по ссылкам-приглашениям (#38). CheckChatInviteRequest ограничен общим
# на аккаунт лимитом: после FloodWait любое приглашение получает тот же отказ
# до одного и того же момента (02.10: 8 отказов с разными ожиданиями кончились
# в 15:46:24). Поэтому пауза общая на все приглашения, а найденные каналы
# хранятся в базе (tg_invite_peers) и читаются без проверки приглашения.
INVITE_RECHECK = timedelta(hours=24)    # не сработавшее приглашение - не чаще
_invite_flood_until: Optional[datetime] = None

# Локальный tg_flood_wait.json выведен из употребления 15.09 - все паузы
# теперь пишутся/читаются из общей книжки идентичности (tg_identity),
# общей с news_parser (один номер телефона на оба бота). На момент
# переноса все 186 записей в JSON были уже просрочены - переносить было
# нечего, см. /root/bots/shared/migrate_flood_wait_from_max.py


async def get_tg_client(api_id: int, api_hash: str, phone: str,
                         session_name: str = "parser_session") -> "TelegramClient":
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
    text_raw: str = ""  # текст до очистки (posts.text_raw, #53)

    def __post_init__(self):
        if self.media_urls is None:
            self.media_urls = [self.image_url] if self.image_url else []


@dataclass
class TgCycleStats:
    """Счётчики одного цикла Telegram (#23) для строки [TG_CYCLE]."""
    messages: int = 0          # сообщений прочитано из каналов
    known: int = 0             # постов уже в базе: медиа не трогали
    photos: int = 0            # фото скачано из Telegram и загружено в MAX
    photo_seconds: float = 0.0
    videos: int = 0            # видео скачано (без взятых из кеша на диске)
    video_seconds: float = 0.0


# Исход чтения одного источника для строки [TG_CYCLE]
_INVITE_TO_OUTCOME = {"cached": "ok", "resolved": "ok", "dead": "dead", "dead_skipped": "dead",
                      "flood": "flood", "waiting": "waiting", "network": "network"}


def _error_kind(error: Exception) -> str:
    if isinstance(error, (ConnectionError, OSError, asyncio.TimeoutError)):
        return "network"
    if isinstance(error, ChannelPrivateError) or "not part of" in str(error):
        return "not_member"
    return "other"


def _invite_hash(username: str) -> Optional[str]:
    """'joinchat/HASH' или '+HASH' -> HASH; обычный username -> None."""
    if username.startswith("joinchat/"):
        return username.split("/")[-1]
    if username.startswith("+"):
        return username[1:]
    return None


def _parse_db_time(value) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value)[:19])


class TelegramParser:
    def __init__(self, api_id: int, api_hash: str, phone: str,
                 session_name: str = "parser_session",
                 media_path: str = None,
                 video_path: str = None,
                 bot=None):
        self.api_id = api_id
        self.api_hash = api_hash
        self.phone = phone
        self.session_name = session_name
        self.media_path = media_path
        self.video_path = video_path or media_path  # куда класть видео
        self.bot = bot
        self.client: Optional[TelegramClient] = None
        # канал по приглашению -> cached | resolved | dead | dead_skipped |
        # flood | waiting | network; за один цикл (#38)
        self.invite_outcomes: dict = {}
        self.stats = TgCycleStats()
        # исход последнего get_channel_posts: ok | waiting | flood | dead |
        # not_member | network | other (#23)
        self.outcome: Optional[str] = None

    async def __aenter__(self):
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
        started = time.monotonic()
        try:
            return await self._photo_token(message)
        finally:
            self.stats.photos += 1
            self.stats.photo_seconds += time.monotonic() - started

    async def _photo_token(self, message):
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

        photos = payload.get('photos')
        if isinstance(photos, dict):
            first = next(iter(photos.values()), None)
            if isinstance(first, dict) and first.get('token'):
                logger.info("[TG] Фото загружено, token получен")
                return first['token']

        logger.error(f"[TG] Неожиданная структура payload: {payload}")
        return None

    async def _download_message_video(self, message, post_id: str, idx: int = 0,
                                       max_duration: int = 90, max_size_mb: int = 50) -> Optional[str]:
        """Скачивает видео из TG-сообщения локально. Возвращает путь или None."""
        if not message.video and not (
            message.document and getattr(message.document, 'mime_type', '').startswith('video')
        ):
            return None
        try:
            video = message.video or message.document
            if not video:
                return None

            duration = None
            for attr in getattr(video, 'attributes', []):
                if isinstance(attr, DocumentAttributeVideo):
                    duration = attr.duration
                    break

            size = getattr(video, 'size', None)
            if duration and duration > max_duration:
                logger.info(f"TG видео слишком длинное: {int(duration)}с > {max_duration}с")
                return None
            if size and size > max_size_mb * 1024 * 1024:
                logger.info(f"TG видео слишком большое: {size // 1024 // 1024}MB > {max_size_mb}MB")
                return None

            save_dir = self.video_path or self.media_path or "media/telegram_video"
            Path(save_dir).mkdir(parents=True, exist_ok=True)

            file_hash = hashlib.md5(f"{post_id}_video_{idx}".encode()).hexdigest()[:12]
            existing = next((
                os.path.join(save_dir, f) for f in os.listdir(save_dir)
                if f.startswith(file_hash)
            ), None)
            if existing:
                return os.path.abspath(existing)

            file_prefix = os.path.join(save_dir, file_hash)
            logger.info(f"TG: скачиваю видео {int(duration or 0)}с для {post_id}...")
            started = time.monotonic()
            try:
                downloaded = await self.client.download_media(message.media, file=file_prefix)
            finally:
                self.stats.videos += 1
                self.stats.video_seconds += time.monotonic() - started
            if downloaded:
                actual_size = os.path.getsize(downloaded)
                if actual_size < 50 * 1024:
                    logger.warning(
                        f"TG видео для {post_id} скачалось не полностью "
                        f"({actual_size} байт < 50KB) -- отбрасываем, удаляем огрызок"
                    )
                    try:
                        os.remove(downloaded)
                    except OSError:
                        pass
                    return None
                logger.info(f"TG: видео скачано {os.path.basename(downloaded)}")
                return os.path.abspath(downloaded)
        except Exception as e:
            logger.warning(f"Не удалось скачать TG видео: {e}")
        return None

    async def _message_to_post(self, message: Message, channel_name: str, channel_username: str) -> Optional[TGPost]:
        try:
            if not message.text and not message.media and not message.photo:
                return None

            text = message.text or message.message or ""
            from utils.text_cleaner import clean_text, is_ad_post
            if is_ad_post(text):
                return None
            text_raw = text
            text = clean_text(text)
            title = text.split("\n")[0][:100] if text else "Медиа"
            url = f"https://t.me/{channel_username}/{message.id}"
            post_id = f"tg_{channel_username}_{message.id}"

            media_urls = []

            # Фото
            if message.photo:
                token = await self._download_and_upload_photo(message, channel_username)
                if token:
                    media_urls.append(token)
                else:
                    logger.warning(f"Не удалось получить фото для поста {post_id}")

            # Видео
            if message.video or (message.document and getattr(message.document, 'mime_type', '').startswith('video')):
                video_path = await self._download_message_video(message, post_id, 0)
                if video_path:
                    media_urls.append({'type': 'video', 'path': video_path})

            image_url = None
            if media_urls:
                first = media_urls[0]
                image_url = first.get('path') if isinstance(first, dict) else first

            return TGPost(
                post_id=post_id,
                title=title,
                text=text[:10000],
                url=url,
                author=channel_name,
                author_url=f"https://t.me/{channel_username}",
                published_at=clock.to_utc(message.date) if message.date else None,
                image_url=image_url,
                media_urls=media_urls,
                text_raw=text_raw[:10000],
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
            from utils.text_cleaner import clean_text, is_ad_post
            if is_ad_post(text):
                return None
            text_raw = text
            text = clean_text(text)
            title = text.split("\n")[0][:100] if text else "Альбом"
            url = f"https://t.me/{channel_username}/{first.id}"
            post_id = f"tg_{channel_username}_{first.id}"

            media_urls = []

            # Фото из всех сообщений альбома (до 9 — оставляем место для видео)
            for msg in messages[:9]:
                if msg.photo:
                    token = await self._download_and_upload_photo(msg, channel_username)
                    if token:
                        media_urls.append(token)

            # Видео из альбома — первое найденное
            for i, msg in enumerate(messages):
                if msg.video or (msg.document and getattr(msg.document, 'mime_type', '').startswith('video')):
                    video_path = await self._download_message_video(msg, post_id, i)
                    if video_path:
                        media_urls.append({'type': 'video', 'path': video_path})
                    break

            if not text and not media_urls:
                return None

            image_url = None
            if media_urls:
                first_media = media_urls[0]
                image_url = first_media.get('path') if isinstance(first_media, dict) else first_media

            return TGPost(
                post_id=post_id,
                title=title,
                text=text[:10000],
                url=url,
                author=channel_name,
                author_url=f"https://t.me/{channel_username}",
                published_at=clock.to_utc(first.date) if first.date else None,
                image_url=image_url,
                media_urls=media_urls,
                text_raw=text_raw[:10000],
            )
        except Exception as e:
            logger.error(f"Ошибка конвертации альбома: {e}")
            return None

    async def _get_entity(self, username: str):
        """Холодный резолв по username через in-memory кеш процесса. Приглашения
        идут отдельно (_invite_posts)."""
        cache_key = username.strip().lstrip('@')
        if cache_key in _entity_cache:
            return _entity_cache[cache_key]
        entity = await self.client.get_entity(username)
        _entity_cache[cache_key] = entity
        return entity

    async def _invite_posts(self, channel: str, invite_hash: str, limit: int):
        """Канал по приглашению (#38): из базы - напрямую; иначе одна проверка
        приглашения, найденный канал запоминается. Итог по каналу - в
        self.invite_outcomes[channel], из них задача пишет строку [TG_INVITE].
        Возвращает (посты, был ли FloodWait), как get_channel_posts."""
        global _invite_flood_until
        now = clock.utc_now()
        known = db.get_tg_invite(invite_hash)

        if known and known["peer_id"]:
            peer = InputPeerChannel(channel_id=known["peer_id"], access_hash=known["access_hash"])
            try:
                posts = await self._collect_posts(peer, known["title"] or channel, str(known["peer_id"]), limit)
                self.invite_outcomes[channel] = "cached"
                return posts, False
            except FloodWaitError as e:
                logger.error(f"Ошибка парсинга {channel}: FloodWait {e.seconds}с при чтении")
                self.invite_outcomes[channel] = "flood"
                return [], True
            except (ConnectionError, OSError) as e:
                logger.error(f"Ошибка парсинга {channel}: сеть: {e}")
                self.invite_outcomes[channel] = "network"
                return [], False
            except Exception as e:
                # исключили из канала, канал удалён: проверяем приглашение заново
                logger.warning(f"[TG_INVITE] {channel}: сохранённый канал не читается ({e}), проверяем приглашение")
                db.forget_tg_invite(invite_hash)
                known = None

        if known and known["failed_at"] and now - _parse_db_time(known["failed_at"]) < INVITE_RECHECK:
            self.invite_outcomes[channel] = "dead_skipped"
            return [], False

        if _invite_flood_until and now < _invite_flood_until:
            self.invite_outcomes[channel] = "waiting"
            return [], False

        try:
            entity = await self.client.get_entity(f"https://t.me/joinchat/{invite_hash}")
        except FloodWaitError as e:
            _invite_flood_until = now + timedelta(seconds=e.seconds)
            logger.error(f"Ошибка парсинга {channel}: FloodWait {e.seconds}с при проверке приглашения, "
                         f"приглашения не проверяются до {_invite_flood_until:%H:%M:%S} UTC")
            self.invite_outcomes[channel] = "flood"
            return [], True
        except (RPCError, ValueError) as e:
            # не подписаны, приглашение истекло или не найдено: ответ Telegram,
            # а не сбой - перепроверим через INVITE_RECHECK
            logger.error(f"Ошибка парсинга {channel}: {e}")
            db.mark_tg_invite_failed(invite_hash, str(e))
            self.invite_outcomes[channel] = "dead"
            return [], False
        except Exception as e:
            logger.error(f"Ошибка парсинга {channel}: {e}")
            self.invite_outcomes[channel] = "network"
            return [], False

        if not isinstance(entity, Channel):
            logger.warning(f"{channel} — не канал")
            db.mark_tg_invite_failed(invite_hash, "не канал")
            self.invite_outcomes[channel] = "dead"
            return [], False
        db.save_tg_invite(invite_hash, entity.id, entity.access_hash, entity.title)
        self.invite_outcomes[channel] = "resolved"
        return await self._collect_posts(entity, entity.title, entity.username or str(entity.id), limit), False

    async def get_channel_posts(self, channel: str, limit: int = 20):
        """Резолвинг username вынесен в общую книжку идентичности (tg_identity),
        общую с news_parser - оба живут под одним номером телефона, значит
        access_hash, полученный одним, действителен и для другого. Порядок:
        1) invite-ссылки - как раньше, через _get_entity, не участвуют в
        общей книжке; 2) уже был FloodWait по каналу - пропускаем без сети;
        3) канал уже в книжке - строим InputPeerChannel локально, без
        ResolveUsernameRequest; 4) холодный резолв - как раньше, но
        результат сохраняем в общую книжку на оба бота сразу."""
        username = self._extract_channel_username(channel)

        invite_hash = _invite_hash(username)
        if invite_hash:
            result = await self._invite_posts(channel, invite_hash, limit)
            self.outcome = _INVITE_TO_OUTCOME.get(self.invite_outcomes.get(channel), "other")
            return result

        if tg_identity.is_in_flood_wait(username):
            self.outcome = "waiting"
            return [], False

        cached = tg_identity.get_cached_peer(username)
        if cached:
            peer = InputPeerChannel(channel_id=cached.peer_id, access_hash=cached.access_hash)
            try:
                posts = await self._collect_posts(peer, cached.title or username, username, limit)
                self.outcome = "ok"
                return posts, False
            except Exception as e:
                logger.warning(f"Кеш устарел для {channel}, холодный резолв: {e}")
                tg_identity.delete_cached_peer(username)

        try:
            entity = await self._get_entity(username)
            if not isinstance(entity, Channel):
                logger.warning(f"{channel} — не канал")
                self.outcome = "other"
                return [], False
            tg_identity.bump_daily_budget()
            tg_identity.save_resolved(username, entity.id, entity.access_hash, entity.title, resolved_by="max_parser")
            posts = await self._collect_posts(entity, entity.title, entity.username or str(entity.id), limit)
            self.outcome = "ok"
            return posts, False
        except FloodWaitError as e:
            tg_identity.save_flood_wait(username, e.seconds, resolved_by="max_parser")
            logger.error(f"Ошибка парсинга {channel}: FloodWait {e.seconds}с при резолве")
            self.outcome = "flood"
            return [], True
        except Exception as e:
            logger.error(f"Ошибка парсинга {channel}: {e}")
            self.outcome = _error_kind(e)
            return [], False

    async def _collect_posts(self, entity, channel_name: str, channel_username: str, limit: int) -> List[TGPost]:
        """Сбор и группировка сообщений в посты. entity может быть полным
        Channel (холодный резолв) или InputPeerChannel (из книжки
        идентичности) - iter_messages принимает оба одинаково.

        Возвращает только НОВЫЕ посты (#23). Раньше фото каждого прочитанного
        сообщения скачивалось и загружалось в MAX, видео скачивалось, и лишь
        потом задача отбрасывала уже известные посты: каждый цикл заново
        обрабатывал медиа почти всех постов всех каналов, и цикл шёл дольше
        часа. Теперь пост, уже лежащий в базе, пропускается до медиа.

        Какие посты берутся, не изменилось: как и раньше, это `limit` самых
        свежих постов канала; известные из них считаются в этот лимит, но не
        возвращаются (задача всё равно их не добавляла)."""
        all_messages = []
        async for msg in self.client.iter_messages(entity, limit=limit * 3):
            all_messages.append(msg)
        self.stats.messages += len(all_messages)

        albums = {}
        units = []                                   # (дата поста, сообщения поста)
        for msg in all_messages:
            if msg.grouped_id:
                albums.setdefault(msg.grouped_id, []).append(msg)
            else:
                units.append([msg])
        for group_msgs in albums.values():
            group_msgs.sort(key=lambda m: m.id)
            units.append(group_msgs)
        units.sort(key=lambda msgs: clock.to_utc(msgs[0].date) if msgs[0].date else datetime.min,
                   reverse=True)

        posts = []
        taken = 0
        for msgs in units:
            if taken >= limit:
                break
            if db.post_exists(f"tg_{channel_username}_{msgs[0].id}"):
                self.stats.known += 1
                taken += 1
                continue
            if msgs[0].grouped_id:
                post = await self._album_to_post(msgs, channel_name, channel_username)
            else:
                post = await self._message_to_post(msgs[0], channel_name, channel_username)
            if post:
                posts.append(post)
                taken += 1
        return posts

    async def parse_multiple_channels(self, channels: List[str], posts_per_channel: int = 10) -> List[TGPost]:
        all_posts = []
        for channel in channels:
            try:
                posts, _ = await self.get_channel_posts(channel, posts_per_channel)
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
