import json
import logging
from datetime import datetime, timedelta, date
from typing import List, Dict, Optional

from database import Database
from bot_instance import get_bot
from config import ADMIN_IDS
from utils.ai_filter import classify_post, ENABLED_FOLDER_IDS

db = Database()
log = logging.getLogger(__name__)

_plan_summary_date: str = ""
_plan_cities_count: int = 0


def _normalize_title(text: str) -> str:
    if not text:
        return ""
    return text.strip()[:50].lower()


async def _build_plan(folder_id: int, needed: int, slots: List[str], folder_name: str,
                       posts_per_day: int = None, date_str: str = None) -> List[Dict]:
    """
    14.08: резерв доклассифицируется целиком, не только до набора needed - иначе
    часть кандидатов остаётся непроверенной, и "Заменить" вынужден классифицировать
    их вживую после нажатия кнопки. Уже проверенные ранее (post['ai_model'] заполнен)
    повторно не классифицируются - раз они в выборке, значит уже прошли (см.
    get_posts_for_autopilot, она отсеивает отклонённые по ai_reject_reason).

    Приоритет в общей очереди к ollama: пока в плане реально остаются пустые
    слоты - высокий приоритет (наравне с "заполняет слот"). Как только слоты
    заполнены и цикл просто доливает резерв про запас - приоритет ниже, могут
    подождать позади срочных (см. ai_filter._priority_for). "Есть ли ещё пустые
    слоты" проверяется живым запросом к БД на каждой итерации, а не по счётчику
    needed, посчитанному один раз в начале - если posts_per_day/date_str не
    переданы (папка не в ENABLED_FOLDER_IDS), проверка не нужна, background
    всегда False.
    """
    reserve_multiplier = 3 if folder_id in ENABLED_FOLDER_IDS else 5
    candidates = db.get_posts_for_autopilot(folder_id, limit=needed * reserve_multiplier)
    seen = set()
    selected = []
    for post in candidates:
        norm = _normalize_title(post.get('text') or post.get('title') or '')
        if norm and norm in seen:
            continue
        seen.add(norm)

        passed = True
        if folder_id in ENABLED_FOLDER_IDS:
            if post.get('ai_model'):
                passed = True  # уже проверен ранее и прошёл
            else:
                background = False
                if posts_per_day is not None and date_str is not None:
                    occupied_now = db.get_scheduled_slots_today(folder_id, target_date=date_str)
                    background = (len(occupied_now) + len(selected)) >= posts_per_day
                result = await classify_post(post.get('text') or '', folder_id=folder_id, city=folder_name, source="автопилот", post_id=post['id'], background=background)
                if result.get('model'):
                    db.set_ai_model(post['id'], result['model'])
                passed = result['passed']
                if not passed:
                    db.set_ai_reject_reason(post['id'], result['reason'])

        if passed and len(selected) < needed:
            selected.append(post)
        # цикл НЕ прерываем на needed - доклассифицируем весь резерв, чтобы прошедшие
        # проверку посты уже лежали готовыми (ai_model заполнен) для "Заменить"
    return selected


def _slots_to_datetimes(slots: List[str], now_utc: datetime,
                         base_date: date = None) -> List[datetime]:
    """Переводит слоты МСК в datetime UTC."""
    result = []
    now_msk = now_utc + timedelta(hours=3)
    if base_date is None:
        base_date = now_msk.date()

    for slot in slots:
        h, m = map(int, slot.split(":"))
        dt_msk = datetime.combine(base_date, datetime.min.time().replace(hour=h, minute=m))
        dt_utc = dt_msk - timedelta(hours=3)
        result.append(dt_utc)
    return result


