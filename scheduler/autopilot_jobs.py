import asyncio
import json
import logging
from datetime import datetime, timedelta, date
from typing import List, Dict

from database import db
from utils import clock
from bot_instance import get_bot
from max_api import Markup, message_id_of
from config import ADMIN_IDS, admin_notices_enabled
from utils.ai_filter import classify_post
from scheduler.ai_settings import record_verdict

log = logging.getLogger(__name__)


def _normalize_title(text: str) -> str:
    if not text:
        return ""
    return text.strip()[:50].lower()


NO_VERDICT_LIMIT = 3            # постов без вердикта подряд - и план дальше без модели
PLAN_RETRY_MINUTES = 30         # план не добран из-за моделей - новая попытка через столько
_RETRY_FORMAT = "%Y-%m-%d %H:%M"  # plan_state.retry_at - МСК, строкой: сравнивается как строка
# Папки, чья текущая сборка плана не добрана из-за моделей. Живёт одну сборку
# (build_autopilot_plan сбрасывает, run_autopilot_planner читает сразу после);
# всё, что нужно между сборками и после перезапуска, - в базе (plan_state, #81).
_plan_short: set = set()


async def _build_plan(folder_id: int, needed: int, slots: List[str], folder_name: str,
                       posts_per_day: int = None, date_str: str = None) -> List[Dict]:
    """
    Посты для пустых слотов плана: самые свежие кандидаты, которые прошли
    ИИ-фильтр (проверенные раньше берутся без модели).

    05.10 (#23, справедливая очередь): проверка идёт только до заполнения
    слотов. Раньше (с 14.08) после этого проверялся ещё весь резерв города
    "для Заменить": планы строятся по городам по очереди, и план второго города
    ждал резерв первого. Резерв теперь целиком у фоновой доливки
    (ai_pool_worker), которая работает весь день и наполняет пулы всех городов
    поровну.

    Приоритет в очереди к модели: пока в плане реально есть пустые слоты -
    "слот"; если параллельно (ручное переформирование того же города) слоты уже
    заполнены - фон. Пустые слоты проверяются живым запросом к БД на каждой
    итерации, а не по счётчику needed, посчитанному один раз в начале.
    """
    settings = db.ai_settings(folder_id)          # одни настройки фильтра на всю сборку
    reserve_multiplier = 3 if settings else 5
    candidates = db.get_posts_for_autopilot(folder_id, limit=needed * reserve_multiplier)
    seen = set()
    selected = []
    # 14.10: без вердикта модели пост в план не идёт (раньше - fail open, и так
    # в канал проходила реклама). Один пост без вердикта - ещё не сбой (модель
    # могла споткнуться на нём); NO_VERDICT_LIMIT подряд - модели лежат, и
    # каждый следующий пост ждал бы того же таймаута: дальше без модели.
    no_verdict = 0          # непроверенные посты, которые не взяты
    in_a_row = 0
    for post in candidates:
        if len(selected) >= needed:
            break
        norm = _normalize_title(post.get('text') or post.get('title') or '')
        if norm and norm in seen:
            continue

        passed = True
        if settings:
            # Список кандидатов прочитан в начале сборки, а вердикт поста могла
            # тем временем сбросить или сделать отказом правка настроек фильтра.
            now_post = db.get_post_by_id(post['id'])
            if not now_post or now_post.get('is_posted') or now_post.get('ai_reject_reason'):
                continue
            if now_post.get('ai_model'):
                passed = True  # уже проверен ранее и прошёл
            elif in_a_row >= NO_VERDICT_LIMIT:
                no_verdict += 1
                continue
            else:
                background = False
                if posts_per_day is not None and date_str is not None:
                    occupied_now = db.get_scheduled_slots_today(folder_id, target_date=date_str)
                    background = (len(occupied_now) + len(selected)) >= posts_per_day
                result = await classify_post(post.get('text') or '', settings=settings, source="автопилот",
                                             post_id=post['id'], background=background)
                if not result.get('model'):
                    no_verdict += 1
                    in_a_row += 1
                    continue     # заголовок не занят: дубль, у которого вердикт есть, ещё может пройти
                in_a_row = 0
                passed = record_verdict(post['id'], settings, result)
                if passed is None:
                    # Настройки города поменялись во время сборки: этот вердикт не
                    # нужен, дальше - по новым (иначе модель зря проверяла бы
                    # каждый оставшийся пост). Фильтр выключили - проверять нечем.
                    no_verdict += 1
                    settings = db.ai_settings(folder_id)
                    if settings is None:
                        break
                    continue

        seen.add(norm)
        if passed:
            selected.append(post)

    if no_verdict and len(selected) < needed:
        # Самые свежие посты не проверены, а проверить их нечем: добираем
        # одобренными из пула "Заменить" (свежие, не в плане) - их там
        # posts_per_day * POOL_SIZE_FACTOR, и они ниже в списке кандидатов.
        taken = {p['id'] for p in selected}
        for post in db.get_posts_for_replacement(folder_id, limit=needed * 3, checked_only=True):
            if len(selected) >= needed:
                break
            norm = _normalize_title(post.get('text') or post.get('title') or '')
            if post['id'] in taken or (norm and norm in seen):
                continue
            seen.add(norm)
            selected.append(post)
    if no_verdict:
        log.warning(f"[AI-фильтр] план [{folder_name}]: модели не ответили, {no_verdict} "
                    f"непроверенных постов не взяты, в плане {len(selected)} из {needed}")
        # Повтор и "ИИ-проверка недоступна" - только когда модели лежат, а не
        # когда споткнулись на паре постов в городе, где постов просто мало.
        if in_a_row >= NO_VERDICT_LIMIT and len(selected) < needed:
            _plan_short.add(folder_id)
    return selected


