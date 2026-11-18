import asyncio
import logging
import os
import hashlib
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

import aiohttp
from bots_core import sources as address_book
from bots_core import telegram, tg_identity
from telethon import TelegramClient
from telethon.errors import ChannelInvalidError, ChannelPrivateError, FloodWaitError, PeerIdInvalidError, RPCError
from telethon.tl.types import Channel, Message, DocumentAttributeVideo, InputPeerChannel

from database import db
from utils import clock, video_rule
from utils.intake import Intake

logger = logging.getLogger(__name__)

_tg_client: Optional["TelegramClient"] = None
_tg_lock = asyncio.Lock()
_tg_parse_lock = asyncio.Lock()

# Каналы по ссылкам-приглашениям (#38). CheckChatInviteRequest ограничен общим
# на аккаунт лимитом: после FloodWait любое приглашение получает тот же отказ
# до одного и того же момента (02.10: 8 отказов с разными ожиданиями кончились
# в 15:46:24). Поэтому пауза общая на все приглашения, а найденные каналы
# хранятся в базе (tg_invite_peers) и читаются без проверки приглашения.
# Пауза - в общей книжке ядра (метод INVITE_METHOD): переживает перезапуск и
# видна news_parser (принцип 8; до bots-core v0.6.0 жила в памяти процесса).
INVITE_RECHECK = timedelta(hours=24)    # не сработавшее приглашение - не чаще
INVITE_METHOD = "check_invite"
BOT_NAME = "max_parser"                 # кто записал в общую книжку


async def _connect(client: "TelegramClient", phone: str) -> None:
    await client.connect()
    if not await client.is_user_authorized():
        logger.warning("⚠️ Telegram: требуется авторизация")
        await client.start(phone=phone)
        logger.info("✅ Telegram: авторизация успешна")
    else:
        logger.info("✅ Telegram: сессия активна (переиспользуем)")


async def get_tg_client(api_id: int, api_hash: str, phone: str,
                         session_name: str = "parser_session") -> "TelegramClient":
    """Подключённый клиент. Подключение - со сроком (connect и проверка
    авторизации - запросы к Telegram, принцип 9). Клиент становится текущим
    только после удачного подключения: наполовину подключённый (Telethon
    считает его подключённым ещё до первого ответа) отключается сразу, его
    файл сессии иначе занят (news_parser #16), а следующий вызов принял бы
    его за здоровый (ревью v0.6.0)."""
    global _tg_client
    async with _tg_lock:
        if _tg_client is None or not _tg_client.is_connected():
            if _tg_client is not None:
                await telegram.reset_client(_tg_client)
                _tg_client = None
            logger.info("TG: создаём новый клиент...")
            client = TelegramClient(session_name, api_id, api_hash)
            try:
                await telegram.within(_connect(client, phone), telegram.REQUEST_SECONDS, "connect")
            except BaseException:            # срок, ошибка, отмена: клиент не остаётся висеть
                await telegram.reset_client(client)
                raise
            _tg_client = client
        return _tg_client


async def drop_tg_client() -> None:
    """Отключает клиента после срока (bots_core.telegram.reset_client): на
    зависшем соединении следующий запрос тоже не вернётся. Новый клиент
    создаёт get_tg_client при следующем вызове."""
    global _tg_client
    async with _tg_lock:
        if _tg_client is not None:
            await telegram.reset_client(_tg_client)
            _tg_client = None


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


ALBUM_MEDIA_LIMIT = 10        # вложений в одном сообщении MAX


@dataclass
class TgCycleStats:
    """Счётчики одного цикла Telegram (#23) для строки [TG_CYCLE]."""
    messages: int = 0          # сообщений прочитано из каналов
    known: int = 0             # постов, виденных раньше (в базе, удалены, отвергнуты): медиа не трогали
    photos: int = 0            # фото скачано из Telegram и загружено в MAX
    photo_seconds: float = 0.0
    videos: int = 0            # видео скачано (без взятых из кеша на диске)
    video_seconds: float = 0.0


# Исход чтения одного источника для строки [TG_CYCLE]
_INVITE_TO_OUTCOME = {"cached": "ok", "resolved": "ok", "dead": "dead", "dead_skipped": "dead",
                      "flood": "flood", "waiting": "waiting", "network": "network"}


