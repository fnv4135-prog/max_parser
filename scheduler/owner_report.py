"""Мониторинг для владельца в MAX (#16, решение 07.11).

Одно сообщение в диалоге владельца (OWNER_ID), без флуда:
- в 09:00 по Владивостоку - сводка за сутки (scripts/daily_check.summary),
  новым сообщением; прежнее удаляется, счётчики сигналов обнуляются;
- днём (09:00-21:00 Владивостока) то же сообщение правится, когда сигналов
  прибавилось, не чаще раза в RENDER_EVERY: «⚠️ Не доставлено: 2 - последний
  14:05, Казань»; ночью не трогается - сигналы суток, с последней
  подробностью каждого, приходят в сводке в 09:00;
- «Подробно» листает полный daily_check в этом же сообщении.

Сигналы - строки лога (они уже есть, см. docs/logging.md): AlertHandler
ловит нужные и складывает в очередь в памяти, минутная задача переносит их в
базу (owner_alerts) - логирование из потоков не пишет в базу само. Плюс
наблюдатель: цикл сбора VK или Telegram не кончался дольше CYCLE_LATE, план
на завтра пуст к 20:00 МСК. OWNER_ALERTS=0 в .env - выключено.
"""
import asyncio
import logging
import re
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from bot_instance import get_bot
from config import OWNER_IDS, owner_alerts_on
from database import db
from max_api import btn_callback, inline_keyboard, message_id_of
from utils import clock

log = logging.getLogger(__name__)

VLAD = ZoneInfo("Asia/Vladivostok")
DAY_FROM, DAY_TO = 9, 21              # часы Владивостока: днём правится и со звуком
RENDER_EVERY = timedelta(minutes=5)
CYCLE_LATE = timedelta(hours=2)
CYCLE_LABELS = ("VK", "Telegram")
PAGE_CHARS = 3500                     # текст сообщения MAX - до 4000 знаков
DETAIL_CHARS = 120
ROOT = Path(__file__).resolve().parent.parent

KINDS = (
    ("delivery", "⚠️ Не доставлено"),
    ("source_off", "🔌 Отключился источник"),
    ("ai_down", "🤖 ИИ не ответил, план недобран"),
    ("collection", "⏸ Сбор не идёт"),
    ("plan_empty", "📭 План на завтра пуст"),
    ("error", "❗ Ошибка с трассировкой или CRITICAL"),
    ("start", "🔄 Бот запущен"),
)
LABELS = dict(KINDS)

PAYLOAD = "own_rep|"                   # own_rep|0 - сводка, own_rep|N - страница N полного отчёта

_pending: deque = deque()             # (вид, время UTC, подробность) - из любого потока
_lock = asyncio.Lock()                 # минутная задача и сводка в 09:00 не идут одновременно
RETRY_FIRST = timedelta(minutes=30)    # MAX не принял сообщение владельцу - пауза, потом вдвое дольше
RETRY_MAX = timedelta(hours=2)


def key(owner_id: int) -> str:
    return f"owner_report:{owner_id}"


# --- сигналы из лога -------------------------------------------------------------

_CYCLE = re.compile(r"(VK|Telegram) готово\.")


def classify(record: logging.LogRecord):
    """(вид, подробность) для строки лога, ("cycle", метка) для конца цикла
    сбора, None - не сигнал."""
    if record.name == __name__:
        return None
    msg = record.getMessage()
    if "[SCHED]" in msg and ("НЕ ДОСТАВЛЕН" in msg or "доставлен частично" in msg) or "[SCHED_MISSED]" in msg:
        return "delivery", msg
    if "деактивир" in msg and (msg.startswith("VK [") or "[RSS]" in msg):
        return "source_off", msg
    if "[AI-фильтр]" in msg and "модели не ответили" in msg:
        return "ai_down", msg
    m = _CYCLE.match(msg)
    if m:
        return "cycle", m.group(1)
    if "Планировщик запущен" in msg:
        return "start", None
    if record.levelno >= logging.CRITICAL or (record.levelno >= logging.ERROR and record.exc_info):
        return "error", msg.split("\n", 1)[0]
    return None


class AlertHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            item = classify(record)
            if item:
                _pending.append((item[0], clock.utc_now(), item[1]))
        except Exception:                 # лог не должен падать из-за мониторинга
            pass


_handler = None


def install() -> None:
    """Подключить к корневому логгеру (один раз) и начать отсчёт циклов сбора
    заново: после простоя старое «последний цикл» дало бы ложный сигнал."""
    global _handler
    if _handler is None:
        _handler = AlertHandler(level=logging.INFO)
        logging.getLogger().addHandler(_handler)
    now = clock.utc_now().isoformat()
    for label in CYCLE_LABELS:
        db.set_monitor_state(f"cycle:{label}", now)


def _vlad(utc: datetime) -> datetime:
    return utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(VLAD).replace(tzinfo=None)


def daytime(utc: datetime) -> bool:
    return DAY_FROM <= _vlad(utc).hour < DAY_TO


def _delivery_detail(msg: str) -> str:
    """Город и время слота вместо номера: по строке «[SCHED] пост id=N ...»."""
    m = re.search(r"\bid=(\d+)", msg)
    slot = db.get_scheduled_by_id(int(m.group(1))) if m else None
    if not slot:
        return msg
    folder = db.get_folder_by_id(slot.get('folder_id')) if slot.get('folder_id') else None
    when = slot.get('scheduled_at')
    try:
        when = clock.to_msk(when if isinstance(when, datetime) else datetime.fromisoformat(str(when)))
        when = when.strftime("%H:%M МСК")
    except ValueError:
        when = str(when)[11:16]
    return f"{folder['name'] if folder else 'город ?'}, слот {when}: {slot.get('status')} - {slot.get('outcome') or ''}"


def flush() -> int:
    """Очередь сигналов - в базу. Сколько сигналов перенесено. База не
    приняла - сигналы возвращаются в очередь до следующей минуты."""
    taken = []
    while _pending:
        taken.append(_pending.popleft())
    items = []
    try:
        for kind, at, detail in taken:
            if kind == "cycle":
                db.set_monitor_state(f"cycle:{detail}", at.isoformat())
                continue
            if kind == "delivery" and detail:
                detail = _delivery_detail(detail)
            items.append((kind, at, (detail or "")[:DETAIL_CHARS] or None))
        db.note_owner_alerts(items)
    except Exception:
        _pending.extendleft(reversed(taken))
        raise
    return len(items)


def watch(now: datetime) -> None:
    """Цикл сбора не кончался дольше CYCLE_LATE - сигнал, не чаще раза в час."""
    kinds = {s.get('type') for s in db.get_all_active_sources()}
    for label in CYCLE_LABELS:
        if {"VK": "vk", "Telegram": "telegram"}[label] not in kinds:
            # Таких источников нет - и цикла не будет; отсчёт - с появления первого.
            db.set_monitor_state(f"cycle:{label}", now.isoformat())
            continue
        last = db.get_monitor_state(f"cycle:{label}")
        if not last or now - datetime.fromisoformat(last) <= CYCLE_LATE:
            continue
        told = db.get_monitor_state(f"cycle_told:{label}")
        if told and now - datetime.fromisoformat(told) < timedelta(hours=1):
            continue
        db.note_owner_alerts([("collection", now, f"{label}: последний цикл кончился "
                                                  f"{_vlad(datetime.fromisoformat(last)):%d.%m %H:%M}")])
        db.set_monitor_state(f"cycle_told:{label}", now.isoformat())


# --- сообщение -------------------------------------------------------------------

def _signature(alerts: dict) -> str:
    return ";".join(f"{k}:{alerts[k]['count']}" for k in sorted(alerts))


