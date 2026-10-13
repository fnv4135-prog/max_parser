import re
import asyncio
# scheduler/jobs.py
"""
APScheduler задачи:
  - parse_vk_and_save       — парсинг VK каждые PARSE_INTERVAL сек
  - parse_telegram_and_save — парсинг TG каждые PARSE_INTERVAL сек
  - parse_rss_and_save      — парсинг RSS каждые PARSE_INTERVAL сек
  - check_scheduled_posts   — отправка отложенных постов каждые 60 сек
  - cleanup_old_posts       — очистка БД и медиафайлов раз в час
  - cleanup_channel_messages — удаление старых постов из каналов, каждый день в 02:05 UTC
  - vacuum_database         — VACUUM каждое воскресенье в 4:00
"""
import glob
import logging
import os
import time
from collections import Counter
from datetime import UTC, datetime as _dt, time as _time, timedelta as _td

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from bot_instance import get_bot
from max_api import Markup, message_id_of
from config import MAX_POSTS_PER_SOURCE, MEDIA_PATH, MEDIA_PATH_VK, MEDIA_PATH_TG, ADMIN_IDS, admin_notices_enabled
from database import db
from scheduler.autopilot_jobs import ai_pool_worker, log_ai_pool, mark_hungry, run_autopilot_planner
from parsers.vk_parser import ERROR_DAILY_QUOTA, ERROR_TOO_MANY_PER_SECOND, VKParser
from parsers.tg_parser import TelegramParser
from parsers.rss_parser import RSSParser
from utils import ad_media, clock, media_preload, video_rule, vk_video
from utils.circuit_breaker import CircuitBreaker
from utils.intake import Intake

log = logging.getLogger(__name__)

cb = CircuitBreaker(db, threshold=5, initial_pause=10800, max_pause=86400)  # VK: 5 ошибок подряд, 3ч→24ч
cb_tg = CircuitBreaker(db, threshold=3, initial_pause=21600, max_pause=172800)  # TG: 3 канала подряд, 6ч→48ч


def _round_robin(sources: list, max_per_folder: int = 20) -> list:
    """Перемешивает источники так чтобы города чередовались (round-robin по folder_id).
    max_per_folder — максимум источников на город за один цикл."""
    from collections import defaultdict
    buckets = defaultdict(list)
    for s in sources:
        buckets[s['folder_id']].append(s)
    result = []
    max_len = max((len(v) for v in buckets.values()), default=0)
    max_len = min(max_len, max_per_folder)
    for i in range(max_len):
        for folder_id in buckets:
            if i < len(buckets[folder_id]):
                result.append(buckets[folder_id][i])
    return result

def _normalize_source_value(value: str, src_type: str) -> str:
    """Нормализует значение источника — убирает полный URL, оставляет только slug"""
    if not value:
        return value
    if src_type == 'vk':
        m = re.search(r'vk\.(?:com|ru)/(.+)', value)
        return m.group(1) if m else value
    elif src_type == 'telegram':
        m = re.search(r't\.me/(.+)', value)
        return m.group(1) if m else value
    return value


# Пояс задан явно: по умолчанию APScheduler берёт пояс сервера, и cron с часом
# (vacuum в 04:00) сдвинулся бы при его смене (docs/time.md).
scheduler = AsyncIOScheduler(timezone=UTC)
_ai_pool_task = None
_urgent_task = None


# ---------------------------------------------------------------------------
# Парсинг
# ---------------------------------------------------------------------------

# Когда VK сбрасывает суточную квоту метода (ошибка 29), в документации не
# сказано. Ждём до 00:05 по Москве; если квота ещё не сброшена, тестовый
# запрос предохранителя не пройдёт и он сам закроется снова (#22).
VK_QUOTA_RESUME_MSK = _time(0, 5)


def _vk_quota_resume_at(now: _dt | None = None) -> _dt:
    """Ближайшие VK_QUOTA_RESUME_MSK по Москве, в UTC без tzinfo, как всё
    время бота (docs/time.md). now - UTC без tzinfo, для тестов."""
    now_msk = clock.to_msk(now or clock.utc_now())
    target = now_msk.replace(hour=VK_QUOTA_RESUME_MSK.hour, minute=VK_QUOTA_RESUME_MSK.minute,
                             second=0, microsecond=0)
    if target <= now_msk:
        target += _td(days=1)
    return clock.msk_to_utc(target)


TG_OUTCOMES = ("ok", "waiting", "flood", "dead", "not_member", "network", "other")
TG_ANSWERED = ("ok", "not_member", "other")     # исходы, на которых Telegram ответил


def _duration(seconds: float) -> str:
    return f"{seconds:.0f}s" if seconds < 60 else f"{seconds / 60:.1f}m"


def _tg_cycle_line(seconds: float, outcomes: Counter, stats, new_posts: int, source_seconds: dict) -> str:
    """Итог цикла Telegram одной строкой (#23):
    [TG_CYCLE] 9.3m sources=165 ok=150 waiting=0 flood=0 dead=10 not_member=0 network=1 other=0
               messages=2400 known=2310 new=67 photo=80/1.6m video=12/3.1m slowest=312:41s,77:30s,140:25s
    known - посты, уже лежавшие в базе (их медиа не обрабатывалось), new - новые
    посты до фильтров (стоп-слова, дубли), photo/video - сколько и за какое время."""
    parts = [f"[TG_CYCLE] {_duration(seconds)} sources={sum(outcomes.values())}"]
    parts += [f"{name}={outcomes[name]}" for name in TG_OUTCOMES]
    parts += [f"messages={stats.messages}", f"known={stats.known}", f"new={new_posts}",
              f"photo={stats.photos}/{_duration(stats.photo_seconds)}",
              f"video={stats.videos}/{_duration(stats.video_seconds)}"]
    slowest = sorted(source_seconds.items(), key=lambda item: item[1], reverse=True)[:3]
    if slowest:
        parts.append("slowest=" + ",".join(f"{sid}:{_duration(sec)}" for sid, sec in slowest))
    return " ".join(parts)


INVITE_OUTCOMES = ("cached", "resolved", "dead", "dead_skipped", "flood", "waiting", "network")


