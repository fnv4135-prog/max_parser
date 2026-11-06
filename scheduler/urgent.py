# scheduler/urgent.py
"""
Срочные новости, версия 1 (#81): отбор, медиа, уведомление админам. Экран -
handlers/urgent.py, жизнь срочной - database.py, «Срочные».

Путь срочной:
  1. Цикл сбора сохранил пост со срочным словом (слово с начала слова) в
     городе, где срочные включены и есть ИИ-фильтр: queue_urgent ставит его в
     очередь (check). Модель цикл не ждёт (#78).
  2. urgent_worker работает всё время жизни бота. Обход: истекшие (новости
     больше URGENT_MAX_AGE_HOURS) снимаются; медиа, ждущее повтора,
     загружается; затем по одной самой свежей срочной из каждого города с
     очередью - по кругу, первым город, который модель дольше всех не
     проверяла (решение владельца 04.11: активный город не забирает всё время
     модели, маленький не ждёт). Часового лимита на город больше нет (#82).
  3. Модель (локальная, решение 09.10, ради расходов) отсеивает рекламу и
     чужой регион. Пост, который уже проверила доливка пула, второй раз не
     проверяется. Модель не ответила - решения нет: срочная ждёт, обход
     прерван (модель, скорее всего, недоступна), ход переходит к следующему
     городу. Сбой модели срочные не сжигает: попытка засчитывается, только
     если в том же обходе модель уже ответила по другому посту - тогда
     молчание про этот пост (например, огромный текст), и после
     URGENT_CHECK_TRIES таких раз он unchecked и не держит круг. Если
     очередь только в одном городе, сравнить не с чем: такой пост
     повторяется каждый обход до срока (локальная модель, если упирается в
     свой срок 90 с, всё это время почти занята). Что модель
     не успела за URGENT_MAX_AGE_HOURS, истекает: показываем только
     проверенное.
  4. Одобрена: без медиа - сразу на экран (ready); с медиа - всё медиа
     загружается в MAX (media_preload.upload_all). Не загрузилось - повтор
     через URGENT_MEDIA_RETRY_MINUTES, после URGENT_MEDIA_TRIES попыток -
     no_media, админ её не видит (решение владельца 04.11).
  5. Раз в час (send_urgent_notices) админ с включёнными уведомлениями
     получает одно короткое сообщение «Новых срочных: N в M городах» с
     кнопкой, если за час появились новые. Прошлое уведомление удаляется:
     один пуш в час. Очередь опустела - уведомление убирается.

Состояние - в базе (принцип 8): перезапуск ничего не теряет. В памяти только
счётчики строки [URGENT].
"""
import asyncio
import logging
from datetime import timedelta

import config
from bot_instance import get_bot
from config import ADMIN_IDS
from database import URGENT_OFF, db, urgent_fresh_since
from max_api import btn_callback, inline_keyboard, message_id_of
from utils import clock, media_items, media_preload

log = logging.getLogger(__name__)

URGENT_IDLE_SECONDS = 10           # пауза между обходами
URGENT_MEDIA_TRIES = 3             # попыток загрузить медиа срочной
URGENT_MEDIA_RETRY_MINUTES = 5     # пауза между попытками
URGENT_MEDIA_PER_PASS = 5          # повторов загрузки за обход: модель не ждёт долго
URGENT_CHECK_TRIES = 3             # раз модель не ответила по срочной - unchecked
NOTICE_BUTTON = "Открыть срочные"
NOTICE_PAYLOAD = "urg_open"

_hour: dict = {}


def _count(key: str, n: int = 1) -> None:
    _hour[key] = _hour.get(key, 0) + n


def notice_key(admin_id: int) -> str:
    """Ключ уведомления админа в bot_messages (тот же, что до 04.11: старое
    уведомление уберётся тем же кодом)."""
    return f"urgent_{admin_id}"


# --- очередь ---------------------------------------------------------------------