def _alert_lines(alerts: dict, when: str) -> list:
    lines = []
    for kind, label in KINDS:
        a = alerts.get(kind)
        if not a:
            continue
        line = f"{label}: {a['count']} - последний {_vlad(a['last_at']):{when}}"
        lines.append(line + (f", {a['detail']}" if a.get('detail') else ""))
    return lines


def alerts_block(alerts: dict) -> list:
    since = db.get_monitor_state("summary_at")
    head = f"Сейчас (с {_vlad(datetime.fromisoformat(since)):%d.%m %H:%M}):" if since else "Сейчас:"
    return [head, *(_alert_lines(alerts, "%H:%M") or ["✅ Сигналов нет"])]


def render(now: datetime) -> tuple:
    """(текст, клавиатура) сообщения: сводка + сигналы с её времени."""
    summary = db.get_monitor_state("summary") or "Сводка придёт в 09:00 по Владивостоку."
    text = "\n".join([summary, "", *alerts_block(db.owner_alerts()), "",
                      f"обновлено {_vlad(now):%d.%m %H:%M} (Владивосток)"])
    return text, inline_keyboard([[btn_callback("Подробно", f"{PAYLOAD}1")]])


async def _show(bot, owner_id: int, now: datetime, fresh: bool) -> None:
    """fresh - новым сообщением (прежнее удаляется), иначе правка прежнего."""
    text, kb = render(now)
    old = db.get_bot_message(key(owner_id))
    if old and not fresh:
        try:
            await bot.edit_message(old['message_id'], text, attachments=[kb])
            db.set_monitor_state(f"rendered:{owner_id}", f"{now.isoformat()}|{_signature(db.owner_alerts())}")
            db.set_monitor_state(f"retry:{owner_id}", None)
            return
        except Exception as e:
            log.warning(f"[OWNER_REPORT] сообщение владельцу {owner_id} не обновилось: {type(e).__name__}: {e}")
    reply = await bot.send_message_to_user(owner_id, text, attachments=[kb], notify=daytime(now))
    mid = message_id_of(reply)
    if not mid:                       # ушло, но править и убирать его нечем: прежнее остаётся записанным,
        db.set_monitor_state(f"rendered:{owner_id}", f"{now.isoformat()}|{_signature(db.owner_alerts())}")
        db.set_monitor_state(f"fresh_due:{owner_id}", None)                          # сводка дошла
        _retry_later(owner_id, now, RuntimeError("MAX не вернул номер сообщения"))   # новое - не раньше паузы
        return
    if old:
        try:
            await bot.delete_message(old['message_id'])
        except Exception as e:
            log.warning(f"[OWNER_REPORT] прежнее сообщение владельцу {owner_id} не удалилось: {e}")
        db.delete_bot_message(key(owner_id))
    db.save_bot_message(key(owner_id), owner_id, mid)
    db.set_monitor_state(f"retry:{owner_id}", None)
    db.set_monitor_state(f"fresh_due:{owner_id}", None)
    db.set_monitor_state(f"rendered:{owner_id}", f"{now.isoformat()}|{_signature(db.owner_alerts())}")


def _retry_wait(owner_id: int, now: datetime) -> bool:
    """MAX не принимал сообщение владельцу (заблокировал бота и т.п.) - ждём
    паузу, а не пробуем каждую минуту."""
    raw = db.get_monitor_state(f"retry:{owner_id}")
    return bool(raw) and now < datetime.fromisoformat(raw.split("|")[0])


def _retry_later(owner_id: int, now: datetime, e: Exception) -> None:
    raw = db.get_monitor_state(f"retry:{owner_id}")
    pause = min(timedelta(minutes=float(raw.split("|")[1])) * 2, RETRY_MAX) if raw else RETRY_FIRST
    db.set_monitor_state(f"retry:{owner_id}", f"{(now + pause).isoformat()}|{pause.total_seconds() / 60:g}")
    log.warning(f"[OWNER_REPORT] владельцу {owner_id} не ушло: {type(e).__name__}: {e}; "
                f"следующая попытка через {pause.total_seconds() / 60:g} мин")