def _invite_line(outcomes: dict, source_ids: dict) -> str:
    """Итог цикла по каналам-приглашениям одной строкой (#38):
    [TG_INVITE] cached=58 resolved=2 dead=1 dead_skipped=3 flood=0 waiting=0 network=0 dead_ids=117,306
    cached - прочитан без проверки приглашения; dead - приглашение не сработало
    сейчас, dead_skipped - не сработало раньше, ждёт перепроверки (раз в сутки)."""
    counts = Counter(outcomes.values())
    parts = [f"{name}={counts[name]}" for name in INVITE_OUTCOMES]
    dead = sorted(source_ids.get(ch, 0) for ch, out in outcomes.items() if out in ("dead", "dead_skipped"))
    if dead:
        parts.append("dead_ids=" + ",".join(map(str, dead)))
    return "[TG_INVITE] " + " ".join(parts)


def _stop_words_line(source: str, hits: Counter) -> str:
    """Итог стоп-слов за цикл парсинга одной строкой (#53): какое слово сколько
    постов отсекло. Такие посты не попадают в базу, и без этой строки не видно,
    что режет каждое слово (например, "опасность" молча резала "безопасность")."""
    return f"[STOP_WORDS] {source}: " + "; ".join(f"{w}={n}" for w, n in hits.most_common())


def _add_post(post, folder_id: int) -> bool:
    """A VK or Telegram post into the pool. False - the database did not take
    it (logged there, or a repeat that got in at the same moment): then it is
    neither counted as added nor sent to the urgent check (#88)."""
    return db.add_post(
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
        folder_id=folder_id,
        text_raw=post.text_raw,
    )


async def parse_vk_and_save():
    log.info("Запуск парсинга VK...")
    token = os.getenv("VK_TOKEN")
    if not token:
        log.warning("VK_TOKEN не задан — парсинг VK пропущен")
        return

    if cb.is_open("vk"):
        log.info("VK circuit breaker активен — парсинг пропущен")
        return

    sources = db.get_all_active_sources()
    vk_sources = [s for s in sources if s['type'] == 'vk']
    # Round-robin: чередуем источники по городам чтобы все города парсились равномерно
    vk_sources = _round_robin(vk_sources)
    if not vk_sources:
        log.info("Нет VK источников")
        return

    video_stats = video_rule.VideoStats("VK_VIDEO")
    # Парсер VK ничего не качает (фото - ссылки, видео - описание), поэтому
    # все проверки входа здесь, в порядке utils/intake.py (#88). Реклама и
    # пустые репосты отсеиваются в парсере и в строку итога не попадают.
    intake = Intake("VK")
    async with VKParser(token, media_path=MEDIA_PATH_VK) as parser:
        for i, src in enumerate(vk_sources):
            await asyncio.sleep(4.0)
            try:
                vk_value = _normalize_source_value(src['value'], 'vk')
                intake.folder_id = src['folder_id']
                posts, err_code = await parser.get_wall_posts(vk_value, count=MAX_POSTS_PER_SOURCE)
                if err_code in (15, 100):
                    log.warning(f"VK [{err_code}] {src['value']} (folder={src['folder_id']}) — деактивируем")
                    loop = asyncio.get_running_loop()
                    await loop.run_in_executor(None, db.deactivate_source, src['id'])
                    intake.note("source_errors")
                    continue
                if err_code == ERROR_DAILY_QUOTA:
                    # Квота на ключ: остальные источники вернут то же самое
                    resume = _vk_quota_resume_at()
                    log.critical(
                        f"VK [29] суточная квота исчерпана ({src['value']}): парсинг VK на паузе "
                        f"до {resume:%Y-%m-%d %H:%M}, не опрошено источников: {len(vk_sources) - i - 1}"
                    )
                    cb.pause_until("vk", resume, "суточная квота VK (29)")
                    intake.note("source_errors")
                    break
                if err_code in (9, ERROR_TOO_MANY_PER_SECOND):
                    tripped = cb.record_error("vk", err_code)
                    if tripped:
                        log.critical(f"VK [{err_code}] ограничение частоты — circuit breaker сработал, "
                                     f"парсинг остановлен")
                        break
                    intake.note("source_errors")
                    continue
                if err_code == "network":
                    log.warning(f"VK [network] {src['value']} — сетевая ошибка, пропускаем")
                    cb.record_error("vk", err_code)
                    intake.note("source_errors")
                    continue
                if err_code is None:
                    cb.record_success("vk")
                loop = asyncio.get_running_loop()
                for post in posts:
                    if (intake.too_old(post.published_at) or intake.seen(post.post_id)
                            or not intake.admit_text(post.post_id, post.text)):
                        continue
                    # Видео качаем только теперь, у нового поста с прошедшим
                    # проверки текстом (#24); не прикрепилось - пост не берём,
                    # это уже записано в базе (utils/video_rule.py).
                    if not await vk_video.attach(post, src['folder_id'], MEDIA_PATH_VK, video_stats):
                        intake.note("video")
                        continue
                    if not post.text and not post.media_urls:
                        intake.reject(post.post_id, "empty")   # было только видео, а в папке оно выключено
                        continue
                    if await loop.run_in_executor(None, _add_post, post, src['folder_id']):
                        intake.note("added")
                        queue_urgent(post.post_id, post.text)
                    else:
                        intake.note("add_failed")
                    await asyncio.sleep(0)
            except Exception as e:
                log.error(f"VK парсинг источника {src['value']}: {e}")

    log.info(intake.line())
    if intake.stop_hits:
        log.info(_stop_words_line("VK", intake.stop_hits))
    if video_stats.line():
        log.info(video_stats.line())