def queue_urgent(source_post_id: str, text: str) -> None:
    """Новый пост со срочным словом - в очередь, если город включён и в нём
    есть ИИ-фильтр. Модель не ждём."""
    word = db.match_urgent_word(text)
    if not word:
        return
    post = db.get_post_by_source_id(source_post_id)
    if post and db.is_ai_filtered(post.get('folder_id')) and db.queue_urgent(post['id'], word):
        _count("queued")


async def _verdict(post: dict) -> tuple:
    """(прошёл ли пост ИИ-фильтр, ответила ли модель). Прошёл None - модель
    не ответила, решения нет. Пост, который доливка пула уже проверила,
    модель второй раз не видит."""
    from utils.ai_filter import classify_post
    if post.get('ai_model'):
        return not post.get('ai_reject_reason'), False
    settings = db.ai_settings(post['folder_id'])
    if settings is None:                   # фильтр выключили, пока срочная ждала: решения нет
        return None, False
    result = await classify_post(post.get('text') or '', settings=settings, source="срочные", post_id=post['id'])
    if not result.get('model'):
        return None, False
    _count("model")
    # Вердикт годится и пулу замен. Пока модель думала, тот же пост могла
    # проверить доливка пула - решение одно, то, что уже в базе; поменялись
    # настройки города - решения нет (None), пост проверится заново.
    from scheduler.ai_settings import record_verdict
    passed = record_verdict(post['id'], settings, result)
    return passed, passed is not None


async def _check_next(bot, folder_id: int, model_answered: bool) -> str:
    """Ход города: самая свежая срочная - через модель. Возвращает "model" -
    ответила модель, "free" - вердикт доливки пула или проверять нечего,
    "silent" - модель не ответила. model_answered - модель уже ответила в
    этом обходе: тогда молчание - про этот пост, а не сбой модели."""
    post = db.next_urgent_check(folder_id)
    if post is None:
        return "free"
    passed, asked = await _verdict(post)
    now = clock.utc_now()
    if passed is None:
        _count("noverdict")
        state = db.urgent_no_verdict(post['id'], folder_id, now, URGENT_CHECK_TRIES, count=model_answered)
        if state == 'unchecked':
            _count("unchecked")
            log.warning(f"[URGENT] пост {post['id']} город {folder_id}: модель отвечает другим, а на него "
                        f"не ответила {URGENT_CHECK_TRIES} раза - срочная не показана")
        return "silent"
    answered = "model" if asked else "free"
    db.urgent_city_checked(folder_id, now)
    _count("checked")
    if not passed:
        db.set_urgent_rejected(post['id'], now)
        _count("rejected")
        return answered
    state = db.set_urgent_approved(post['id'], bool(_media_of(post)), now)
    if state == 'ready':
        _ready(post, now)
    elif state == 'media' and bot is not None:
        await _load_media(bot, post)
    return answered


# --- медиа -----------------------------------------------------------------------

def _media_of(post: dict) -> list:
    media = post.get('media_urls')
    if isinstance(media, list):
        return media
    return [media] if media else []        # не JSON-список: загрузка не пройдёт, и это видно в логе


async def _load_media(bot, post: dict) -> None:
    """Всё медиа срочной - в MAX. Не вышло - повтор или no_media. Любая
    ошибка здесь - неудачная попытка, а не остановка обхода."""
    pid, media = post['id'], _media_of(post)
    # Токены фото пишутся только там, где они включены (PHOTO_PRELOAD_FOLDERS,
    # #60); в остальных городах фото грузится только для проверки.
    photos = config.folder_enabled(media_items.PHOTO_SWITCH, post['folder_id'])
    try:
        new_media, failures = await media_preload.upload_all(bot, media, keep_photo_tokens=photos)
        if not failures and new_media != media and not db.replace_post_media(pid, post['media_raw'], new_media):
            _count("media_conflict")       # медиа поменяли, пока шла загрузка: следующий обход загрузит новые
            return
    except Exception as e:                 # сеть до первого запроса, медиа не JSON и т.п.: та же неудача, с повтором
        failures = [f"{type(e).__name__}: {e}"]
    now = clock.utc_now()
    if failures:
        state = db.urgent_media_failed(pid, "; ".join(failures), now, URGENT_MEDIA_TRIES,
                                       now + timedelta(minutes=URGENT_MEDIA_RETRY_MINUTES))
        if state is None:
            return                         # срочную решили иначе, пока шла загрузка
        attempt = (post.get('media_tries') or 0) + 1
        verdict = "срочная снята" if state == 'no_media' else f"повтор через {URGENT_MEDIA_RETRY_MINUTES} мин"
        log.warning(f"[URGENT] пост {pid} город {post['folder_id']}: медиа не загрузилось "
                    f"(попытка {attempt} из {URGENT_MEDIA_TRIES}, {verdict}): {'; '.join(failures)}")
        _count("no_media" if state == 'no_media' else "media_retry")
        return
    if db.urgent_media_loaded(pid, now):
        _ready(post, now)


