import asyncio
# scheduler/jobs.py
"""
APScheduler задачи:
  - parse_vk_and_save       — парсинг VK каждый час в :30 (по SOURCES_PER_CITY в городе, очередь)
  - parse_telegram_and_save — парсинг TG каждый час в :30 (так же)
  - parse_rss_and_save      — парсинг RSS (выключен с 14.08 по решению заказчика)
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
from scheduler import owner_report
from config import MAX_POSTS_PER_SOURCE, MEDIA_PATH, MEDIA_PATH_VK, MEDIA_PATH_TG
from database import db
from scheduler.autopilot_jobs import ai_pool_worker, log_ai_pool, run_autopilot_planner
from scheduler.urgent import log_urgent, queue_urgent, send_urgent_notices, urgent_worker
from parsers.vk_parser import ERROR_DAILY_QUOTA, ERROR_TOO_MANY_PER_SECOND, VKParser
from bots_core import sources as address_book
from bots_core import telegram, tg_identity
from parsers.tg_parser import TelegramParser
from parsers.rss_parser import RSSParser
from utils import clock, media_preload, video_rule, vk_video
from utils.circuit_breaker import CircuitBreaker
from utils.intake import Intake

log = logging.getLogger(__name__)

cb = CircuitBreaker(db, threshold=5, initial_pause=10800, max_pause=86400)  # VK: 5 ошибок подряд, 3ч→24ч
cb_tg = CircuitBreaker(db, threshold=3, initial_pause=21600, max_pause=172800)  # TG: 3 канала подряд, 6ч→48ч


# Сколько источников одного типа в городе читается за цикл (решение владельца
# 17.11: чтобы новости городов шли равномерно и цикл не затягивался). Остальные
# ждут следующего цикла: очередь в базе, первыми - кого дольше не читали
# (db.sources_to_read, #23 часть 2). До 17.11 брались всегда первые 20 по
# порядку добавления, и источники с 21-го не читались никогда.
SOURCES_PER_CITY = 20
# Отказ VK по группе (15 - стена закрыта, 100 - группы нет) выключает источник
# только в третий день с отказом: разовый сбой VK - не повод (17.11).
VK_REFUSAL_DAYS = 3
VK_REFUSAL_REASONS = {15: "VK 15: доступ к стене закрыт", 100: "VK 100: группы нет"}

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


TG_OUTCOMES = ("ok", "waiting", "flood", "dead", "not_member", "network", "timeout", "other")
TG_ANSWERED = ("ok", "not_member", "other")     # исходы, на которых Telegram ответил
# Источник прочитан - в очереди города уходит в конец. Пауза, сетевой сбой и
# срок цикла - нет: он останется первым в следующем цикле.
TG_READ = (*TG_ANSWERED, "dead")
# Срок цикла Telegram (принцип 9, bots-core v0.6.0): цикл идёт раз в час и
# начинается в :30, 50 минут оставляют следующему старт вовремя. Замер
# 27.10-10.11.2026, 344 цикла: медиана 14 мин, максимум 29,5 мин. Канал
# целиком - bots_core.telegram.CHANNEL_SECONDS, но не дольше остатка цикла.
TG_CYCLE_SECONDS = 50 * 60
TG_MIN_CHANNEL_SECONDS = 10     # меньше осталось от цикла - канал не начинается (not_reached, а не timeout)


def _duration(seconds: float) -> str:
    return f"{seconds:.0f}s" if seconds < 60 else f"{seconds / 60:.1f}m"


def _tg_cycle_line(seconds: float, outcomes: Counter, stats, new_posts: int, source_seconds: dict,
                   not_reached: int = 0, store_down: bool = False) -> str:
    """Итог цикла Telegram одной строкой (#23):
    [TG_CYCLE] 9.3m sources=165 ok=150 waiting=0 flood=0 dead=10 not_member=0 network=1 timeout=0 other=0
               messages=2400 known=2310 new=67 photo=80/1.6m video=12/3.1m slowest=312:41s,77:30s,140:25s
    known - посты, уже лежавшие в базе (их медиа не обрабатывалось), new - новые
    посты до фильтров (стоп-слова, дубли), photo/video - сколько и за какое время.
    timeout - канал не уложился в срок (bots-core v0.6.0); not_reached=N - до
    N каналов цикл не дошёл, вышел его срок; shared_store=unavailable - общая
    книжка каналов не отвечала, работали по памяти процесса (принцип 5). Эти два
    поля пишутся, только когда не ноль."""
    parts = [f"[TG_CYCLE] {_duration(seconds)} sources={sum(outcomes.values())}"]
    parts += [f"{name}={outcomes[name]}" for name in TG_OUTCOMES]
    if not_reached:
        parts.append(f"not_reached={not_reached}")
    if store_down:
        parts.append("shared_store=unavailable")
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


def _add_post(post, folder_id: int, checked_to: int = None) -> bool:
    """A VK or Telegram post into the pool. False - the database did not take
    it (logged there, or a repeat of a post written a moment earlier, caught
    when written - post prints): then it is neither counted as added nor sent
    to the urgent check (#88). checked_to - how far the entrance checked the
    city's prints (Intake.checked)."""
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
        prints_checked_to=checked_to,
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

    vk_sources = db.sources_to_read('vk', SOURCES_PER_CITY)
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
                vk_value = address_book.parse('vk', src['value']).key
                intake.folder_id = src['folder_id']
                posts, err_code = await parser.get_wall_posts(vk_value, count=MAX_POSTS_PER_SOURCE)
                loop = asyncio.get_running_loop()
                if err_code in VK_REFUSAL_REASONS:
                    days, off = await loop.run_in_executor(
                        None, db.source_refused, src['id'], VK_REFUSAL_REASONS[err_code], VK_REFUSAL_DAYS)
                    await loop.run_in_executor(None, db.mark_source_read, src['id'])
                    if off:
                        log.warning(f"VK [{err_code}] {src['value']} (folder={src['folder_id']}) — деактивируем: "
                                    f"отказ {days}-й день")
                    else:
                        log.warning(f"VK [{err_code}] {src['value']} (folder={src['folder_id']}) — отказ, "
                                    f"день {days} из {VK_REFUSAL_DAYS}")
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
                    await loop.run_in_executor(None, db.source_answered, src['id'])
                    await loop.run_in_executor(None, db.mark_source_read, src['id'])
                for post in posts:
                    if intake.too_old(post.published_at) or intake.seen(post.post_id):
                        continue
                    # Повтор - по отпечаткам города, десятки мс: не в цикле событий.
                    if not await loop.run_in_executor(None, intake.admit_text, post.post_id, post.text):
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
                    if await loop.run_in_executor(None, _add_post, post, src['folder_id'],
                                                  intake.checked.pop(post.post_id, None)):
                        intake.note("added")
                        queue_urgent(post.post_id, post.text)
                    else:
                        await loop.run_in_executor(None, intake.not_added, post.post_id)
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

    tg_sources = db.sources_to_read('telegram', SOURCES_PER_CITY)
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
        deadline = telegram.Deadline(TG_CYCLE_SECONDS)
        store_failures = tg_identity.failures()
        not_reached = 0
        outcomes = Counter()
        source_seconds = {}
        new_posts = 0
        for index, src in enumerate(tg_sources):
            try:
                await asyncio.sleep(2.0)
                if deadline.left() < TG_MIN_CHANNEL_SECONDS:
                    not_reached = len(tg_sources) - index
                    log.warning(f"[TG_TIMEOUT] cycle: {TG_CYCLE_SECONDS / 60:g} min are over, "
                                f"{not_reached} sources not read this cycle")
                    break
                tg_value = address_book.parse('telegram', src['value']).key
                source_ids[tg_value] = src['id']
                parser.outcome = None
                parser.videos_on = video_rule.enabled_for(src['folder_id'])   # одно правило с VK (#96)
                parser.intake.folder_id = src['folder_id']
                read_started = time.monotonic()
                try:
                    posts, flood_occurred = await telegram.within(
                        parser.get_channel_posts(tg_value, limit=MAX_POSTS_PER_SOURCE),
                        min(telegram.CHANNEL_SECONDS, deadline.left()), f"channel {src['id']}")
                except telegram.TgTimeout:
                    # шаг прерван посреди чтения или медиа: собранные посты
                    # сохраняются, недокачанное удалено, недособранный пост
                    # придёт в следующем цикле
                    posts, flood_occurred = list(parser.built), False
                    parser.outcome = "timeout"
                    try:
                        await parser.reset_client()
                    except Exception as e:   # собранное сохраняется ниже; следующий канал подключится сам
                        log.error(f"TG: после срока клиент не подключился: {type(e).__name__}: {e}")
                finally:
                    source_seconds[src['id']] = time.monotonic() - read_started
                    outcomes[parser.outcome or "other"] += 1
                if parser.outcome in TG_READ:
                    await asyncio.get_running_loop().run_in_executor(None, db.mark_source_read, src['id'])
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
                    if await loop.run_in_executor(None, _add_post, post, src['folder_id'],
                                                  parser.intake.checked.pop(post.post_id, None)):
                        parser.intake.note("added")
                        queue_urgent(post.post_id, post.text)
                    else:
                        await loop.run_in_executor(None, parser.intake.not_added, post.post_id)
                    # Было 0.5 с (с первого коммита, причина не записана): в этом
                    # цикле нет запросов к Telegram, а уведомления о срочных
                    # теперь шлёт urgent_worker по одному (#23). Как в VK.
                    await asyncio.sleep(0)
            except Exception as e:
                log.error(f"TG парсинг источника {src['value']}: {e}")

    log.info(parser.intake.line())
    log.info(_tg_cycle_line(time.monotonic() - cycle_started, outcomes, parser.stats, new_posts,
                            source_seconds, not_reached, tg_identity.failures() > store_failures))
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
                    # «Уже видели» - как у VK и Telegram (#88): пост, отвергнутый
                    # как повтор при записи, не проверяется каждый цикл заново.
                    seen = await loop.run_in_executor(None, db.post_seen, post.post_id, src['folder_id'])
                    if seen is None:
                        added = await loop.run_in_executor(None, lambda p=post, fid=src['folder_id']: db.add_post(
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
                        if added:
                            new_count += 1
                            queue_urgent(post.post_id, post.text)
                        else:
                            skipped += 1
                    await asyncio.sleep(0)
        except Exception as e:
            log.error(f"RSS парсинг источника {src['value']}: {e}")

    log.info(f"RSS готово. Добавлено: {new_count}, пропущено: {skipped}")
    if stop_hits:
        log.info(_stop_words_line("RSS", stop_hits))


# ---------------------------------------------------------------------------
# Отложенные посты
# ---------------------------------------------------------------------------

async def check_scheduled_posts() -> None:
    """Раз в минуту: доставка слотов, время которых наступило (scheduler/delivery.py, #81)."""
    from scheduler import delivery
    bot = get_bot()
    if bot is None:
        log.error("Бот не инициализирован — отложенные посты не отправляются")
        return
    await delivery.deliver_due(bot)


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

async def preload_media() -> None:
    """Заранее загружает в MAX медиа постов плана и пула замен (#48)."""
    bot = get_bot()
    if bot is None:
        return
    try:
        await media_preload.run_pass(bot, db)
    except Exception as e:
        log.error(f"[MEDIA_PRELOAD] проход прерван: {type(e).__name__}: {e}")


def refresh_print_weights() -> None:
    """Частоты слов для похожести постов (отпечатки, 18.11.2026): раз в сутки
    и при запуске, в потоке планировщика - около секунды на 40 тысяч
    отпечатков, цикл событий не ждёт."""
    started = time.monotonic()
    weights = db.refresh_print_weights()
    log.info(f"[PRINT_WEIGHTS] отпечатков={weights.docs} слов={len(weights.df)} "
             f"за {time.monotonic() - started:.1f} с")


def setup_scheduler() -> None:
    _start = clock.utc_now() + _td(minutes=30)
    # Мониторинг владельца (#16): сигналы из лога ловятся с этого момента, в
    # том числе «Планировщик запущен» ниже.
    owner_report.install()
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
    # Частоты слов для повторов - при запуске (до первого цикла сбора в :30) и
    # раз в сутки в 03:20.
    scheduler.add_job(refresh_print_weights,   'cron', hour=3, minute=20, id='print_weights',
                      max_instances=1, misfire_grace_time=3600, next_run_time=clock.utc_now().replace(tzinfo=UTC))
    scheduler.add_job(vacuum_database,         'cron',     day_of_week='sun',
                      hour=4,                              id='vacuum')
    # Уведомление о срочных - раз в час в :00 (#81, 04.11). cron, а не interval:
    # перезапуск не сдвигает час и не шлёт уведомление сразу после старта.
    scheduler.add_job(send_urgent_notices,     'cron', minute=0, id='urgent_notices',
                      max_instances=1, misfire_grace_time=600)
    scheduler.add_job(preload_media, 'interval', seconds=media_preload.PASS_SECONDS, id='media_preload',
                      max_instances=1, misfire_grace_time=300)
    # Мониторинг владельца (#16, 07.11): сигналы раз в минуту, сводка в 09:00
    # Владивостока (23:00 UTC), проверка плана на завтра в 20:00 МСК (17:00 UTC).
    scheduler.add_job(owner_report.tick,       'interval', seconds=60, id='owner_tick', max_instances=1,
                      misfire_grace_time=60)
    scheduler.add_job(owner_report.daily,      'cron', hour=23, minute=0, id='owner_daily', max_instances=1,
                      misfire_grace_time=3600)
    scheduler.add_job(owner_report.check_tomorrow_plan, 'cron', hour=17, minute=0, id='owner_plan_check',
                      max_instances=1, misfire_grace_time=3600)
    scheduler.start()
    # Доливка пула ИИ - постоянная задача-очередь, а не задача по расписанию
    # (#23): круги идут подряд, пока есть работа. Ссылка держится в модуле,
    # иначе задачу может собрать сборщик мусора.
    global _ai_pool_task, _urgent_task
    _ai_pool_task = asyncio.get_running_loop().create_task(ai_pool_worker())
    # Проверка "Срочных" - так же постоянная очередь (#23), циклы её не ждут.
    _urgent_task = asyncio.get_running_loop().create_task(urgent_worker())
    log.info("Планировщик запущен")