async def parse_telegram_and_save():
    log.info("Запуск парсинга Telegram...")
    api_id = os.getenv("TG_API_ID")
    api_hash = os.getenv("TG_API_HASH")
    phone = os.getenv("TG_PHONE")
    if not all([api_id, api_hash, phone]):
        log.warning("TG_API_ID / TG_API_HASH / TG_PHONE не заданы — парсинг TG пропущен")
        return

    if cb_tg.is_open("tg"):
        log.info("TG circuit breaker активен — парсинг пропущен")
        return

    sources = db.get_all_active_sources()
    tg_sources = [s for s in sources if s['type'] == 'telegram']
    tg_sources = _round_robin(tg_sources)
    import random
    random.shuffle(tg_sources)
    if not tg_sources:
        log.info("Нет Telegram источников")
        return

    bot = get_bot()
    if bot is None:
        log.error("Бот не инициализирован — парсинг Telegram невозможен")
        return

    async with TelegramParser(
        int(api_id), api_hash, phone,
        media_path=MEDIA_PATH,
        video_path=MEDIA_PATH_TG,
        bot=bot
    ) as parser:
        flood_streak = 0
        source_ids = {}
        cycle_started = time.monotonic()
        outcomes = Counter()
        source_seconds = {}
        new_posts = 0
        for src in tg_sources:
            try:
                await asyncio.sleep(2.0)
                tg_value = _normalize_source_value(src['value'], 'telegram')
                source_ids[tg_value] = src['id']
                parser.outcome = None
                parser.videos_on = video_rule.enabled_for(src['folder_id'])   # одно правило с VK (#96)
                parser.intake.folder_id = src['folder_id']
                read_started = time.monotonic()
                try:
                    posts, flood_occurred = await parser.get_channel_posts(tg_value, limit=MAX_POSTS_PER_SOURCE)
                finally:
                    source_seconds[src['id']] = time.monotonic() - read_started
                    outcomes[parser.outcome or "other"] += 1
                new_posts += len(posts)
                if flood_occurred:
                    flood_streak += 1
                    log.warning(f"TG FloodWait: {src['value']} (подряд разных каналов: {flood_streak})")
                    if flood_streak >= 3:
                        tripped = cb_tg.record_error("tg", None)
                        if tripped:
                            log.critical("TG FloodWait — circuit breaker сработал, парсинг остановлен")
                            break
                elif parser.outcome in TG_ANSWERED:
                    # Telegram ответил - API доступен (#11). Сетевой сбой и
                    # пропуск без запроса (пауза, мёртвое приглашение) ничего не
                    # говорят о доступности: не сбрасывают ни счёт FloodWait
                    # подряд, ни ошибки предохранителя. Ошибкой сетевой сбой не
                    # считается: порог Telegram - 3 подряд и пауза 6 ч, разовый
                    # сбой сети сервера остановил бы Telegram на полдня.
                    flood_streak = 0
                    cb_tg.record_success("tg")
                loop = asyncio.get_running_loop()
                for post in posts:
                    # Виденные раньше, текст, видео, пустые - уже в парсере (#88)
                    if await loop.run_in_executor(None, _add_post, post, src['folder_id']):
                        parser.intake.note("added")
                        queue_urgent(post.post_id, post.text)
                    else:
                        parser.intake.note("add_failed")
                    # Было 0.5 с (с первого коммита, причина не записана): в этом
                    # цикле нет запросов к Telegram, а уведомления о срочных
                    # теперь шлёт urgent_worker по одному (#23). Как в VK.
                    await asyncio.sleep(0)
            except Exception as e:
                log.error(f"TG парсинг источника {src['value']}: {e}")

    log.info(parser.intake.line())
    log.info(_tg_cycle_line(time.monotonic() - cycle_started, outcomes, parser.stats, new_posts,
                            source_seconds))
    if parser.video_stats.line():
        log.info(parser.video_stats.line())
    if parser.invite_outcomes:
        log.info(_invite_line(parser.invite_outcomes, source_ids))
    if parser.intake.stop_hits:
        log.info(_stop_words_line("Telegram", parser.intake.stop_hits))


async def parse_rss_and_save():
    log.info("Запуск парсинга RSS...")
    sources = db.get_all_active_sources()
    rss_sources = [s for s in sources if s['type'] == 'rss']
    if not rss_sources:
        log.info("Нет RSS источников")
        return

    new_count = 0
    skipped = 0
    stop_hits = Counter()
    loop = asyncio.get_running_loop()
    for src in rss_sources:
        try:
            async with RSSParser(src['value'], src.get('name') or src['value']) as parser:
                posts, has_error = await parser.fetch_feed()
                if has_error:
                    await loop.run_in_executor(None, db.increment_source_error, src['id'])
                    log.warning(f"RSS ошибка источника {src['value']} (id={src['id']}), счётчик увеличен")
                    continue
                # Успешно — сбрасываем счётчик ошибок
                if src.get('error_count', 0) > 0:
                    await loop.run_in_executor(None, db.reset_source_errors, src['id'])
                for post in posts:
                    stop_word = db.post_has_stop_words(post.text)
                    if stop_word:
                        stop_hits[stop_word] += 1
                        skipped += 1
                        continue
                    if len(post.text or '') > 4000:
                        skipped += 1
                        continue
                    exists = await loop.run_in_executor(None, db.post_exists, post.post_id)
                    if not exists:
                        await loop.run_in_executor(None, lambda p=post, fid=src['folder_id']: db.add_post(
                            post_id=p.post_id,
                            source=p.source,
                            source_name=p.author,
                            title=p.title,
                            text=p.text,
                            url=p.url,
                            author=p.author,
                            image_url=p.image_url,
                            media_urls=p.media_urls,
                            published_at=p.published_at,
                            folder_id=fid,
                            # RSS выключен (14.08): сырой текст не пишется
                        ))
                        new_count += 1
                        queue_urgent(post.post_id, post.text)
                    await asyncio.sleep(0)
        except Exception as e:
            log.error(f"RSS парсинг источника {src['value']}: {e}")

    log.info(f"RSS готово. Добавлено: {new_count}, пропущено: {skipped}")
    if stop_hits:
        log.info(_stop_words_line("RSS", stop_hits))


# ---------------------------------------------------------------------------
# Отложенные посты
# ---------------------------------------------------------------------------

async def _send_scheduled_ad(bot, channel_id: int, sch: dict) -> None:
    """
    Отправка рекламного поста в MAX.

    Реклама хранит готовые токены MAX, поэтому вложения собираются из них
    напрямую, как при "Опубликовать сейчас". Общий загрузчик новостей не
    подходит: он ищет файл на диске, и видео из рекламы у него пропадало (#35).
    Текст - простой текст, разметка и подпись канала по отдельности; HTML
    собирается здесь, как для новостей (utils/message_text.py, #92).
    """
    from utils.message_text import render, signature_after
    attachments = ad_media.to_attachments(ad_media.load(sch.get('media_list')))
    signature = sch.get('signature')
    await bot.send_message(
        chat_id=channel_id,
        text=render(sch.get('text'), sch.get('text_markup'), after=signature_after(signature)),
        attachments=attachments or None,
    )


# Сколько других постов города пробовать в слот, если пост не ушёл из-за
# своего фото (#112).
SCHED_REPLACE_TRIES = 3