def _ready(post: dict, now) -> None:
    _count("ready")
    _hour.setdefault("ages", []).append((now - post['news_at']).total_seconds())


# --- обход -----------------------------------------------------------------------

async def urgent_pass() -> None:
    """Один обход: срок, повторы медиа, по срочной из каждого города,
    уборка уведомлений."""
    now = clock.utc_now()
    _count("expired", db.expire_urgent(now))
    bot = get_bot()
    if bot is not None:
        for post in db.urgent_media_due(now, URGENT_MEDIA_PER_PASS):
            await _load_media(bot, post)
    model_answered = False
    for folder_id in db.urgent_turn(db.ai_filtered_folders()):
        outcome = await _check_next(bot, folder_id, model_answered)
        if outcome == "silent":
            break                          # скорее всего, модель недоступна: следующий обход
        model_answered = model_answered or outcome == "model"
    if bot is not None:
        await clear_notices_if_empty(bot)


def drop_cities_without_filter() -> None:
    """Город, у которого убрали ИИ-фильтр, выключается: срочные - только в
    городах с фильтром, и выключить такой город на экране нельзя (его там
    нет). Одно правило для отбора, экрана и уведомления. Список городов с
    фильтром меняет владелец в боте (#26): проверяется при старте и после
    каждой правки режима города (handlers/ai_filter.py)."""
    filtered = db.ai_filtered_folders()
    lost = [f for f, mode in db.urgent_modes().items() if mode != URGENT_OFF and f not in filtered]
    if lost:
        db.set_urgent_mode(lost, URGENT_OFF)
        log.warning(f"[URGENT] срочные выключены в городах без ИИ-фильтра: {sorted(lost)}")


async def urgent_worker() -> None:
    """Обход, пауза, обход - всё время жизни бота. Ошибка не останавливает
    очередь."""
    try:
        drop_cities_without_filter()
    except Exception as e:
        log.exception(f"[URGENT] проверка городов без фильтра упала: {type(e).__name__}: {e}")
    while True:
        try:
            await urgent_pass()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception(f"[URGENT] обход упал: {type(e).__name__}: {e}")
        await asyncio.sleep(URGENT_IDLE_SECONDS)


# --- публикация ------------------------------------------------------------------

def for_channel(urgent: dict) -> dict:
    """Что уйдёт в канал: пост с правкой админа - текстом срочной (если его
    правили; разметка - своя у каждого текста) и выбранными медиа
    (media_pick, None - все). Пост в базе не меняется (1.1)."""
    post = dict(urgent)
    if urgent.get('urgent_text'):
        post['text'], post['text_markup'] = urgent['urgent_text'], urgent.get('urgent_text_markup')
    post['media_pick'] = media_items.load_pick(urgent.get('urgent_media_pick'))
    return post


def _targets(channels: list) -> list:
    return [(ch['channel_id'], ch.get('signature')) for ch in channels]