async def build_autopilot_plan(folder_id: int):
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

    now_utc = datetime.utcnow()
    now_msk = now_utc + timedelta(hours=3)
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
            if target_date == today_date:
                bot = get_bot()
                if bot:
                    chat_id = db.get_admin_chat(ADMIN_IDS[0]) if ADMIN_IDS else None
                    if chat_id:
                        try:
                            await bot.send_message(
                                chat_id=chat_id,
                                text=f"Автопилот — {folder_name}\n\nНет постов для плана на {date_str}."
                            )
                        except Exception as e:
                            log.error(f"Ошибка уведомления: {e}")
            continue

        slot_times = _slots_to_datetimes(free_slots[:len(posts)], now_utc, base_date=target_date)

        skipped = 0
        for post, slot_time in zip(posts, slot_times):
            too_close = any(
                abs((slot_time - t).total_seconds()) < MIN_GAP_MINUTES * 60
                for t in existing_times
            )
            if too_close:
                skipped += 1
                continue

            sid = db.add_scheduled_post(
                post_id=post['id'],
                channel_ids=channel_ids,
                scheduled_at=slot_time,
                text=post.get('text'),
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
    """Обновляет единую сводку плана для всех городов."""
    global _plan_summary_date, _plan_cities_count

    settings = db.get_autopilot_settings(folder_id)
    if not settings or not settings['is_enabled']:
        return

    scheduled = db.get_scheduled_by_folder(folder_id)
    if not scheduled:
        return

    bot = get_bot()
    if not bot:
        return

    today = (datetime.utcnow() + timedelta(hours=3)).strftime("%Y-%m-%d")

    if _plan_summary_date != today:
        _plan_summary_date = today
        _plan_cities_count = 0

    _plan_cities_count += 1

    all_settings = db.get_all_autopilot_settings()
    total_posts = sum(
        len(db.get_scheduled_by_folder(s['folder_id']))
        for s in all_settings if s['is_enabled']
    )

    from max_api import btn_callback, inline_keyboard
    text = (
        f"<b>План на сегодня</b>\n\n"
        f"Городов: {_plan_cities_count}\n"
        f"Всего постов: {total_posts}"
    )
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
                    await bot.edit_message(saved['message_id'], text, attachments=[kb], format="html")
                    continue
                except Exception:
                    db.delete_bot_message(key)
            resp = await bot.send_message(chat_id=chat_id, text=text, attachments=[kb], format="html")
            mid = resp.get('message', {}).get('body', {}).get('mid') if resp else None
            if mid:
                db.save_bot_message(key, chat_id, mid)
        except Exception as e:
            log.error(f"Ошибка сводки user={user_id}: {e}")


_last_planned_date: dict = {}  # folder_id -> "YYYY-MM-DD" - за какой день план уже пытались строить


async def run_autopilot_planner():
    """
    Джоба — каждую минуту проверяет время плана.

    18.08: раньше было строгое равенство plan_time == current_time - если тик
    в ровно эту минуту не успевал выполниться (например, предыдущий проход
    для другого города ещё не освободился - max_instances=1) или бот в этот
    момент был занят долгой доклассификацией резерва, минута утекала и город
    оставался без плана до следующего дня, равенство больше не срабатывало.
    Теперь: current_time >= plan_time (наступило время или уже прошло) плюс
    _last_planned_date не даёт пытаться строить план повторно в тот же день -
    попытка происходит один раз, но не обязательно ровно в нужную минуту.
    """
    now_msk = datetime.utcnow() + timedelta(hours=3)
    current_time = now_msk.strftime("%H:%M")
    today_str = now_msk.strftime("%Y-%m-%d")

    all_settings = db.get_all_autopilot_settings()
    for settings in all_settings:
        folder_id = settings['folder_id']
        plan_time = settings.get('plan_time')
        if not plan_time or current_time < plan_time:
            continue
        if _last_planned_date.get(folder_id) == today_str:
            continue
        _last_planned_date[folder_id] = today_str
        try:
            await build_autopilot_plan(folder_id)
        except Exception as e:
            log.error(f"Ошибка планировщика для папки {folder_id}: {e}")


async def replenish_ai_pool():
    """
    14.08: отдельная периодическая доливка пула уже проверенных ИИ-фильтром
    постов - не привязана к plan_time, в отличие от run_autopilot_planner.
    Цель на город - posts_per_day * 3 (тот же множитель резерва, что и в
    _build_plan). Классифицирует новых кандидатов с background=True - самый
    низкий приоритет в очереди к ollama (см. ai_filter._priority_for), не
    мешает ни срочным, ни активной постройке плана. Останавливается, как
    только цель достигнута для города - не тратит вызовы ollama сверх нужного.
    """
    from utils.ai_filter import classify_post, ENABLED_FOLDER_IDS

    all_settings = db.get_all_autopilot_settings()
    for settings in all_settings:
        folder_id = settings['folder_id']
        if folder_id not in ENABLED_FOLDER_IDS:
            continue  # без ИИ-фильтра пополнять нечего - обычные посты и так все "готовы"

        posts_per_day = settings['posts_per_day']
        target = posts_per_day * 3
        current = db.get_ai_pool_count(folder_id)
        if current >= target:
            continue

        needed_more = target - current
        folder = db.get_folder_by_id(folder_id)
        folder_name = folder['name'] if folder else f"Город #{folder_id}"

        # запас x3 на случай, если часть кандидатов отклонится как реклама/чужой регион
        candidates = db.get_unclassified_posts_for_autopilot(folder_id, limit=needed_more * 3)
        added = 0
        for post in candidates:
            if added >= needed_more:
                break
            try:
                result = await classify_post(
                    post.get('text') or '', folder_id=folder_id, city=folder_name,
                    source="автопилот", post_id=post['id'], background=True,
                )
            except Exception as e:
                log.error(f"Пул ИИ-фильтра [{folder_name}]: ошибка классификации поста {post['id']}: {e}")
                continue
            if not result.get('model'):
                # Модель не отработала: пустой текст (ранний выход из classify_post)
                # или fail open при недоступности ollama. Вердикта нет - сохранять
                # нечего. Раньше added всё равно рос, в лог шло "пополнено +N", а
                # ai_model оставался NULL: на следующем тике тот же пост снова
                # первый в выборке, и так каждые 10 секунд без конца.
                continue
            db.set_ai_model(post['id'], result['model'])
            if result['passed']:
                added += 1
            else:
                db.set_ai_reject_reason(post['id'], result['reason'])

        if added:
            log.info(f"Пул ИИ-фильтра [{folder_name}]: пополнено +{added} (было {current}, цель {target})")