def _slot_post(sch: dict, post: dict | None) -> dict:
    """Что публиковать в слоте: текст слота (его правил админ) вместе со своей
    разметкой, иначе текст поста со своей - разметка относится только к своему
    тексту."""
    if sch.get('text'):
        text, markup = sch['text'], sch.get('text_markup')
    else:
        text, markup = (post['text'], post.get('text_markup')) if post else ('', None)
    return {
        'id':         post['id'] if post else None,
        'text':       text,
        'text_markup': markup,
        'title':      (post.get('title') if post else None)
                      or (text.split('\n')[0][:100] if text else 'Новость'),
        'author':     post.get('author', '') if post else '',
        'image_url':  sch.get('image_url') or (post.get('image_url') if post else None),
        'media_urls': sch.get('media_list') or (post.get('media_urls') if post else None),
    }


async def _send_to_channels(bot, sch: dict, publish: dict) -> tuple:
    """Шлёт publish во все каналы слота: (каналы, куда дошло, ошибки остальных).
    Учёт (опубликован, история) - _record_sent, отдельно: замене сначала нужно
    удалить битые посты (_replace_broken_post)."""
    from utils.post_sender import try_send_post

    sent, errors = [], []
    for channel_id in sch['channel_ids']:
        try:
            error = await try_send_post(bot, int(channel_id), publish, signature=sch.get('signature'))
        except Exception as e:
            error = e
        if error is None:
            sent.append(channel_id)
        else:
            errors.append(error)
            log.error(f"[SCHED] Ошибка поста id={sch['id']} post_id={publish.get('id')} канал={channel_id}: {error}")
    return sent, errors


def _record_sent(sch: dict, post: dict | None, sent: list) -> None:
    if sent and post:
        db.mark_as_posted(post['id'])
    for channel_id in sent:
        db.add_to_history(post['id'] if post else sch.get('post_id'), channel_id)


def _media_only_failure(publish: dict, sent: list, errors: list) -> bool:
    """Пост не ушёл никуда, и все отказы - из-за его фото (#112). Частичная
    доставка, пост без медиа, отказ канала - не повод менять пост."""
    from utils.post_sender import get_media_urls, is_media_error
    return (not sent and bool(errors) and bool(get_media_urls(publish))
            and all(is_media_error(e) for e in errors))


def _edited_by_admin(sch: dict, post: dict | None) -> bool:
    """Текст слота правил админ: его работу на чужой пост не меняем. Свой
    текст у слота без поста - тоже правка: сравнить не с чем."""
    if not sch.get('text'):
        return False
    if not post:
        return True
    return (sch['text'] != post.get('text')
            or (sch.get('text_markup') or None) != (post.get('text_markup') or None))


def _photo_hosts(publish: dict) -> set:
    """Хранилища фото поста: последние две части имени хоста ссылки
    (sun9-12.userapi.com -> userapi.com)."""
    from urllib.parse import urlsplit

    from utils import media_items
    from utils.post_sender import get_media_urls
    hosts = set()
    for item in get_media_urls(publish):
        source = media_items.source_of(item)
        if source and source.startswith(("http://", "https://")):
            host = urlsplit(source).hostname or ""
            hosts.add(".".join(host.split(".")[-2:]))
    return hosts


async def _replace_broken_post(bot, sch: dict, broken: dict) -> int:
    """Пост слота не ушёл из-за фото (#112): в слот идёт следующий пост города -
    тот же, что дала бы "Заменить" (в городе с ИИ-фильтром только одобренный:
    проверить на лету здесь нельзя). До SCHED_REPLACE_TRIES постов; кандидат
    каждый раз берётся заново, чтобы не отправить пост, который тем временем
    опубликовал админ или отклонил ИИ.

    Удаляется (broken_media) только тот не ушедший пост, фото которого лежит в
    том же хранилище, что и фото ушедшего: значит, MAX оттуда скачивает, а
    сломаны именно эти. Если не ушёл никто или ушёл пост из другого хранилища
    (или без фото), скорее всего недоступно хранилище или сам MAX - тогда не
    удаляется ничего, иначе сбой на полчаса стёр бы по четыре поста на слот.
    broken - то, что слот пытался отправить ('id' поста или None).
    Возвращает, в сколько каналов ушла замена."""
    from utils.ai_filter import ENABLED_FOLDER_IDS

    folder_id = sch.get('folder_id')     # None (слот без города) - кандидатов нет
    failed = [broken]
    for _ in range(SCHED_REPLACE_TRIES):
        tried = {f['id'] for f in failed if f['id']}
        candidate = next((c for c in db.get_posts_for_replacement(
                              folder_id, limit=len(tried) + 1,
                              checked_only=folder_id in ENABLED_FOLDER_IDS)
                          if c['id'] not in tried), None)
        if candidate is None:
            break
        publish = _slot_post({}, candidate)
        sent, errors = await _send_to_channels(bot, sch, publish)
        if sent:
            proven = _photo_hosts(publish)
            deleted = [f['id'] for f in failed if f['id'] and _photo_hosts(f) & proven]
            # Пост уже в канале: учёт (_record_sent) должен пройти, даже если
            # уборка упала, иначе его опубликуют ещё раз.
            try:
                db.update_scheduled_post(
                    sch['id'], post_id=candidate['id'], text=candidate.get('text'),
                    image_url=candidate.get('image_url'), media_list=candidate.get('media_urls'),
                    text_markup=candidate.get('text_markup'))
                for post_id in deleted:          # до mark_as_posted: тот отдаёт посты города в другие слоты
                    db.delete_post(post_id, reason='broken_media')
            except Exception as e:
                log.error(f"[SCHED_REPLACE] слот id={sch['id']}: замена {candidate['id']} ушла, "
                          f"но слот или удаление не записались: {e}")
            _record_sent(sch, candidate, sent)
            mark_hungry(folder_id)
            log.warning(f"[SCHED_REPLACE] слот id={sch['id']} город={folder_id}: пост {broken['id']} "
                        f"заменён на {candidate['id']}, каналов {len(sent)}/{len(sch['channel_ids'])}, "
                        f"не ушли {[f['id'] for f in failed]}, удалены с битым фото {deleted}")
            return len(sent)
        if not _media_only_failure(publish, sent, errors):
            log.error(f"[SCHED_REPLACE] слот id={sch['id']} город={folder_id}: "
                      f"замена {candidate['id']} не ушла не из-за фото, дальше не пробуем")
            return 0
        failed.append(publish)
    log.error(f"[SCHED_REPLACE] слот id={sch['id']} город={folder_id}: не ушла ни одна замена, "
              f"посты {[f['id'] for f in failed]} не удалены - похоже на сбой хранилища фото или MAX")
    return 0