def _stale_record(error: Exception) -> bool:
    """Ответ Telegram «по этой записи канала нет» (канал удалён, access_hash
    устарел): запись книжки удаляется и канал ищется заново. Сеть, закрытый
    канал, FloodWait - не повод: запись верна, а удаление из общей книжки
    стоило бы обоим ботам по поиску на каждый канал (ревью v0.6.0)."""
    return isinstance(error, (ValueError, ChannelInvalidError, PeerIdInvalidError))


def _error_kind(error: Exception) -> str:
    if isinstance(error, (ConnectionError, OSError, asyncio.TimeoutError)):
        return "network"
    if isinstance(error, ChannelPrivateError) or "not part of" in str(error):
        return "not_member"
    return "other"


# Telethon на приглашение, по которому канал можно посмотреть без вступления
# (ответ Telegram ChatInvitePeek), отвечает «Cannot find any entity», как будто
# ссылки нет (telethon/client/users.py). Ссылка рабочая, аккаунт бота не в
# канале - так и пишем: проверка источников отнесёт его к «вступить»
# (17.11.2026: Курск +_Tcvkiu5MeFiNjQy, Смоленск joinchat/b73_Tvl2EVg5ZTdi).
INVITE_PREVIEW_ONLY = ("Cannot get entity from a channel (or group) that you are not part of "
                       "(the invite allows a preview only). Join the group and retry")