async def publish_urgent(bot, post_id: int, by: int | None, progress=None) -> dict:
    """Срочная - в каналы её города через общую доставку (сверка, повторы,
    итог в базе, #81), с правкой текста и выбором медиа админа (1.1). by -
    админ (None - без админа, версия 2). progress - что показать, пока идёт
    отправка: progress(число каналов).
    Итог: {"outcome": missing | no_channels | stale | taken | already |
    failed | published, "channels": N, а для published и failed - sent, retrying,
    failed (как у publish_now) и dismissed - снято копий в других городах}."""
    urgent = db.get_urgent(post_id)
    if not urgent:
        return {"outcome": "missing", "channels": 0}
    channels = db.get_publish_channels_by_folder(urgent['folder_id'])
    if not channels:
        return {"outcome": "no_channels", "channels": 0}
    # Забрать срочную одной операцией: второй админ или запоздавшее нажатие
    # её не опубликует второй раз (23.10).
    if not db.claim_urgent(post_id):
        urgent = db.get_urgent(post_id)
        stale = urgent and urgent['urgent_status'] == 'ready' and is_stale(urgent)
        return {"outcome": "stale" if stale else "taken", "channels": len(channels)}
    from scheduler.delivery import publish_now
    try:
        if progress is not None:
            await progress(len(channels))
        # Правка могла прийти, пока срочную забирали: в канал - то, что в базе сейчас.
        result = await publish_now(bot, for_channel(db.get_urgent(post_id)), _targets(channels),
                                   folder_id=urgent['folder_id'])
    except BaseException:
        db.resolve_urgent(post_id)          # не висеть в 'publishing' до перезапуска
        raise
    summary = {"channels": len(channels), "sent": result["sent"], "retrying": result["retrying"],
               "failed": result["failed"], "dismissed": 0}
    if result["already"]:
        db.resolve_urgent(post_id)
        return {**summary, "outcome": "already"}
    if not (result["sent"] or result["retrying"]):
        log.error(f"[URGENT] пост {post_id} не опубликован ни в один канал - остаётся в очереди")
        db.release_urgent(post_id)
        return {**summary, "outcome": "failed"}
    db.set_urgent_published(post_id, by)
    return {**summary, "outcome": "published", "dismissed": db.dismiss_duplicate_urgent(post_id)}


# «Опубликовать все» (1.1, решение владельца 06.11): в каждом городе срочные
# от старых к свежим, самая старая уходит сразу, следующие того же города -
# через URGENT_ALL_GAP одна за другой; города - каждый своей очередью. Путь -
# слоты «Отложенных» (ORIGIN_ADMIN) и общая доставка: сверка, повторы, без
# дублей; удалить или перенести такую срочную можно в «Отложенных».
URGENT_ALL_GAP = timedelta(minutes=10)
NOT_SENT_NO_CHANNELS = "нет каналов"
NOT_SENT_TAKEN = "уже забрана другим админом или истекла"
NOT_SENT_HELD = "пост уже опубликован или стоит в отложенных"
NOT_SENT_FAILED = "не ушла в каналы"


_publish_all_lock = asyncio.Lock()


async def publish_all(bot, by: int, progress=None) -> dict:
    """Все срочные с экрана - в каналы. progress(текст) - пока идёт отправка.
    Итог: {"published", "queued", "dismissed", "not_sent": {причина: число}}.
    Два админа сразу - по очереди: каждая срочная и так забирается одной
    операцией, а очередь города строится от его самой старой срочной - без
    замка второй заход начал бы её заново (две «сразу» в одном городе)."""
    async with _publish_all_lock:
        return await _publish_all(bot, by, progress)