async def check_scheduled_posts() -> None:
    """Проверяет и отправляет посты, время которых наступило."""
    bot = get_bot()
    if bot is None:
        log.error("Бот не инициализирован — отложенные посты не отправляются")
        return

    scheduled = db.get_pending_scheduled()

    for due in scheduled:
        # Защита от дублей и от правок админа: слот забирается одной операцией
        # и читается заново - пока отправлялись предыдущие слоты, "Заменить"
        # мог дать ему другой пост, а "Удалить" - убрать (13.10).
        if not db.claim_scheduled(due['id']):
            log.info(f"[SCHED] слот id={due['id']} уже не ждёт отправки - пропускаем")
            continue
        sch = db.get_scheduled_by_id(due['id'])

        channel_ids: list = sch['channel_ids']

        # claim_scheduled стоит выше, до отправки - это осознанная защита от
        # дублей при рестарте джобы посреди цикла по нескольким каналам, не трогаем.
        # Но раньше при полном провале отправки (и is_ad, и обычная ветка) статус
        # оставался 'done' без единого следа - слот считался использованным, хотя
        # пост никуда не ушёл. В обычной ветке было ещё тише: send_post мог вернуть
        # ok=False без исключения - тогда не срабатывал даже except, лог не писался
        # вообще. 25.08: считаем успехи по каналам явно и логируем оба провала.
        sent_ok = 0

        if sch.get('is_ad'):
            # Реклама оплачена и согласована - её не заменяем никогда.
            for channel_id in channel_ids:
                try:
                    await _send_scheduled_ad(bot, int(channel_id), sch)
                    db.add_to_history(sch.get('post_id'), channel_id)
                    sent_ok += 1
                except Exception as e:
                    log.error(f"[SCHED] Ошибка рекламы id={sch['id']} канал={channel_id}: {e}")
        else:
            post = db.get_post_by_id(sch['post_id']) if sch.get('post_id') else None
            publish = _slot_post(sch, post)
            sent, errors = await _send_to_channels(bot, sch, publish)
            _record_sent(sch, post, sent)
            sent_ok = len(sent)
            # 13.10 (#112): MAX не смог скачать фото поста - слот не теряется,
            # в него идёт другой пост города. Текст, который правил админ, не трогаем.
            if (channel_ids and _media_only_failure(publish, sent, errors)
                    and not _edited_by_admin(sch, post)):
                sent_ok = await _replace_broken_post(bot, sch, publish)

        if channel_ids and sent_ok == 0:
            log.error(f"[SCHED] пост id={sch['id']} НЕ ДОСТАВЛЕН ни в один из {len(channel_ids)} каналов - слот в плане потерян")


# ---------------------------------------------------------------------------
# Очистка
# ---------------------------------------------------------------------------

def cleanup_old_posts() -> None:
    """Удаляет старые посты из БД и осиротевшие медиафайлы (старше 3 дней)."""
    result = db.cleanup_old_posts(days=3)

    # Удаления, причину которых код не поставил, - неизвестный путь (#52)
    unknown = db.take_unknown_deletions()
    if unknown:
        log.warning(
            f"[POST_DELETE] UNKNOWN path: count={len(unknown)} "
            f"posts={','.join(str(u['post_id']) for u in unknown)} "
            f"first_at={unknown[0]['deleted_at']} - удаление без причины: путь, который "
            f"код не отмечает; разбор: scripts/where_is_post.py <номер>"
        )

    if any(result.get(k, 0) > 0 for k in ('posts', 'scheduled', 'history')):
        log.info(
            f"Очистка БД: постов={result.get('posts', 0)}, "
            f"scheduled={result.get('scheduled', 0)}, "
            f"history={result.get('history', 0)}"
        )

    # Файл старше 3 дней удаляется, только если на него не ссылается ни один
    # пост и ни один слот плана: 07.10 видео поста из плана удалилось раньше
    # публикации, и пост ушёл без него (#96).
    in_use = db.referenced_media_files()
    deleted_files = kept_in_use = 0
    for media_dir in [MEDIA_PATH, MEDIA_PATH_VK, MEDIA_PATH_TG]:
        if not os.path.isdir(media_dir):
            continue
        for filepath in glob.glob(os.path.join(media_dir, '*')):
            try:
                age_days = (time.time() - os.path.getmtime(filepath)) / 86400
            except OSError:
                continue
            if age_days > 3 and os.path.basename(filepath) in in_use:
                kept_in_use += 1
                continue
            if age_days > 3:
                try:
                    os.remove(filepath)
                    deleted_files += 1
                except OSError:
                    pass

    if deleted_files or kept_in_use:
        log.info(f"Очистка медиа: удалено {deleted_files} файлов, оставлено нужных постам {kept_in_use}")


# 11.09: боевой режим включён - проверено на тестовом канале (Великий
# Новгород) тремя ступенями (50/100/200 удалений), 350 успешных удалений,
# 0 ошибок, независимо подтверждено прямым запросом к API.
CHANNEL_CLEANUP_DRY_RUN = False

CHANNEL_MESSAGE_RETENTION_DAYS = 14
# 02:05 UTC (05:05 МСК): мало читателей, в стороне от ротации логов в 00:00
# и от циклов сбора (:30 - :55).
CHANNEL_CLEANUP_HOUR = 2
CHANNEL_CLEANUP_MINUTE = 5
MAX_PER_CHANNEL_PER_RUN = 200
PAGE_SIZE = 100
GIVE_UP_AFTER_DAYS = 7  # если удаление одного и того же сообщения проваливается
                        # дольше этого срока подряд - считаем проблему системной
                        # (не разовым сбоем сети) и прекращаем попытки на нём


def _cutoff_sanity_check(now_ms: int, cutoff_ms: int) -> bool:
    """Граница отсчёта обязана быть правдоподобной (7-30 дней назад) - иначе,
    например, ошибка в единицах времени могла бы отправить cutoff в будущее,
    а раз выдача идёт от новых к старым, под нож пошли бы свежие посты
    первыми. True - граница в порядке, можно продолжать."""
    sane_min = now_ms - 30 * 24 * 60 * 60 * 1000
    sane_max = now_ms - 7 * 24 * 60 * 60 * 1000
    return sane_min <= cutoff_ms <= sane_max