def _slots_to_datetimes(slots: List[str], now_utc: datetime,
                         base_date: date = None) -> List[datetime]:
    """Переводит слоты МСК в datetime UTC."""
    result = []
    now_msk = clock.to_msk(now_utc)
    if base_date is None:
        base_date = now_msk.date()

    for slot in slots:
        h, m = map(int, slot.split(":"))
        dt_msk = datetime.combine(base_date, datetime.min.time().replace(hour=h, minute=m))
        dt_utc = clock.msk_to_utc(dt_msk)
        result.append(dt_utc)
    return result


async def build_autopilot_plan(folder_id: int):
    _plan_short.discard(folder_id)       # флаг - про эту сборку, не про прошлую
    folder = db.get_folder_by_id(folder_id)
    folder_name = folder['name'] if folder else f"Город #{folder_id}"

    settings = db.get_autopilot_settings(folder_id)
    if not settings or not settings['is_enabled']:
        return [], folder_name

    posts_per_day = settings['posts_per_day']
    slots = settings['slots']

    if not slots:
        log.warning(f"Автопилот [{folder_name}]: нет слотов")
        return [], folder_name

    channels = db.get_publish_channels_by_folder(folder_id)
    if not channels:
        log.warning(f"Автопилот [{folder_name}]: нет каналов")
        return [], folder_name

    channel_ids = [c['channel_id'] for c in channels]
    signature = channels[0].get('signature') if channels else None

    now_utc = clock.utc_now()
    now_msk = clock.to_msk(now_utc)
    today_date = now_msk.date()
    tomorrow_date = (now_msk + timedelta(days=1)).date()
    today_str = today_date.strftime("%Y-%m-%d")
    tomorrow_str = tomorrow_date.strftime("%Y-%m-%d")

    MIN_GAP_MINUTES = 60
    existing_times = db.get_scheduled_times_today(folder_id, target_date=today_str)
    existing_times += db.get_scheduled_times_today(folder_id, target_date=tomorrow_str)

    all_scheduled = []

    for target_date, date_str in [(today_date, today_str), (tomorrow_date, tomorrow_str)]:
        occupied = db.get_scheduled_slots_today(folder_id, target_date=date_str)

        if len(occupied) >= posts_per_day:
            log.info(f"Автопилот [{folder_name}] {date_str}: план полный ({len(occupied)}/{posts_per_day})")
            continue

        free_slots = [s for s in slots if s not in occupied]

        # Для сегодняшнего дня — убираем уже прошедшие слоты
        if target_date == today_date:
            now_msk_str = now_msk.strftime("%H:%M")
            free_slots = [s for s in free_slots if s > now_msk_str]

        if not free_slots:
            log.info(f"Автопилот [{folder_name}] {date_str}: все слоты заняты или прошли")
            continue

        needed = min(len(free_slots), posts_per_day - len(occupied))
        posts = await _build_plan(folder_id, needed, free_slots, folder_name, posts_per_day, date_str)

        if not posts:
            log.warning(f"Автопилот [{folder_name}] {date_str}: нет постов")
            models_down = folder_id in _plan_short
            reason = ("ИИ-проверка сейчас недоступна, план доберётся при следующей попытке"
                      if models_down else f"Нет постов для плана на {date_str}.")
            # Пока модели лежат, план повторяется каждые PLAN_RETRY_MINUTES -
            # сообщение об этом одно на город в день, и после перезапуска тоже.
            already_told = models_down and db.get_plan_state(folder_id)["ai_down_told"] == today_str
            if models_down:
                db.set_plan_state(folder_id, ai_down_told=today_str)
            if target_date == today_date and not already_told:
                bot = get_bot()
                if bot:
                    chat_id = db.get_admin_chat(ADMIN_IDS[0]) if ADMIN_IDS else None
                    if chat_id:
                        try:
                            await bot.send_message(
                                chat_id=chat_id,
                                text=f"Автопилот — {folder_name}\n\n{reason}"
                            )
                        except Exception as e:
                            log.error(f"Ошибка уведомления: {e}")
            continue

        slot_times = _slots_to_datetimes(free_slots[:len(posts)], now_utc, base_date=target_date)

        # Пока модель проверяла посты, план этого города мог собрать кто-то ещё
        # ("Пересобрать" на другом экране, плановая задача): занятое время и
        # посты читаются заново, и до записи нет await (23.10).
        existing_times = (db.get_scheduled_times_today(folder_id, target_date=today_str)
                          + db.get_scheduled_times_today(folder_id, target_date=tomorrow_str))
        skipped = 0
        for post, slot_time in zip(posts, slot_times):
            too_close = any(
                abs((slot_time - t).total_seconds()) < MIN_GAP_MINUTES * 60
                for t in existing_times
            )
            if too_close or db.is_post_scheduled(post['id']):
                skipped += 1
                continue

            sid = db.add_scheduled_post(
                post_id=post['id'],
                channel_ids=channel_ids,
                scheduled_at=slot_time,
                text=post.get('text'),
                text_markup=post.get('text_markup'),     # форматирование админа - вместе с текстом (#92)
                image_url=post.get('image_url'),
                signature=signature,
                folder_id=folder_id,
                media_list=json.dumps(post.get('media_urls') or []),
            )
            all_scheduled.append((sid, post, slot_time))
            existing_times.append(slot_time)

        if skipped:
            log.info(f"Автопилот [{folder_name}] {date_str}: пропущено по зазору: {skipped}")

        day_count = sum(1 for s in all_scheduled if s[2].date() == target_date)
        log.info(f"Автопилот [{folder_name}] {date_str}: запланировано {day_count} постов")

    log.info(f"Автопилот [{folder_name}]: итого {len(all_scheduled)} постов")
    await send_morning_report(folder_id)
    return all_scheduled, folder_name