async def tick() -> None:
    """Раз в минуту: сигналы в базу, наблюдатель, днём - правка сообщения."""
    async with _lock:
        flush()
        now = clock.utc_now()
        watch(now)
        bot = get_bot()
        if bot is None or not owner_alerts_on() or not daytime(now):
            return
        signature = _signature(db.owner_alerts())
        for owner_id in OWNER_IDS:
            if _retry_wait(owner_id, now):
                continue
            try:
                # Нет сообщения или утренняя сводка не ушла - новым сообщением.
                if not db.get_bot_message(key(owner_id)) or db.get_monitor_state(f"fresh_due:{owner_id}"):
                    await _show(bot, owner_id, now, fresh=True)
                    continue
                rendered = db.get_monitor_state(f"rendered:{owner_id}") or "|"
                at, shown = rendered.split("|", 1)
                if shown != signature and (not at or now - datetime.fromisoformat(at) >= RENDER_EVERY):
                    await _show(bot, owner_id, now, fresh=False)
            except Exception as e:
                _retry_later(owner_id, now, e)


def _summary_text(now: datetime) -> str:
    from scripts import daily_check
    lines = daily_check.summary(Path(db.db_path), ROOT / "logs", 24, now)
    return "\n".join([f"📊 Сводка за сутки до {_vlad(now):%d.%m %H:%M} (Владивосток)", *lines])


async def daily() -> None:
    """09:00 Владивостока: сводка новым сообщением. Сигналы прошедших суток
    (в том числе ночные: ночью сообщение не трогается) - в ней же, затем с нуля.
    Счётчики снимаются и обнуляются до сборки сводки: сигнал, пришедший во
    время сборки, уже в новых сутках, а не стёрт."""
    async with _lock:
        flush()
        now = clock.utc_now()
        day = _alert_lines(db.owner_alerts(), "%d.%m %H:%M")
        db.reset_owner_alerts()
        db.set_monitor_state("summary_at", now.isoformat())
        try:
            text = await asyncio.get_running_loop().run_in_executor(None, _summary_text, now)
        except Exception as e:
            log.error(f"[OWNER_REPORT] сводка не собралась: {type(e).__name__}: {e}")
            text = f"📊 Сводка за сутки не собралась: {type(e).__name__}"
        text += "\n\nСигналы за сутки:\n" + ("\n".join(day) if day else "✅ Сигналов не было")
        db.set_monitor_state("summary", text)
        bot = get_bot()
        if bot is None or not owner_alerts_on():
            return
        for owner_id in OWNER_IDS:
            try:
                await _show(bot, owner_id, now, fresh=True)
            except Exception as e:
                db.set_monitor_state(f"fresh_due:{owner_id}", "1")   # минутная задача пришлёт её после паузы
                _retry_later(owner_id, now, e)
        log.info(f"[OWNER_REPORT] сводка отправлена: владельцев {len(OWNER_IDS)}")


async def check_tomorrow_plan() -> None:
    """20:00 МСК: города с автопилотом без единого слота на завтра."""
    tomorrow = clock.msk_now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    start = clock.msk_to_utc(tomorrow)
    empty = db.plan_empty_folders(start, start + timedelta(days=1))
    if empty:
        names = ", ".join(f['name'] for f in empty[:6]) + (f" и ещё {len(empty) - 6}" if len(empty) > 6 else "")
        db.note_owner_alerts([("plan_empty", clock.utc_now(), f"{len(empty)}: {names}")])


def report_pages(now: datetime) -> list:
    """Полный daily_check за сутки страницами по PAGE_CHARS (по строкам)."""
    from scripts import daily_check
    text = daily_check.report(Path(db.db_path), ROOT / "logs", 24, now)
    pages, page = [], ""
    for line in text.split("\n"):
        line = line[:PAGE_CHARS]
        if len(page) + len(line) + 1 > PAGE_CHARS:
            pages.append(page)
            page = ""
        page += line + "\n"
    return pages + [page] if page else pages or ["(пусто)"]