async def _cleanup_one_channel(bot, channel: dict, cutoff_ms: int, dry_run: bool) -> dict:
    from datetime import datetime
    """Обрабатывает один канал: находит сообщения старше cutoff_ms и удаляет
    их (или только логирует, если dry_run). Критерий отбора - исключительно
    время; кто автор сообщения, не проверяется и не важно (MAX и не отдаёт
    эту информацию в списке сообщений чата). Возвращает статистику по этому
    каналу - используется и боевой джобой (по всем каналам), и разовыми
    тестовыми прогонами на одном канале."""
    stats = {"found": 0, "deleted": 0, "errors": 0}

    try:
        chat_id = int(channel['channel_id'])
    except (TypeError, ValueError):
        log.error(f"[CLEANUP_CHANNEL] некорректный channel_id={channel['channel_id']!r} - пропущен")
        return stats

    processed = 0
    window_from = cutoff_ms

    while processed < MAX_PER_CHANNEL_PER_RUN:
        try:
            resp = await bot.get_messages(chat_id, from_ms=window_from, to_ms=0, count=PAGE_SIZE)
        except Exception as e:
            log.error(f"[CLEANUP_CHANNEL] канал={chat_id}: ошибка запроса списка сообщений: {e}")
            break

        messages = resp.get("messages", []) if resp else []
        if not messages:
            break

        for m in messages:
            if processed >= MAX_PER_CHANNEL_PER_RUN:
                break
            body = m.get("body") or {}
            mid = body.get("mid")
            ts = m.get("timestamp")
            if not mid:
                continue

            stats["found"] += 1
            preview = (body.get("text") or "")[:120].replace("\n", " ")
            if dry_run:
                log.info(f"[CLEANUP_CHANNEL] (бы удалил) канал={chat_id} mid={mid} ts={ts} текст={preview!r}")
                db.log_cleanup_attempt(str(chat_id), channel['folder_id'], mid, ts, preview,
                                        is_dry_run=True, result="would_delete")
                processed += 1
                continue

            status = db.get_cleanup_message_status(mid)
            if status["already_gave_up"]:
                # решение "сдаться" уже принято раньше - не долбим повторно и
                # не тратим на это место в потолке канала, чтобы разово
                # застрявшее сообщение не мешало обработать остальные
                continue

            if status["first_error_at"]:
                first_error = datetime.strptime(status["first_error_at"][:19], "%Y-%m-%d %H:%M:%S")
                days_failing = (clock.utc_now() - first_error).days
                if days_failing >= GIVE_UP_AFTER_DAYS:
                    log.warning(
                        f"[CLEANUP_CHANNEL] СДАЁМСЯ: канал={chat_id} mid={mid} ts={ts} "
                        f"пост={preview!r} - не удаляется {days_failing}д подряд "
                        f"({status['error_count']} попыток с {status['first_error_at']}), "
                        f"дальше не пытаемся"
                    )
                    db.log_cleanup_attempt(
                        str(chat_id), channel['folder_id'], mid, ts, preview,
                        is_dry_run=False, result="gave_up",
                        error_detail=f"{status['error_count']} провалов подряд, первый {status['first_error_at']}"
                    )
                    continue

            try:
                await bot.delete_message(mid)
                db.log_cleanup_attempt(str(chat_id), channel['folder_id'], mid, ts, preview,
                                        is_dry_run=False, result="deleted")
                stats["deleted"] += 1
            except Exception as e:
                log.warning(
                    f"[CLEANUP_CHANNEL] не удалось удалить: канал={chat_id} mid={mid} ts={ts} "
                    f"пост={preview!r} ошибка={type(e).__name__}: {e}"
                )
                db.log_cleanup_attempt(str(chat_id), channel['folder_id'], mid, ts, preview,
                                        is_dry_run=False, result="error",
                                        error_detail=f"{type(e).__name__}: {e}")
                stats["errors"] += 1
            await asyncio.sleep(0.5)  # rate limit: MAX API — макс. 2 удаления/сек на канал
            processed += 1

        if len(messages) < PAGE_SIZE:
            break

        oldest_ts = min(m.get("timestamp", window_from) for m in messages)
        window_from = oldest_ts - 1

    return stats


async def cleanup_channel_messages() -> None:
    """04.09: удаляет ИЗ КАНАЛА сами сообщения (не запись в БД) старше
    CHANNEL_MESSAGE_RETENTION_DAYS, по всем активным каналам разом. Критерий
    отбора - исключительно время публикации, не автор и не наличие подписи
    (реклама публикуется без подписи, поэтому фильтр по тексту исключён).

    У джобы нет собственной памяти о прогрессе - каждый прогон заново
    спрашивает у MAX актуальный список, и само удаление и есть память.

    Защиты от катастрофического сценария "случайно вычистили весь канал":
      - граница отсчёта проверяется на разумность ДО первого запроса к API;
      - жёсткий потолок обработки за прогон на КАЖДЫЙ канал отдельно;
      - CHANNEL_CLEANUP_DRY_RUN выключает реальное удаление до явного решения
        включить его."""
    now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - CHANNEL_MESSAGE_RETENTION_DAYS * 24 * 60 * 60 * 1000

    if not _cutoff_sanity_check(now_ms, cutoff_ms):
        log.error(
            f"[CLEANUP_CHANNEL] граница отсчёта вне разумных пределов "
            f"(cutoff_ms={cutoff_ms}) - прогон полностью остановлен, "
            f"ни один канал не тронут"
        )
        return

    bot = get_bot()
    if bot is None:
        return

    channels = db.get_all_active_publish_channels()
    if not channels:
        return

    mode = "СУХОЙ ПРОГОН" if CHANNEL_CLEANUP_DRY_RUN else "боевой режим"
    log.info(f"[CLEANUP_CHANNEL] старт ({mode}), граница={cutoff_ms}, каналов={len(channels)}")

    total_deleted = 0
    total_found = 0
    for ch in channels:
        try:
            stats = await _cleanup_one_channel(bot, ch, cutoff_ms, dry_run=CHANNEL_CLEANUP_DRY_RUN)
            total_found += stats["found"]
            total_deleted += stats["deleted"]
        except Exception as e:
            log.error(
                f"[CLEANUP_CHANNEL] канал={ch['channel_id']} (folder={ch['folder_id']}): "
                f"необработанная ошибка, канал пропущен целиком в этом прогоне "
                f"(остальные каналы обрабатываются как обычно): {type(e).__name__}: {e}"
            )

    if total_found:
        log.info(f"[CLEANUP_CHANNEL] итог: найдено={total_found}, удалено={total_deleted}")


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