async def _publish_all(bot, by: int, progress) -> dict:
    by_city: dict = {}
    for urgent in reversed(db.urgent_on_screen()):            # от старых к свежим
        by_city.setdefault(urgent['folder_id'], []).append(urgent)
    result = {"published": 0, "queued": 0, "dismissed": 0, "not_sent": {}}

    def not_sent(reason: str, n: int = 1) -> None:
        result["not_sent"][reason] = result["not_sent"].get(reason, 0) + n

    from scheduler.delivery import deliver_new
    for number, (folder_id, items) in enumerate(by_city.items(), 1):
        channels = db.get_publish_channels_by_folder(folder_id)
        if not channels:
            not_sent(NOT_SENT_NO_CHANNELS, len(items))
            continue
        groups: dict = {}
        for channel_id, signature in _targets(channels):
            groups.setdefault(signature, []).append(str(channel_id))
        if progress is not None:               # до слотов: между созданием слота и его отправкой - без await
            await progress(f"Публикую срочные: город {number} из {len(by_city)}…")
        # Очередь города от прошлого захода ещё ждёт или ушла меньше 10 минут
        # назад - новые встают за ней, через тот же промежуток; сразу ничего не уходит.
        tail = db.urgent_queue_end(folder_id, sent_since=clock.utc_now() - URGENT_ALL_GAP)
        start = clock.utc_now() if tail is None else max(clock.utc_now(), tail + URGENT_ALL_GAP)
        place = 0
        for urgent in items:
            media = urgent.get('media_raw')
            # Текст и выбор медиа - из базы в транзакции очереди: правка, пришедшая
            # пока шли отправки этого захода, не теряется.
            slots = [{"channel_ids": ids, "scheduled_at": start + place * URGENT_ALL_GAP, "signature": signature,
                      "image_url": urgent.get('image_url'), "media_list": media, "folder_id": folder_id}
                     for signature, ids in groups.items()]
            slot_ids = db.queue_urgent_slots(urgent['id'], by, slots)
            if slot_ids == db.QUEUE_HELD:
                not_sent(NOT_SENT_HELD)
                continue
            if slot_ids == db.QUEUE_TAKEN:
                now = db.get_urgent(urgent['id'])
                if not (now and now['urgent_status'] == 'duplicate'):
                    not_sent(NOT_SENT_TAKEN)
                continue
            # Решение по срочной снимает её копии в других городах (01.09) - сразу,
            # а не после отправки: иначе копия ушла бы в этом же заходе.
            result["dismissed"] += db.dismiss_duplicate_urgent(urgent['id'])
            if place or tail is not None:
                result["queued"] += 1
            else:
                # Слоты подписей по одному: пока уходит первый, минутная задача может
                # забрать второй - deliver_new второй раз его не пошлёт.
                statuses = [(await deliver_new(bot, slot_id))["status"] for slot_id in slot_ids]
                if "sent" in statuses:
                    result["published"] += 1
                elif "pending" in statuses:
                    result["queued"] += 1          # повтор в ближайшие минуты
                else:
                    not_sent(NOT_SENT_FAILED)
            place += 1
    log.info(f"[URGENT] админ {by}: опубликовать все - опубликовано {result['published']}, "
             f"в очереди {result['queued']}, снято дублей {result['dismissed']}, не ушло {result['not_sent']}")
    return result


def publish_all_text(result: dict) -> str:
    """«Опубликовано 12, в очереди 5, не ушло 1 (нет каналов)»."""
    text = f"Опубликовано {result['published']}, в очереди {result['queued']}"
    if result["dismissed"]:
        text += f", снято дублей {result['dismissed']}"
    if result["not_sent"]:
        reasons = ", ".join(f"{reason}: {n}" for reason, n in result["not_sent"].items())
        text += f", не ушло {sum(result['not_sent'].values())} ({reasons})"
    return text


# --- уведомление -----------------------------------------------------------------

def is_stale(urgent: dict) -> bool:
    """Новость старше URGENT_MAX_AGE_HOURS - уже не срочная (обход мог ещё не
    снять её по сроку)."""
    return urgent['news_at'] < urgent_fresh_since()


def cities_word(n: int) -> str:
    """«в 1 городе», «в 21 городе», «в 2 городах», «в 11 городах»."""
    return "городе" if n % 10 == 1 and n % 100 != 11 else "городах"


def notice_text(count: int, cities: int) -> str:
    return f"Новых срочных: {count} в {cities} {cities_word(cities)}"