async def send_morning_report(folder_id: int):
    """Обновляет единую сводку плана для всех городов. Города и посты
    считаются по базе: ждущие слоты плана включённых городов. Раньше города
    копились в памяти, и после перезапуска сводка показывала меньше (#81)."""
    if not admin_notices_enabled():
        return

    settings = db.get_autopilot_settings(folder_id)
    if not settings or not settings['is_enabled']:
        return

    scheduled = db.get_scheduled_by_folder(folder_id)
    if not scheduled:
        return

    bot = get_bot()
    if not bot:
        return

    enabled = {s['folder_id'] for s in db.get_all_autopilot_settings() if s['is_enabled']}
    waiting = {fid: cnt for fid, cnt in db.get_scheduled_count_by_folder().items() if fid in enabled}
    total_posts = sum(waiting.values())

    from max_api import btn_callback, inline_keyboard
    text = Markup("<b>План на сегодня</b>\n\nГородов: {}\nВсего постов: {}").format(
        len(waiting), total_posts)
    kb = inline_keyboard([[btn_callback("Подробнее", "menu_today")]])

    for user_id in ADMIN_IDS:
        chat_id = db.get_admin_chat(user_id)
        if not chat_id:
            continue
        try:
            key = f"plan_summary_{user_id}"
            saved = db.get_bot_message(key)
            if saved:
                try:
                    await bot.edit_message(saved['message_id'], text, attachments=[kb])
                    continue
                except Exception:
                    db.delete_bot_message(key)
            resp = await bot.send_message(chat_id=chat_id, text=text, attachments=[kb])
            mid = message_id_of(resp)
            if mid:
                db.save_bot_message(key, chat_id, mid)
        except Exception as e:
            log.error(f"Ошибка сводки user={user_id}: {e}")