def _invite_refusal(error: Exception) -> str:
    if isinstance(error, ValueError) and "Cannot find any entity" in str(error):
        return INVITE_PREVIEW_ONLY
    return str(error)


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
        # Видео по правилу utils/video_rule.py (#96): включены ли для папки
        # текущего источника (ставит задача перед чтением источника) и итог
        # цикла строкой [TG_VIDEO].
        self.videos_on = True
        self.video_stats = video_rule.VideoStats("TG_VIDEO")
        # Какие посты берутся (#88): виденные раньше пропускаются, текст
        # проверяется до медиа. Папку текущего источника ставит задача.
        self.intake = Intake("Telegram")
        # посты канала, собранные до сих пор: при сроке канал прерывается, а
        # собранное (фото уже в MAX) сохраняется (ревью v0.6.0)
        self.built: list = []
        # исход последнего get_channel_posts: ok | waiting | flood | dead |
        # not_member | network | timeout | other (#23; timeout - срок вызова,
        # bots-core v0.6.0)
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

    async def reset_client(self) -> None:
        """После срока: старый клиент отключается, следующий канал читается
        новым. Не подключился - исключение уходит в цикл (источник с ошибкой),
        а следующий канал подключится сам (get_channel_posts)."""
        self.client = None
        await drop_tg_client()
        self.client = await get_tg_client(self.api_id, self.api_hash, self.phone, self.session_name)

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
            downloaded = await telegram.download_media(self.client, message, tmp_path,
                                                       timeout=telegram.PHOTO_SECONDS)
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

    @staticmethod
    def _is_video(message) -> bool:
        """Видео поста. Видеостикер (webm) - не видео поста, его не качаем."""
        if getattr(message, 'sticker', None):
            return False
        return bool(message.video or (
            message.document and (getattr(message.document, 'mime_type', '') or '').startswith('video')))

    @staticmethod
    def _complete(path: str, expected: Optional[int]) -> bool:
        """Файл скачан целиком: размер как у Telegram, а если размер неизвестен -
        не меньше 50 КБ (так отбрасывались огрызки до #96)."""
        size = os.path.getsize(path)
        return size >= expected if expected else size >= 50 * 1024

    async def _download_message_video(self, message, post_id: str, idx: int = 0) -> tuple:
        """Скачивает видео из TG-сообщения. (путь или None, причина):
        ok, cached, long, too_big, incomplete, error."""
        video = message.video or message.document
        duration = next((attr.duration for attr in getattr(video, 'attributes', [])
                         if isinstance(attr, DocumentAttributeVideo)), None)
        size = getattr(video, 'size', None)
        if duration and duration > video_rule.MAX_SECONDS:
            return None, f"long {int(duration)}s"
        if size and size > video_rule.TG_MAX_MB * 1024 * 1024:
            return None, f"too_big {size // 1024 // 1024}MB"
        try:
            save_dir = self.video_path or self.media_path or "media/telegram_video"
            Path(save_dir).mkdir(parents=True, exist_ok=True)

            file_hash = hashlib.md5(f"{post_id}_video_{idx}".encode()).hexdigest()[:12]
            existing = next((
                os.path.join(save_dir, f) for f in os.listdir(save_dir)
                if f.startswith(file_hash)
            ), None)
            if existing:
                if self._complete(existing, size):
                    return os.path.abspath(existing), "cached"
                try:
                    os.remove(existing)         # огрызок прошлой прерванной загрузки: качаем заново
                except OSError:
                    pass

            file_prefix = os.path.join(save_dir, file_hash)
            logger.info(f"TG: скачиваю видео {int(duration or 0)}с для {post_id}...")
            started = time.monotonic()
            try:
                downloaded = await telegram.download_media(self.client, message.media, file_prefix,
                                                           timeout=telegram.VIDEO_SECONDS)
            finally:
                self.stats.videos += 1
                self.stats.video_seconds += time.monotonic() - started
            if not downloaded:
                return None, "no_file"
            if not self._complete(downloaded, size):
                size_left = os.path.getsize(downloaded)
                try:
                    os.remove(downloaded)       # огрызок: не оставляем на диске
                except OSError:
                    pass
                return None, f"incomplete {size_left}B"
            return os.path.abspath(downloaded), "ok"
        except telegram.TgTimeout:
            raise                               # срок - не беда видео: пост не запоминаем, канал - timeout
        except Exception as e:
            return None, f"error: {type(e).__name__}: {str(e)[:80]}"

    async def _attach_videos(self, post_id: str, messages: list) -> Optional[list]:
        """Видео поста по общему правилу (utils/video_rule.py, #96).

        [] - видео нет или выключены для папки: пост берётся без них;
        список вложений - все видео прикрепились;
        None - видео было, а прикрепить его не вышло: пост не берём."""
        videos = [m for m in messages if self._is_video(m)]
        if not videos:
            return []
        if not self.videos_on:
            self.video_stats.add("disabled")
            return []
        attached = []
        for idx, message in enumerate(messages):
            if not self._is_video(message):
                continue
            path, reason = await self._download_message_video(message, post_id, idx)
            self.video_stats.add(reason.split(" ")[0])
            if not path:
                video_rule.remember_failed(post_id, self.intake.folder_id, reason)
                self.intake.note("video")
                self.video_stats.dropped += 1
                level = logging.INFO if reason.startswith("long") else logging.WARNING
                logger.log(level, f"[TG_VIDEO] {post_id}: {reason}, post dropped")
                return None
            attached.append({'type': 'video', 'path': path})
        return attached

    async def _admitted_text(self, post_id: str, text: str, channel_username: str, channel_name: str) -> Optional[str]:
        """Cleaned text of a post that passed every text check, or None (#88).
        Runs before any media: a post dropped here costs no download. The
        channel is the cleaner's source: its own posts and its title
        (bots-core v0.4.0)."""
        from utils.text_cleaner import Source, clean_text, is_ad_post
        if is_ad_post(text):
            self.intake.reject(post_id, "ad")
            return None
        text = clean_text(text, Source(channel_username, channel_name))
        # Повтор - по отпечаткам города, десятки мс: не в цикле событий.
        admitted = await asyncio.get_running_loop().run_in_executor(None, self.intake.admit_text, post_id, text)
        return text if admitted else None

    async def _message_to_post(self, message: Message, channel_name: str, channel_username: str) -> Optional[TGPost]:
        try:
            if not message.text and not message.media and not message.photo:
                return None

            text = message.text or message.message or ""
            post_id = f"tg_{channel_username}_{message.id}"
            text_raw = text
            text = await self._admitted_text(post_id, text, channel_username, channel_name)
            if text is None:
                return None
            title = text.split("\n")[0][:100] if text else "Медиа"
            url = f"https://t.me/{channel_username}/{message.id}"

            # Видео - первым: пост без своего видео не берётся, и тогда фото
            # не нужно ни скачивать, ни загружать в MAX (#96).
            videos = await self._attach_videos(post_id, [message])
            if videos is None:
                return None

            media_urls = []

            # Фото
            if message.photo:
                token = await self._download_and_upload_photo(message, channel_username)
                if token:
                    media_urls.append(token)
                else:
                    logger.warning(f"Не удалось получить фото для поста {post_id}")
            media_urls += videos
            if not text and not media_urls:
                # Показывать нечего. Фото не загрузилось в MAX - попробуем в
                # следующем цикле; иначе (было только видео, а оно выключено) - запоминаем.
                if not message.photo:
                    self.intake.reject(post_id, "empty")
                return None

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
        except telegram.TgTimeout:
            raise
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
            post_id = f"tg_{channel_username}_{first.id}"
            text_raw = text
            text = await self._admitted_text(post_id, text, channel_username, channel_name)
            if text is None:
                return None
            title = text.split("\n")[0][:100] if text else "Альбом"
            url = f"https://t.me/{channel_username}/{first.id}"

            # Все видео альбома - первыми: не прикрепилось хоть одно - пост не
            # берём, и фото тогда не трогаем (#96, решение 07.10).
            videos = await self._attach_videos(post_id, messages)
            if videos is None:
                return None

            media_urls = []

            # Фото альбома - сколько влезает рядом с видео (в сообщении MAX до 10 вложений)
            for msg in [m for m in messages if m.photo][:max(0, ALBUM_MEDIA_LIMIT - len(videos))]:
                token = await self._download_and_upload_photo(msg, channel_username)
                if token:
                    media_urls.append(token)
            media_urls += videos

            if not text and not media_urls:
                if not any(m.photo for m in messages):     # фото было, но не загрузилось - ещё попробуем
                    self.intake.reject(post_id, "empty")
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
        except telegram.TgTimeout:
            raise
        except Exception as e:
            logger.error(f"Ошибка конвертации альбома: {e}")
            return None

    async def _invite_posts(self, channel: str, invite_hash: str, limit: int):
        """Канал по приглашению (#38): из базы - напрямую; иначе одна проверка
        приглашения, найденный канал запоминается. Итог по каналу - в
        self.invite_outcomes[channel], из них задача пишет строку [TG_INVITE].
        Возвращает (посты, был ли FloodWait), как get_channel_posts. Срок
        (TgTimeout) уходит наверх: это не ответ о приглашении."""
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
            except telegram.TgTimeout:
                raise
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

        if tg_identity.method_paused_until(INVITE_METHOD):
            self.invite_outcomes[channel] = "waiting"
            return [], False

        try:
            entity = await telegram.within(self.client.get_entity(f"https://t.me/joinchat/{invite_hash}"),
                                           telegram.REQUEST_SECONDS, "check invite")
        except FloodWaitError as e:
            tg_identity.save_method_flood(INVITE_METHOD, e.seconds, by=BOT_NAME)
            logger.error(f"Ошибка парсинга {channel}: FloodWait {e.seconds}с при проверке приглашения, "
                         f"приглашения не проверяются до {now + timedelta(seconds=e.seconds):%H:%M:%S} UTC")
            self.invite_outcomes[channel] = "flood"
            return [], True
        except telegram.TgTimeout:
            raise
        except (RPCError, ValueError) as e:
            # не подписаны, приглашение истекло или не найдено: ответ Telegram,
            # а не сбой - перепроверим через INVITE_RECHECK
            reason = _invite_refusal(e)
            logger.error(f"Ошибка парсинга {channel}: {reason}")
            db.mark_tg_invite_failed(invite_hash, reason)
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
        posts = await self._collect_posts(entity, entity.title, entity.username or str(entity.id), limit)
        self.invite_outcomes[channel] = "resolved"       # после чтения: срок посреди него - timeout
        return posts, False

    async def get_channel_posts(self, channel: str, limit: int = 20):
        """Посты канала и был ли FloodWait. Исход - в self.outcome.

        Канал по приглашению - _invite_posts. Канал по имени ищется через
        общую книжку ядра (bots_core.telegram.resolve_username): пауза после
        FloodWait - без запроса; найденный раньше любым из двух ботов - без
        запроса; иначе один поиск, результат - в книжку на оба бота. Запись
        книжки устарела (канал по ней не читается) - удаляется, поиск заново.

        Каждый запрос - со сроком; не уложился - исход timeout, клиент
        пересоздаётся (принцип 9)."""
        self.built = []
        if self.client is None:              # прошлый сброс не подключился
            self.client = await get_tg_client(self.api_id, self.api_hash, self.phone, self.session_name)
        try:
            return await self._channel_posts(channel, limit)
        except telegram.TgTimeout as e:
            logger.error(f"Ошибка парсинга {channel}: {e}; собрано постов до срока: {len(self.built)}")
            self.outcome = "timeout"
            try:
                await self.reset_client()
            except Exception as error:       # собранное важнее: следующий канал подключится сам
                logger.error(f"TG: после срока клиент не подключился: {type(error).__name__}: {error}")
            return list(self.built), False

    async def _channel_posts(self, channel: str, limit: int):
        username = address_book.parse("telegram", channel).key

        invite_hash = _invite_hash(username)
        if invite_hash:
            result = await self._invite_posts(channel, invite_hash, limit)
            self.outcome = _INVITE_TO_OUTCOME.get(self.invite_outcomes.get(channel), "other")
            return result

        use_cache = True
        while True:
            try:
                found = await telegram.resolve_username(self.client, username, by=BOT_NAME, use_cache=use_cache)
            except telegram.TgTimeout:
                raise
            except Exception as e:
                logger.error(f"Ошибка парсинга {channel}: {e}")
                self.outcome = _error_kind(e)
                return [], False
            if found.outcome == "waiting":
                self.outcome = "waiting"
                return [], False
            if found.outcome == "flood":
                logger.error(f"Ошибка парсинга {channel}: FloodWait {found.flood_seconds}с при резолве")
                self.outcome = "flood"
                return [], True
            if found.outcome == "not_channel":
                logger.warning(f"{channel} — не канал")
                self.outcome = "other"
                return [], False
            try:
                posts = await self._collect_posts(found.peer, found.title or username, found.username, limit)
            except telegram.TgTimeout:
                raise
            except FloodWaitError as e:
                # пауза Telegram, а не устаревшая запись: ещё один поиск только
                # продлил бы её (до v0.6.0 запись удалялась и шёл поиск заново)
                logger.error(f"Ошибка парсинга {channel}: FloodWait {e.seconds}с при чтении")
                self.outcome = "flood"
                return [], True
            except Exception as e:
                if found.outcome == "cached" and _stale_record(e):
                    logger.warning(f"Кеш устарел для {channel}, холодный резолв: {e}")
                    tg_identity.delete_cached_peer(username)
                    use_cache = False
                    continue
                logger.error(f"Ошибка парсинга {channel}: {e}")
                self.outcome = _error_kind(e)
                return [], False
            self.outcome = "ok"
            return posts, False

    async def _collect_posts(self, entity, channel_name: str, channel_username: str, limit: int) -> List[TGPost]:
        """Сбор и группировка сообщений в посты. entity может быть полным
        Channel (холодный резолв) или InputPeerChannel (из книжки
        идентичности) - iter_messages принимает оба одинаково.

        Возвращает только НОВЫЕ посты (#23). Раньше фото каждого прочитанного
        сообщения скачивалось и загружалось в MAX, видео скачивалось, и лишь
        потом задача отбрасывала уже известные посты: каждый цикл заново
        обрабатывал медиа почти всех постов всех каналов, и цикл шёл дольше
        часа. Теперь пост, уже лежащий в базе, пропускается до медиа.

        Берутся `limit` самых свежих постов канала; известные из них (в базе
        или удалённые) считаются в этот лимит, но не возвращаются.
        Отвергнутый пост (реклама, стоп-слово, повтор, длина, видео, пусто) в
        лимит не считается - ни сейчас, ни потом, когда он уже запомнен (#88).
        До #88 стоп-слово, повтор и длина проверялись в задаче, после этого
        лимита, и место в нём занимали; реклама, пустые и видео - нет."""
        all_messages = await telegram.read_messages(self.client, entity, limit * 3)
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
            if self.intake.too_old(clock.to_utc(msgs[0].date) if msgs[0].date else None):
                continue                        # старше памяти: не берём и в лимит не считаем
            seen = self.intake.seen(f"tg_{channel_username}_{msgs[0].id}")
            if seen:
                self.stats.known += 1
                if seen != "rejected":
                    taken += 1
                continue
            if msgs[0].grouped_id:
                post = await self._album_to_post(msgs, channel_name, channel_username)
            else:
                post = await self._message_to_post(msgs[0], channel_name, channel_username)
            if post:
                posts.append(post)
                self.built.append(post)
                taken += 1
        return posts