async def _send_or_edit_urgent_notice(admin_id: int, text: str, bot) -> None:
    """Редактирует существующее уведомление о срочных (mid хранится в bot_messages),
    либо создаёт новое, если редактирование не удалось."""
    key = f"urgent_{admin_id}"
    saved = db.get_bot_message(key)
    edited = False
    if saved:
        try:
            await bot.edit_message(saved['message_id'], text)
            edited = True
        except Exception as e:
            log.error(f"urgent_notice: edit_message админ {admin_id}: {e}")
            db.delete_bot_message(key)
    if not edited:
        try:
            resp = await bot.send_message_to_user(admin_id, text, notify=False)
            new_mid = message_id_of(resp)
            if new_mid:
                db.save_bot_message(key, admin_id, new_mid)
        except Exception as e:
            log.error(f"urgent_notice: send_message_to_user админ {admin_id}: {e}")


# ---------------------------------------------------------------------------
# "Срочные" (#23). 05.10: цикл парсинга проверял каждый срочный пост моделью
# сам и ждал ответа - 94 проверки ждали модель 62 минуты, цикл Telegram шёл 60
# минут вместо 20. Теперь цикл только ставит пост в очередь (queue_urgent).
# 06.10: после этого модель проверяла ~60 срочных в час, почти половину своего
# времени, а пользуются срочными пока мало. Теперь urgent_worker обходит
# города, а не посты:
#   - в город заходим не чаще раза в час, и только если после прошлого захода
#     пришли новые срочные посты; первым - город, который дольше всех ждёт;
#   - в заходе: самый свежий пост; отказ модели - следующий; не больше
#     URGENT_ATTEMPTS проверок моделью; нашли срочный - город готов;
#   - остальные новые посты города снимаются лимитом ('limited');
#   - модель не ответила - решения нет: пост остаётся в очереди, заход не
#     засчитан (город и в следующий раз первый), обход прерывается.
# Заходы хранятся в базе (urgent_city_rounds): перезапуск их не сбрасывает.
# Только города с ИИ-фильтром.
# ---------------------------------------------------------------------------

URGENT_IDLE_SECONDS = 10      # пауза между обходами городов
URGENT_ROUND_HOURS = 1        # заход в один город - не чаще
URGENT_ATTEMPTS = 2           # проверок моделью за заход
URGENT_MAX_AGE_HOURS = 3      # страховка: старше - уже не срочная новость

_urgent_hour: dict = {}


def _count(key: str, n: int = 1) -> None:
    _urgent_hour[key] = _urgent_hour.get(key, 0) + n


def queue_urgent(source_post_id: str, text: str) -> None:
    """Новый пост со срочным словом из города с ИИ-фильтром - в очередь.
    Модель не ждём."""
    from utils.ai_filter import ENABLED_FOLDER_IDS
    urgent_word = db.post_has_urgent_words(text)
    if not urgent_word:
        return
    post = db.get_post_by_source_id(source_post_id)
    if post and post.get('folder_id') in ENABLED_FOLDER_IDS:
        db.queue_urgent_check(post['id'], urgent_word)


async def _urgent_verdict(post: dict) -> tuple[bool | None, bool]:
    """(прошёл ли пост, звали ли модель). None - модель не ответила, решения
    нет. Пост, который доливка пула уже проверила, модель второй раз не видит,
    и такая проверка не тратит попытку."""
    from utils.ai_filter import classify_post
    if post.get('ai_model'):
        return not post.get('ai_reject_reason'), False
    folder = db.get_folder_by_id(post['folder_id'])
    result = await classify_post(post.get('text') or '', folder_id=post['folder_id'],
                                 city=folder['name'] if folder else '', source="срочные",
                                 post_id=post['id'])
    if not result.get('model'):
        return None, True
    _count("model")
    db.set_ai_model(post['id'], result['model'])       # вердикт годится и пулу замен
    if not result['passed']:
        db.set_ai_reject_reason(post['id'], result['reason'])
        return False, True
    return True, True


async def urgent_round(folder_id: int) -> str:
    """Заход в город. Возвращает found / exhausted / empty, или no_verdict -
    модель не ответила, заход не засчитан."""
    candidates = db.urgent_candidates(folder_id)
    attempts, outcome, checked = 0, "empty", set()
    for post in candidates:
        passed, used_model = await _urgent_verdict(post)
        if passed is None:
            _count("noverdict")
            return "no_verdict"
        checked.add(post['id'])
        attempts += used_model
        if passed:
            db.mark_post_urgent(post['id'], post.get('urgent_word') or '')
            age = (clock.utc_now() - _dt.strptime(str(post['parsed_at'])[:19], "%Y-%m-%d %H:%M:%S"))
            _urgent_hour.setdefault("ages", []).append(age.total_seconds())
            outcome = "found"
            await _notify_urgent_admins()
            break
        db.set_urgent_status(post['id'], 'rejected')
        _count("rejected")
        if attempts >= URGENT_ATTEMPTS:
            outcome = "exhausted"
            break
    limited = [p['id'] for p in candidates if p['id'] not in checked]
    db.limit_urgent(limited)
    _count("limited", len(limited))
    db.save_urgent_round(folder_id, clock.to_db(clock.utc_now()), outcome, attempts)
    _count("rounds")
    _count(outcome)
    return outcome


async def urgent_pass() -> None:
    """Один обход городов, которым пора. Модель не ответила - обход прерван."""
    expired = db.expire_urgent_checks(clock.to_db(clock.utc_now() - _td(hours=URGENT_MAX_AGE_HOURS)))
    _count("expired", expired)
    from utils.ai_filter import ENABLED_FOLDER_IDS
    for folder_id in db.urgent_due_folders(_urgent_due_before()):
        if folder_id not in ENABLED_FOLDER_IDS:
            continue                  # ставились в очередь до 06.10; истекут сами
        if await urgent_round(folder_id) == "no_verdict":
            return


def _urgent_due_before() -> str:
    return clock.to_db(clock.utc_now() - _td(hours=URGENT_ROUND_HOURS))