async def run_autopilot_planner():
    """
    Джоба — каждую минуту проверяет время плана.

    18.08: раньше было строгое равенство plan_time == current_time - если тик
    в ровно эту минуту не успевал выполниться (например, предыдущий проход
    для другого города ещё не освободился - max_instances=1) или бот в этот
    момент был занят долгой доклассификацией резерва, минута утекала и город
    оставался без плана до следующего дня, равенство больше не срабатывало.
    Теперь: current_time >= plan_time (наступило время или уже прошло) плюс
    отметка "план за этот день уже строился" не даёт строить его повторно -
    попытка происходит один раз, но не обязательно ровно в нужную минуту.

    22.10 (#81): отметка и время повтора недобранного плана - в базе
    (plan_state), а не в памяти. Раньше перезапуск днём строил план всех
    городов заново, а повтор недобранного наступал сразу. Отметка ставится
    после сборки: процесс, остановленный посреди сборки, достроит план после
    перезапуска (сборка заполняет только свободные слоты).
    """
    now_msk = clock.msk_now()
    current_time = now_msk.strftime("%H:%M")
    today_str = now_msk.strftime("%Y-%m-%d")

    all_settings = db.get_all_autopilot_settings()
    for settings in all_settings:
        folder_id = settings['folder_id']
        plan_time = settings.get('plan_time')
        if not plan_time or current_time < plan_time:
            continue
        state = db.get_plan_state(folder_id)
        if state["attempted_date"] == today_str:
            continue
        if state["retry_at"] and state["retry_at"] > now_msk.strftime(_RETRY_FORMAT):
            continue
        try:
            await build_autopilot_plan(folder_id)
        except Exception as e:
            log.error(f"Ошибка планировщика для папки {folder_id}: {e}")
        if folder_id in _plan_short:
            # 14.10: модели не ответили, план не добран. Строится заново через
            # PLAN_RETRY_MINUTES - достраиваются только свободные слоты.
            retry_at = now_msk + timedelta(minutes=PLAN_RETRY_MINUTES)
            db.set_plan_state(folder_id, attempted_date=None, retry_at=retry_at.strftime(_RETRY_FORMAT), short=1)
            log.warning(f"Автопилот папки {folder_id}: план не добран из-за ИИ-проверки, "
                        f"новая попытка через {PLAN_RETRY_MINUTES} мин")
        else:
            db.set_plan_state(folder_id, attempted_date=today_str, retry_at=None, short=0)


# --- Фоновая доливка пула проверенных постов (#23, 05.10) ---------------------
#
# Пул города - свежие посты (database.POOL_FRESH_HOURS), уже проверенные ИИ и
# одобренные: из них "Заменить" берёт пост мгновенно. Цель - posts_per_day *
# POOL_SIZE_FACTOR. Доливка работает весь день справедливой очередью: за один
# круг каждый город с неполным пулом получает не больше POOL_BATCH проверок,
# следующий круг начинается с города после последнего обслуженного. Раньше
# города обходились по порядку и каждому сразу давалось до "нехватка x 3"
# проверок: город, где почти всё отклоняется (Казань 04.10: 81% отказов, пул 0
# из 30), занимал модель часами, и города в конце списка (Ярославль) не
# получали ни одной проверки.
# Приоритет в очереди к модели - фон (3): "Заменить", слоты плана и "Срочные"
# идут впереди. Доливка кладёт в очередь по одному посту и ждёт ответа, так что
# перед "Заменить" никогда не стоит пачка фоновых проверок.
#
# 13.10: город, где нажали "Заменить", - "голодный" (mark_hungry): доливка даёт
# ему порцию перед каждым городом круга, пока пул не вернётся к цели. На qwen круг по
# всем городам идёт порядка часа, и активный город, где "Заменить" жмут десятки
# раз в день (Ростов 10.10: 66), доходил до конца пула и ждал проверки на лету.
# Размер пула - posts_per_day * 2 вместо * 3: пул теперь обновляется каждые
# сутки, и лишние посты в тихих городах только тратили бы проверки.

