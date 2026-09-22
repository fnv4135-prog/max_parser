# scheduler/jobs.py
"""
APScheduler задачи:
  - parse_vk_and_save       — парсинг VK каждые PARSE_INTERVAL сек
  - parse_telegram_and_save — парсинг TG каждые PARSE_INTERVAL сек
  - parse_rss_and_save      — парсинг RSS каждые PARSE_INTERVAL сек
  - check_scheduled_posts   — отправка отложенных постов каждые 60 сек
  - cleanup_old_posts       — очистка БД и медиафайлов раз в час
  - vacuum_database         — VACUUM каждое воскресенье в 4:00
"""
import glob
import json
import logging
import os
import time

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from bot_instance import get_bot
from config import PARSE_INTERVAL, MAX_POSTS_PER_SOURCE, MEDIA_PATH, MEDIA_PATH_VK
from database import Database
from parsers.vk_parser import VKParser
from parsers.tg_parser import TelegramParser
from parsers.rss_parser import RSSParser

log = logging.getLogger(__name__)

db = Database()
scheduler = AsyncIOScheduler()


# ---------------------------------------------------------------------------
# Парсинг
# ---------------------------------------------------------------------------

async def parse_vk_and_save():
    log.info("Запуск парсинга VK...")
    token = os.getenv("VK_TOKEN")
    if not token:
        log.warning("VK_TOKEN не задан — парсинг VK пропущен")
        return

    sources = db.get_all_active_sources()
    vk_sources = [s for s in sources if s['type'] == 'vk']
    if not vk_sources:
        log.info("Нет VK источников")
        return

    async with VKParser(token, media_path=MEDIA_PATH_VK) as parser:
        new_count = 0
        skipped = 0
        for src in vk_sources:
            try:
                posts = await parser.get_wall_posts(src['value'], count=MAX_POSTS_PER_SOURCE)
                for post in posts:
                    if len(post.text or '') > 4000:
                        skipped += 1
                        continue
                    if not db.post_exists(post.post_id):
                        db.add_post(
                            post_id=post.post_id,
                            source=post.source,
                            source_name=post.author,
                            title=post.title,
                            text=post.text,
                            url=post.url,
                            author=post.author,
                            image_url=post.image_url,
                            media_urls=post.media_urls,
                            published_at=post.published_at,
                            folder_id=src['folder_id'],
                        )
                        new_count += 1
            except Exception as e:
                log.error(f"VK парсинг источника {src['value']}: {e}")

    log.info(f"VK готово. Добавлено: {new_count}, пропущено: {skipped}")


async def parse_telegram_and_save():
    log.info("Запуск парсинга Telegram...")
    api_id = os.getenv("TG_API_ID")
    api_hash = os.getenv("TG_API_HASH")
    phone = os.getenv("TG_PHONE")
    if not all([api_id, api_hash, phone]):
        log.warning("TG_API_ID / TG_API_HASH / TG_PHONE не заданы — парсинг TG пропущен")
        return

    sources = db.get_all_active_sources()
    tg_sources = [s for s in sources if s['type'] == 'telegram']
    if not tg_sources:
        log.info("Нет Telegram источников")
        return

    bot = get_bot()
    if bot is None:
        log.error("Бот не инициализирован — парсинг Telegram невозможен")
        return

    async with TelegramParser(
        int(api_id), api_hash, phone,
        media_path="/var/www/max_parser/media/telegram",
        bot=bot
    ) as parser:
        new_count = 0
        skipped = 0
        for src in tg_sources:
            try:
                posts = await parser.get_channel_posts(src['value'], limit=MAX_POSTS_PER_SOURCE)
                for post in posts:
                    if len(post.text or '') > 4000:
                        skipped += 1
                        continue
                    if not db.post_exists(post.post_id):
                        db.add_post(
                            post_id=post.post_id,
                            source=post.source,
                            source_name=post.author,
                            title=post.title,
                            text=post.text,
                            url=post.url,
                            author=post.author,
                            image_url=post.image_url,
                            media_urls=post.media_urls,
                            published_at=post.published_at,
                            folder_id=src['folder_id'],
                        )
                        new_count += 1
            except Exception as e:
                log.error(f"TG парсинг источника {src['value']}: {e}")

    log.info(f"Telegram готово. Добавлено: {new_count}, пропущено: {skipped}")


async def parse_rss_and_save():
    log.info("Запуск парсинга RSS...")
    sources = db.get_all_active_sources()
    rss_sources = [s for s in sources if s['type'] == 'rss']
    if not rss_sources:
        log.info("Нет RSS источников")
        return

    new_count = 0
    skipped = 0
    for src in rss_sources:
        try:
            async with RSSParser(src['value'], src.get('name') or src['value']) as parser:
                posts = await parser.fetch_feed()
                for post in posts:
                    if len(post.text or '') > 4000:
                        skipped += 1
                        continue
                    if not db.post_exists(post.post_id):
                        db.add_post(
                            post_id=post.post_id,
                            source=post.source,
                            source_name=post.author,
                            title=post.title,
                            text=post.text,
                            url=post.url,
                            author=post.author,
                            image_url=post.image_url,
                            media_urls=post.media_urls,
                            published_at=post.published_at,
                            folder_id=src['folder_id'],
                        )
                        new_count += 1
        except Exception as e:
            log.error(f"RSS парсинг источника {src['value']}: {e}")

    log.info(f"RSS готово. Добавлено: {new_count}, пропущено: {skipped}")