async def _notify_urgent_admins() -> None:
    """Обновляет у каждого админа уведомление со счётчиком срочных."""
    if not admin_notices_enabled():
        return
    count = db.get_urgent_count()
    bot = get_bot()
    text = Markup("Срочных новостей: <b>{}</b>\n\nНажмите кнопку Срочные в меню").format(count)
    for admin_id in ADMIN_IDS:
        await _send_or_edit_urgent_notice(admin_id, text, bot)


async def urgent_worker() -> None:
    """Работает всё время жизни бота: обход, пауза, обход. Ошибка не
    останавливает очередь."""
    while True:
        try:
            await urgent_pass()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception(f"Срочные: проверка упала: {e}")
        await asyncio.sleep(URGENT_IDLE_SECONDS)


def urgent_line() -> str:
    """Очередь срочных за час одной строкой и обнуление счётчиков:
    [URGENT] rounds=22 found=18 exhausted=2 empty=2 rejected=9 limited=31 model=27
             noverdict=0 expired=0 pending=4 waiting=15 age=95s/300s
    rounds - заходов в города (found - нашли срочный, exhausted - кончились
    попытки модели, empty - кончились кандидаты); rejected - отклонено;
    limited - снято лимитом; model - проверок моделью; noverdict - модель не
    ответила; expired - пролежали дольше URGENT_MAX_AGE_HOURS; pending - ждут
    сейчас; waiting - городов с новыми постами, у которых не прошёл час; age -
    средний/наибольший возраст найденного поста (как поздно пришло
    уведомление)."""
    h = _urgent_hour
    ages = h.get("ages", [])
    age = f"{sum(ages) / len(ages):.0f}s/{max(ages):.0f}s" if ages else "-"
    line = (f"[URGENT] rounds={h.get('rounds', 0)} found={h.get('found', 0)} "
            f"exhausted={h.get('exhausted', 0)} empty={h.get('empty', 0)} rejected={h.get('rejected', 0)} "
            f"limited={h.get('limited', 0)} model={h.get('model', 0)} noverdict={h.get('noverdict', 0)} "
            f"expired={h.get('expired', 0)} pending={db.count_urgent_checks()} "
            f"waiting={db.urgent_waiting_folders(_urgent_due_before())} age={age}")
    h.clear()
    return line


def log_urgent() -> None:
    log.info(urgent_line())


async def check_urgent_notify() -> None:
    """Раз в 5 минут: подстраховка (обновляет счётчик и переотправляет при сбое, удаляет уведомление если срочных не осталось)."""
    if not admin_notices_enabled():
        return
    try:
        count = db.get_urgent_count()
        bot = get_bot()
        if count > 0:
            text = Markup("Срочных новостей: <b>{}</b>\n\nНажмите кнопку Срочные в меню").format(count)
            for admin_id in ADMIN_IDS:
                await _send_or_edit_urgent_notice(admin_id, text, bot)
        else:
            for admin_id in ADMIN_IDS:
                key = f"urgent_{admin_id}"
                saved = db.get_bot_message(key)
                if saved:
                    try:
                        await bot.delete_message(saved['message_id'])
                    except Exception as e:
                        log.error(f"check_urgent_notify: delete_message админ {admin_id}: {e}")
                    db.delete_bot_message(key)
    except Exception as e:
        log.error(f"check_urgent_notify: {e}")


async def preload_media() -> None:
    """Заранее загружает в MAX медиа постов плана и пула замен (#48)."""
    bot = get_bot()
    if bot is None:
        return
    try:
        await media_preload.run_pass(bot, db)
    except Exception as e:
        log.error(f"[MEDIA_PRELOAD] проход прерван: {type(e).__name__}: {e}")


def setup_scheduler() -> None:
    _start = clock.utc_now() + _td(minutes=30)
    scheduler.add_job(parse_vk_and_save,       'cron', minute=30, id='parse_vk',  max_instances=1, misfire_grace_time=300)
    scheduler.add_job(parse_telegram_and_save, 'cron', minute=30, id='parse_tg', max_instances=1, misfire_grace_time=300)
    # 14.08: временно отключено по решению заказчика - парсинг RSS не запускаем
    # scheduler.add_job(parse_rss_and_save,      'interval', seconds=PARSE_INTERVAL, id='parse_rss', max_instances=1, misfire_grace_time=300, start_date=_start)
    scheduler.add_job(check_scheduled_posts,   'interval', seconds=60,             id='check_sched')
    scheduler.add_job(run_autopilot_planner,   'interval', seconds=60,             id='autopilot_planner', max_instances=1, misfire_grace_time=300)
    scheduler.add_job(log_ai_pool,             'interval', hours=1,                id='ai_pool_log')
    scheduler.add_job(log_urgent,              'interval', hours=1,                id='urgent_log')
    scheduler.add_job(cleanup_old_posts,       'interval', hours=1,                id='cleanup')
    # 13.10: фиксированное время, а не 'interval'. Интервал отсчитывается от
    # запуска бота: каждый перезапуск сдвигал следующий прогон, и при
    # перезапусках чаще раза в сутки очистка не шла днями (29.09 - 04.10 - 11.10).
    scheduler.add_job(cleanup_channel_messages, 'cron', hour=CHANNEL_CLEANUP_HOUR, minute=CHANNEL_CLEANUP_MINUTE,
                      id='cleanup_channel_messages', max_instances=1, misfire_grace_time=3600)
    scheduler.add_job(vacuum_database,         'cron',     day_of_week='sun',
                      hour=4,                              id='vacuum')
    scheduler.add_job(check_urgent_notify,     'interval', minutes=5,           id='check_urgent')
    scheduler.add_job(preload_media, 'interval', seconds=media_preload.PASS_SECONDS, id='media_preload',
                      max_instances=1, misfire_grace_time=300)
    scheduler.start()
    # Доливка пула ИИ - постоянная задача-очередь, а не задача по расписанию
    # (#23): круги идут подряд, пока есть работа. Ссылка держится в модуле,
    # иначе задачу может собрать сборщик мусора.
    global _ai_pool_task, _urgent_task
    _ai_pool_task = asyncio.get_running_loop().create_task(ai_pool_worker())
    # Проверка "Срочных" - так же постоянная очередь (#23), циклы её не ждут.
    _urgent_task = asyncio.get_running_loop().create_task(urgent_worker())
    log.info("Планировщик запущен")