async def delete_notice(bot, admin_id: int) -> None:
    """Убирает уведомление админа, если оно есть."""
    saved = db.get_bot_message(notice_key(admin_id))
    if not saved:
        return
    try:
        await bot.delete_message(saved['message_id'])
    except Exception as e:
        log.warning(f"[URGENT] уведомление админа {admin_id} не удалилось: {type(e).__name__}: {e}")
    db.delete_bot_message(notice_key(admin_id))


async def send_urgent_notices() -> None:
    """Раз в час: админу с включёнными уведомлениями - сколько новых срочных
    появилось с прошлого уведомления (первое - за последний час). Новых нет -
    ничего не шлём."""
    bot = get_bot()
    if bot is None:
        return
    # Граница - на секунду раньше: срочная, показанная в эту же секунду уже
    # после подсчёта, иначе не попала бы ни в это уведомление, ни в следующее
    # (время в базе - до секунды).
    upto = clock.utc_now().replace(microsecond=0) - timedelta(seconds=1)
    keyboard = inline_keyboard([[btn_callback(NOTICE_BUTTON, NOTICE_PAYLOAD)]])
    for admin_id in ADMIN_IDS:
        try:
            settings = db.urgent_admin(admin_id)
            if not settings['notify']:
                continue
            count, cities = db.new_urgent_between(settings['last_notice_at'] or upto - timedelta(hours=1), upto)
            if not count:
                continue
            await delete_notice(bot, admin_id)
            reply = await bot.send_message_to_user(admin_id, notice_text(count, cities), attachments=[keyboard])
            mid = message_id_of(reply)
            if mid:
                db.save_bot_message(notice_key(admin_id), admin_id, mid)
            else:                          # ушло, но убрать его бот не сможет; повторять пуш не будем
                log.warning(f"[URGENT] уведомление админу {admin_id}: MAX не вернул номер сообщения")
            db.set_urgent_notice_at(admin_id, upto)
            _count("notices")
        except Exception as e:
            log.error(f"[URGENT] уведомление админу {admin_id} не ушло: {type(e).__name__}: {e}")


async def clear_notices_if_empty(bot) -> None:
    """Срочных на экране не осталось - уведомления убираются."""
    if db.urgent_queue_counts():
        return
    for admin_id in ADMIN_IDS:
        await delete_notice(bot, admin_id)


# --- строка лога -----------------------------------------------------------------

def urgent_line() -> str:
    """Срочные за час одной строкой и обнуление счётчиков:
    [URGENT] queued=40 checked=31 model=27 rejected=4 ready=25 media_retry=1 no_media=1
             media_conflict=0 expired=2 noverdict=0 unchecked=0 notices=2 now: check=3 media=1 ready=12 cities=1 age=95s/300s
    queued - поставлено в очередь; checked - решено моделью (model - из них
    вызовов модели, остальные - вердикт доливки пула); ready - показано
    админам; media_retry / no_media - медиа не загрузилось (повтор / снята);
    media_conflict - медиа поменяли во время загрузки (загрузится заново);
    expired - истекли; noverdict - модель не ответила (unchecked - модель
    отвечала другим, а по этому посту молчала URGENT_CHECK_TRIES раза); notices - уведомлений;
    now - сколько сейчас ждёт модели, медиа, админа; cities - включено
    городов; age - средний/наибольший возраст новости на момент показа."""
    h = _hour
    ages = h.get("ages", [])
    age = f"{sum(ages) / len(ages):.0f}s/{max(ages):.0f}s" if ages else "-"
    now = db.urgent_status_counts()
    cities = sum(1 for mode in db.urgent_modes().values() if mode != URGENT_OFF)
    keys = ("queued", "checked", "model", "rejected", "ready", "media_retry", "no_media", "media_conflict",
            "expired", "noverdict", "unchecked", "notices")
    line = ("[URGENT] " + " ".join(f"{k}={h.get(k, 0)}" for k in keys)
            + f" now: check={now.get('check', 0)} media={now.get('media', 0)} ready={now.get('ready', 0)}"
            + f" cities={cities} age={age}")
    h.clear()
    return line


def log_urgent() -> None:
    log.info(urgent_line())