# ---------------------------------------------------------------------------
# Отложенные посты
# ---------------------------------------------------------------------------

async def _send_scheduled_ad(bot, channel_id: int, text: str, media_list_json: str) -> None:
    """
    Отправка рекламного поста в MAX.
    """
    from utils.post_sender import _upload_all
    from max_api import attachment_image, attachment_video

    text = (text or '')[:4000]

    if not media_list_json:
        await bot.send_message(chat_id=channel_id, text=text, format="html")
        return

    try:
        media_list = json.loads(media_list_json)
    except (json.JSONDecodeError, TypeError):
        log.error(f"[AD] Невалидный media_list_json: {media_list_json!r}")
        await bot.send_message(chat_id=channel_id, text=text, format="html")
        return

    # Нормализуем к формату post_sender: str или {"type":"video","id":...}
    normalized = []
    for m in media_list:
        if not isinstance(m, dict):
            continue
        if m.get('type') in ('video',):
            normalized.append({'type': 'video', 'id': m.get('file_id', m.get('id', ''))})
        else:
            normalized.append(m.get('file_id', m.get('id', m.get('url', ''))))

    attachments = await _upload_all(bot, normalized)

    await bot.send_message(
        chat_id=channel_id,
        text=text,
        attachments=attachments or None,
        format="html",
    )


async def check_scheduled_posts() -> None:
    """Проверяет и отправляет посты, время которых наступило."""
    from utils.post_sender import send_post

    bot = get_bot()
    if bot is None:
        log.error("Бот не инициализирован — отложенные посты не отправляются")
        return

    scheduled = db.get_pending_scheduled()

    for sch in scheduled:
        db.mark_scheduled_done(sch['id'])   # защита от дублей

        channel_ids: list = sch['channel_ids']

        if sch.get('is_ad'):
            for channel_id in channel_ids:
                try:
                    await _send_scheduled_ad(
                        bot,
                        int(channel_id),
                        sch.get('text', ''),
                        sch.get('media_list'),
                    )
                    db.add_to_history(sch.get('post_id'), channel_id)
                except Exception as e:
                    log.error(f"[SCHED] Ошибка рекламы id={sch['id']} канал={channel_id}: {e}")
        else:
            post = db.get_post_by_id(sch['post_id']) if sch.get('post_id') else None

            text = sch.get('text') or (post['text'] if post else '')
            signature = sch.get('signature')
            media_urls = sch.get('media_list') or (post.get('media_urls') if post else None)

            fake_post = {
                'id':         post['id'] if post else None,
                'text':       text,
                'title':      (post.get('title') if post else None)
                              or (text.split('\n')[0][:100] if text else 'Новость'),
                'author':     post.get('author', '') if post else '',
                'image_url':  sch.get('image_url') or (post.get('image_url') if post else None),
                'media_urls': media_urls,
            }

            for channel_id in channel_ids:
                try:
                    ok = await send_post(
                        bot, int(channel_id), fake_post,
                        signature=signature,
                    )
                    if ok:
                        if post:
                            db.mark_as_posted(post['id'])
                        db.add_to_history(sch.get('post_id'), channel_id)
                except Exception as e:
                    log.error(f"[SCHED] Ошибка поста id={sch['id']} канал={channel_id}: {e}")


# ---------------------------------------------------------------------------
# Очистка
# ---------------------------------------------------------------------------

def cleanup_old_posts() -> None:
    """Удаляет старые посты из БД и осиротевшие медиафайлы (старше 3 дней)."""
    result = db.cleanup_old_posts(days=3)

    if any(result.get(k, 0) > 0 for k in ('posts', 'scheduled', 'history')):
        log.info(
            f"Очистка БД: постов={result.get('posts', 0)}, "
            f"scheduled={result.get('scheduled', 0)}, "
            f"history={result.get('history', 0)}"
        )

    deleted_files = 0
    for media_dir in [MEDIA_PATH, MEDIA_PATH_VK]:
        if not os.path.isdir(media_dir):
            continue
        for filepath in glob.glob(os.path.join(media_dir, '*')):
            try:
                age_days = (time.time() - os.path.getmtime(filepath)) / 86400
            except OSError:
                continue
            if age_days > 3:
                try:
                    os.remove(filepath)
                    deleted_files += 1
                except OSError:
                    pass

    if deleted_files:
        log.info(f"Очистка медиа: удалено {deleted_files} файлов")


def vacuum_database() -> None:
    """VACUUM SQLite — раз в неделю."""
    try:
        db.vacuum()
        log.info("VACUUM выполнен")
    except Exception as e:
        log.error(f"Ошибка VACUUM: {e}")


# ---------------------------------------------------------------------------
# Инициализация планировщика
# ---------------------------------------------------------------------------

def setup_scheduler() -> None:
    scheduler.add_job(parse_vk_and_save,       'interval', seconds=PARSE_INTERVAL, id='parse_vk')
    scheduler.add_job(parse_telegram_and_save, 'interval', seconds=PARSE_INTERVAL, id='parse_tg')
    scheduler.add_job(parse_rss_and_save,      'interval', seconds=PARSE_INTERVAL, id='parse_rss')
    scheduler.add_job(check_scheduled_posts,   'interval', seconds=60,             id='check_sched')
    scheduler.add_job(cleanup_old_posts,       'interval', hours=1,                id='cleanup')
    scheduler.add_job(vacuum_database,         'cron',     day_of_week='sun',
                      hour=4,                              id='vacuum')
    scheduler.start()
    log.info("Планировщик запущен")