POOL_SIZE_FACTOR = 2        # пул = posts_per_day * 2
POOL_BATCH = 3              # проверок на город за круг (и за подход голодного города)
POOL_IDLE_SECONDS = 10      # пауза, когда за круг не было ни одной проверки

_pool_cursor: int | None = None          # папка, обслуженная последней
_pool_hour: dict = {}                    # папка -> {"checked", "rejected", "first"} с прошлой [AI_POOL]
_hungry: dict = {}                       # голодные папки по порядку нажатий (dict как упорядоченное множество)


def pool_target(settings: dict) -> int:
    return settings['posts_per_day'] * POOL_SIZE_FACTOR


def mark_hungry(folder_id: int) -> None:
    """В городе нажали "Заменить": доливка обслужит его раньше очереди.
    Повторные нажатия не плодят работу - город просто остаётся в списке."""
    if db.is_ai_filtered(folder_id):
        _hungry[folder_id] = None


def _pool_folders() -> list:
    """Города с автопилотом и ИИ-фильтром, по номеру папки, начиная со
    следующего после последнего обслуженного."""
    filtered = db.ai_filtered_folders()
    folders = sorted((s for s in db.get_all_autopilot_settings() if s['folder_id'] in filtered),
                     key=lambda s: s['folder_id'])
    if _pool_cursor is None:
        return folders
    after = [s for s in folders if s['folder_id'] > _pool_cursor]
    return after + [s for s in folders if s['folder_id'] <= _pool_cursor]


async def _refill_batch(settings: dict, *, first: bool = False) -> tuple:
    """Одна порция доливки города: до POOL_BATCH проверок, не больше нехватки.
    Возвращает (вердиктов, была ли работа). Работы нет - пул полон или нет
    свежих непроверенных постов."""
    folder_id = settings['folder_id']
    missing = pool_target(settings) - db.get_ai_pool_count(folder_id)
    if missing <= 0:
        return 0, False
    filter_settings = db.ai_settings(folder_id)
    if filter_settings is None:
        return 0, False                     # фильтр выключили, пока шла очередь городов
    candidates = db.get_unclassified_posts_for_autopilot(folder_id, limit=min(POOL_BATCH, missing))
    if not candidates:
        return 0, False
    folder = db.get_folder_by_id(folder_id)
    folder_name = folder['name'] if folder else f"Город #{folder_id}"
    stats = _pool_hour.setdefault(folder_id, {"checked": 0, "rejected": 0, "first": 0})
    verdicts = 0
    for post in candidates:
        # Пока доливка ждала модель, пост мог проверить другой путь ("Заменить",
        # срочные): вторая проверка - лишние деньги. Пост плана без вердикта
        # доливка проверяет первым (get_unclassified_posts_for_autopilot).
        current = db.get_post_by_id(post['id'])
        if not current or current.get('ai_model'):
            continue
        try:
            result = await classify_post(post.get('text') or '', settings=filter_settings,
                                         source="автопилот", post_id=post['id'], background=True)
        except Exception as e:
            log.error(f"Пул ИИ-фильтра [{folder_name}]: ошибка классификации поста {post['id']}: {e}")
            continue
        if not result.get('model'):
            # Вердикта нет (модели недоступны) - сохранять нечего;
            # пост останется непроверенным и придёт в следующий раз.
            continue
        if not db.save_ai_verdict(post['id'], filter_settings, result):
            # Пока пост ждал в очереди к модели, его проверил другой путь (его
            # вердикт главный), или настройки города поменялись (вердикт по
            # старым не нужен): не записываем. Если
            # поменялись - остаток порции не проверяется по старым: следующая
            # порция прочитает новые.
            now_settings = db.ai_settings(folder_id)
            if now_settings is None or now_settings.version != filter_settings.version:
                return verdicts, True
            continue
        stats["checked"] += 1
        if first:
            stats["first"] += 1
        verdicts += 1
        if not result['passed']:
            stats["rejected"] += 1
    return verdicts, True


async def _serve_hungry() -> int:
    """Одна порция доливки каждому голодному городу по порядку нажатий.
    Город с неполным пулом остаётся в списке (в конец) и получит следующую
    порцию перед следующим городом круга: голодный город берёт примерно
    половину времени модели, но не всё - город, где отклоняется почти всё
    (Казань 04.10: 81%), не занимает модель на десятки минут. Город выходит из
    списка, когда доливать нечего (пул полон или свежих непроверенных нет) или
    модель не дала ни одного вердикта (недоступна: не крутимся впустую,
    следующее нажатие снова поставит город первым)."""
    verdicts = 0
    for folder_id in list(_hungry):
        _hungry.pop(folder_id, None)
        settings = db.get_autopilot_settings(folder_id)
        if not settings or not settings.get('is_enabled'):
            continue
        got, had_work = await _refill_batch({**settings, 'folder_id': folder_id}, first=True)
        verdicts += got
        if had_work and got:
            _hungry[folder_id] = None
    return verdicts


async def refill_round() -> int:
    """Один круг доливки. Перед каждым городом круга - по порции голодным
    городам, так что нажатие "Заменить" ждёт не круга, а самое большее порции
    одного города.
    Возвращает число вынесенных вердиктов (0 - работы не было или модель
    недоступна)."""
    global _pool_cursor
    verdicts = 0
    for settings in _pool_folders():
        verdicts += await _serve_hungry()
        got, had_work = await _refill_batch(settings)
        verdicts += got
        if had_work:
            _pool_cursor = settings['folder_id']
    # Конец круга: голодные, кому ещё не хватает, дальше идут порциями сами -
    # следующий круг начнётся сразу, раз вердикты были.
    verdicts += await _serve_hungry()
    return verdicts


async def ai_pool_worker():
    """Работает всё время жизни бота: круг за кругом, пауза, если работы нет.
    Ошибка круга не останавливает доливку."""
    while True:
        try:
            verdicts = await refill_round()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception(f"Пул ИИ-фильтра: круг упал: {e}")
            verdicts = 0
        if not verdicts:
            await asyncio.sleep(POOL_IDLE_SECONDS)


def ai_pool_line() -> str:
    """Состояние пулов одной строкой (#23), раз в час:
    [AI_POOL] 26 Ярославль 12/30 +15 rej=3 wait=303; 8 Казань 4/30 +9 rej=7 wait=236; avg=24s/41
    готово/цель, проверено и отклонено доливкой за час (first= - из них вне
    очереди, после "Заменить"), сколько свежих постов ждёт проверки;
    avg - среднее время проверки моделью (с ожиданием в очереди) и их число за
    час по всем источникам; api/fallback - ответы внешней модели и запасной
    вместо неё, api_avg - среднее время ответа внешней без очереди (14.10),
    cost - рубли за ответы внешней (#53). Обнуляет счётчики часа."""
    from utils.ai_filter import take_latency, take_model_stats
    parts = []
    filtered = db.ai_filtered_folders()
    for settings in sorted(db.get_all_autopilot_settings(), key=lambda s: s['folder_id']):
        folder_id = settings['folder_id']
        if folder_id not in filtered:
            continue
        folder = db.get_folder_by_id(folder_id)
        name = db.ai_city(folder_id)['city'] or (folder['name'] if folder else f"#{folder_id}")
        stats = _pool_hour.get(folder_id, {"checked": 0, "rejected": 0, "first": 0})
        first = f" first={stats['first']}" if stats.get('first') else ""
        parts.append(f"{folder_id} {name} {db.get_ai_pool_count(folder_id)}/"
                     f"{pool_target(settings)} +{stats['checked']}{first} "
                     f"rej={stats['rejected']} wait={db.count_unclassified_posts_for_autopilot(folder_id)}")
    _pool_hour.clear()
    count, seconds = take_latency()
    avg = f"{seconds / count:.0f}s/{count}" if count else "-/0"
    models = take_model_stats()
    api_avg = f" api_avg={models['api_seconds'] / models['api']:.1f}s" if models['api'] else ""
    return ("[AI_POOL] " + "; ".join(parts) + f"; avg={avg}; "
            f"api={models['api']}{api_avg} fallback={models['fallback']} cost={models['cost_rub']:.2f}RUB")


def log_ai_pool() -> None:
    log.info(ai_pool_line())
