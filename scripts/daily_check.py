"""Ежедневная проверка бота: всё, что владелец смотрит раз в день, одним запуском (#81).

    cd /root/bots/max_parser && venv/bin/python scripts/daily_check.py        # последние 24 ч
    cd /root/bots/max_parser && venv/bin/python scripts/daily_check.py 48     # последние 48 ч

Разделы:
  1. Перезапуски и ошибки: старты бота, ERROR и CRITICAL по видам, WARNING по меткам.
  2. Доставка: слоты за период по состоянию; не доставленные, пропущенные и
     частичные - с причиной; повторы, сверки с каналом, продолжения после
     перезапуска. Админам об этом не сообщается - это зона владельца.
  3. Задержка событий MAX ([MAX_DELAY]): сколько и самая долгая.
  4. Сбор: циклы VK и Telegram, добавлено и отсеяно повторов (пересказов
     среди них - строки [DEDUP], разбор пар - scripts/repeats_review.py),
     зависания цикла, предохранители.
  5. ИИ-фильтр по городам: постов, проверено, отказов (реклама, чужой регион),
     запасная модель; города с автопилотом без фильтра, правки настроек
     фильтра (#26), непроверенные посты плана, заменённые при отправке.
  6. Очистка: строки с признаками мусора в текстах новых постов - поиск ядра
     bots_core.leftovers, тот же, что в ежемесячной проверке
     (bots-core/docs/maintenance.md); здесь - чтобы не ждать месяц.
  7. Кнопки админов: нажатия по кнопкам, через сколько менялся экран, худшие
     случаи, повторные нажатия во время действия (max_api/press.py).
  8. Срочные (#81): где включены, путь найденных по городам (на экран,
     опубликовано, «Далее», дубль, отказ ИИ, без медиа, без ответа ИИ,
     истекли), от новости до
     экрана, модель не ответила, уведомления, почему не загрузилось медиа.

summary() - короткая сводка из тех же источников для сообщения владельцу в
MAX в 09:00 по Владивостоку (#16, scheduler/owner_report.py).

Только чтение: база открывается mode=ro, логи читаются. Исключение из правила
"весь SQL в database.py" - то же, что у where_is_post.py: импорт database.py
запускает миграции на живой базе. Время - UTC, как в базе и в логе.
"""
import gzip
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bots_core import leftovers  # noqa: E402  (поиск мусора ядра, раздел 6)
from bots_core import sources  # noqa: E402  (имя источника в сводке)
from utils import clock  # noqa: E402  (только часы: база не открывается)

DB_PATH = ROOT / "data" / "news.db"
LOG_DIR = ROOT / "logs"

LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ \[(\w+)\] ([\w.]+): (.*)$")
TAG = re.compile(r"\[([A-Z_]{3,}(?: [A-Z]+)?)\]")
SHOW = 5          # примеров на строку отчёта
# Классы поиска мусора ядра (bots_core.leftovers.CLASSES) - словами отчёта
JUNK_LABELS = {
    "address": "адрес сайта",
    "platform": "мы в MAX/ВК/TG",
    "send_news": "прислать новость",
    "pointer_end": "стрелка в конце",
    "link_word": "ссылка, подробнее",
    "subscribe": "подписаться",
    "ads": "реклама",
}


def log_files(log_dir: Path, hours: float) -> list:
    """Файлы лога за промежуток, от старых к новым. Ротация - в 00:00 UTC:
    bot.log - сегодня, bot.log.1 - вчера, bot.log.2.gz и дальше - раньше
    (docs/logging.md). Берётся с запасом в один файл: лишнее отсекает since."""
    older = [f"bot.log.{n}.gz" for n in range(int(hours // 24) + 1, 1, -1)]
    return [log_dir / name for name in (*older, "bot.log.1.gz", "bot.log.1", "bot.log")]


def log_records(log_dir: Path, since: str, hours: float = 24) -> list:
    """(время, уровень, логгер, текст) начиная с since. Строки трассировки
    прикрепляются к своей записи."""
    records = []
    for path in log_files(log_dir, hours):
        name = path.name
        if not path.exists():
            continue
        opener = gzip.open if name.endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = LINE.match(line.rstrip("\n"))
                if m:
                    records.append(list(m.groups()))
                elif records:
                    records[-1][3] += "\n" + line.rstrip("\n")
    return [tuple(r) for r in records if r[0] >= since]


OWN_FRAME = re.compile(r'File "[^"]*/max_parser/([^"]+)", line (\d+), in (\w+)')


def _kind(message: str) -> str:
    """Вид ошибки: первая строка без чисел и адресов - одинаковые ошибки
    складываются. С трассировкой - и место в нашем коде, где она прервалась
    (последний кадр из max_parser): без него «TimeoutError» не о чём."""
    first = message.split("\n", 1)[0]
    kind = re.sub(r"https?://\S+", "URL", re.sub(r"-?\d+", "N", first))[:120]
    frames = [f for f in OWN_FRAME.findall(message) if not f[0].startswith(("venv/", ".venv/"))]
    if frames:
        path, line, func = frames[-1]
        kind += f" <- {path}:{line} {func}"
    return kind.replace(">", "›")


def _short(text: str, limit: int = 110) -> str:
    # ">" в начале строки при вставке в чат становится цитатой
    return (text or "").replace("\n", " ")[:limit].replace(">", "›")


def _ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def section_errors(records: list) -> list:
    out = ["1. Перезапуски и ошибки"]
    starts = [r[0] for r in records if "Планировщик запущен" in r[3]]
    out.append(f"   старты бота: {len(starts)}" + (f" ({', '.join(s[5:16] for s in starts)})" if starts else ""))
    errors = Counter(_kind(r[3]) for r in records if r[1] in ("ERROR", "CRITICAL"))
    out.append(f"   ERROR и CRITICAL: {sum(errors.values())}")
    for kind, n in errors.most_common(12):
        out.append(f"     {n:5d}  {kind}")
    tags = Counter(m.group(1) for r in records if r[1] == "WARNING" for m in [TAG.search(r[3])] if m)
    if tags:
        out.append("   WARNING по меткам: " + ", ".join(f"{t} {n}" for t, n in tags.most_common(15)))
    return out


def section_delivery(conn, records: list, since: str, until: str, names: dict) -> list:
    out = ["2. Доставка (слоты со временем в этом промежутке)"]
    rows = conn.execute(
        "SELECT * FROM scheduled_posts WHERE scheduled_at >= ? AND scheduled_at < ? ORDER BY scheduled_at",
        (since, until)).fetchall()
    by_state = Counter((r["origin"] or "plan", r["status"]) for r in rows)
    origin_name = {"plan": "автопилот", "admin": "отложенные и реклама", "now": "по кнопке"}
    for origin in ("plan", "admin", "now"):
        states = {s: n for (o, s), n in by_state.items() if o == origin}
        if states:
            out.append(f"   {origin_name[origin]}: " + ", ".join(f"{s} {n}" for s, n in sorted(states.items())))
    if not rows:
        out.append("   слотов нет")
    bad = [r for r in rows if r["status"] in ("failed", "missed")
           or (r["status"] == "sent" and (r["outcome"] or "").startswith("partial"))]
    stuck = [r for r in rows if r["status"] == "sending"]
    for r in bad + stuck:
        city = names.get(r["folder_id"], r["folder_id"])
        tries = (r["attempts"] or 0) + (0 if r["status"] == "missed" and not r["sent_channels"].strip("[]") else 1)
        out.append(f"     #{r['id']} {r['scheduled_at'][5:16]} {city} {r['status']}"
                   f" попыток {tries}: {_short(r['outcome'], 160)}")
    retried = sum(1 for r in rows if r["attempts"])
    replaced = sum(1 for r in rows if (r["outcome"] or "").startswith("replaced"))
    waiting = conn.execute("SELECT COUNT(*) FROM scheduled_posts WHERE status = 'pending' AND scheduled_at < ?",
                           (until,)).fetchone()[0]
    out.append(f"   с повтором: {retried}, заменён пост с битым фото: {replaced}, "
               f"ждут отправки с прошедшим временем: {waiting}")
    logged = Counter(t for r in records for t in ("[SCHED_RETRY]", "[SCHED_RECONCILE]", "[SCHED_RESUME]",
                                                  "[SCHED_MISSED]", "[SCHED_REPLACE]") if t in r[3])
    if logged:
        out.append("   в логе: " + ", ".join(f"{t} {n}" for t, n in sorted(logged.items())))
    return out


PRESS_LINE = re.compile(r"\[PRESS(?:_SLOW)?\] (\S+) answer=\S+ ok=(\S+) screen=(\S+) total=([\d.]+)s")


def _seconds(value: str):
    """ "0.40s" -> 0.4; "-" (not happened) -> None."""
    try:
        return float(value[:-1]) if value.endswith("s") else None
    except ValueError:
        return None


def section_buttons(records: list) -> list:
    """Кнопки админов (max_api/press.py): сколько нажатий, когда менялся экран,
    медленные, повторные нажатия во время действия, ответы, которые MAX не принял."""
    by_action: dict = {}
    for r in records:
        m = PRESS_LINE.search(r[3])
        if m:
            action, ok, screen, total = m.groups()
            first = _seconds(screen) if _seconds(screen) is not None else float(total)
            by_action.setdefault(action, []).append((first, "[PRESS_SLOW]" in r[3], ok == "-"))
    busy = sum(1 for r in records if "[PRESS_BUSY]" in r[3])
    refused = sum(1 for r in records if "MAX did not take the answer" in r[3] or "answer not taken" in r[3])
    twice = sum(1 for r in records if "answered twice" in r[3])
    stuck = sum(1 for r in records if "[PRESS_STUCK]" in r[3])
    if not by_action:
        return ["7. Кнопки: нажатий не было"]
    presses = sum(len(v) for v in by_action.values())
    slow = sum(1 for v in by_action.values() for x in v if x[1])
    out = [f"7. Кнопки: нажатий {presses}, экран дольше 1 с без изменений {slow}, "
           f"повторных во время действия {busy}, ответ не принят MAX {refused}"
           + (f", ответ дважды (ошибка обработчика) {twice}" if twice else "")
           + (f", зависших или оставивших «⏳» {stuck}" if stuck else "")]
    worst = sorted(by_action.items(), key=lambda kv: -max(x[0] for x in kv[1]))
    for action, items in worst[:8]:
        firsts = sorted(x[0] for x in items)
        slow_n = sum(1 for x in items if x[1])
        out.append(f"   {action:24s} {len(items):4d} раз, экран: обычно {firsts[len(firsts) // 2]:.1f} с, "
                   f"худший {firsts[-1]:.1f} с" + (f", медленных {slow_n}" if slow_n else ""))
    return out


def section_delay(records: list) -> list:
    delays = [float(m.group(1)) for r in records if "[MAX_DELAY]" in r[3]
              for m in [re.search(r"через ([\d.]+) с", r[3])] if m]
    if not delays:
        return ["3. Задержка событий MAX: не было (все дошли быстрее 2 с)"]
    delays.sort()
    median = delays[len(delays) // 2]
    out = [f"3. Задержка событий MAX: {len(delays)} раз дольше 2 с, медиана {median:.1f} с, "
           f"самая долгая {delays[-1]:.1f} с"]
    if len(delays) >= 10 and delays[len(delays) // 10] > 0.9 * median:
        # Настоящая задержка MAX разная; почти одинаковая у всех событий - это
        # расхождение часов сервера и MAX (23.10: часы сервера спешили на 200 с).
        out.append("   почти у всех одинаковая - похоже на сбитые часы сервера: timedatectl status")
    return out


def _collected(records: list) -> tuple:
    """(добавлено, повторов, из них пересказов) по итогам циклов сбора:
    повторы - счётчик итога цикла (копии и пересказы, вход и запись),
    пересказы - строки [DEDUP] уровня INFO (копии пишутся в DEBUG, #14)."""
    added = repeats = 0
    for r in records:
        if re.match(r"(VK|Telegram) готово\.", r[3]):
            added += sum(int(n) for n in re.findall(r"\bдобавлено=(\d+)", r[3]))
            repeats += sum(int(n) for n in re.findall(r"\bповторы=(\d+)", r[3]))
    retold = sum(1 for r in records if r[3].startswith("[DEDUP]"))
    return added, repeats, retold


def section_collection(records: list) -> list:
    cycles = Counter(m.group(1) for r in records for m in [re.match(r"(VK|Telegram|RSS) готово\.", r[3])] if m)
    added, repeats, retold = _collected(records)
    lag = sum(1 for r in records if "[LOOP_LAG]" in r[3])
    breakers = [r for r in records if "[CIRCUIT BREAKER]" in r[3] and r[1] == "CRITICAL"]
    skipped = Counter(m.group(1) if m else "?" for r in records if "maximum number of running instances" in r[3]
                      for m in [re.search(r'job "([^"(]+?)\s*\(', r[3])])
    out = ["4. Сбор",
           "   циклов: " + (", ".join(f"{k} {n}" for k, n in sorted(cycles.items())) or "нет"),
           f"   добавлено постов: {added}, отсеяно повторов: {repeats} (из них пересказов: {retold})",
           f"   зависаний цикла [LOOP_LAG]: {lag}, пропусков задач (предыдущая не кончилась): "
           + (", ".join(f"{job} {n}" for job, n in skipped.most_common()) or "0")]
    for r in breakers[:SHOW]:
        out.append(f"   предохранитель {r[0][5:16]}: {_short(r[3])}")
    return out


def section_ai(conn, records: list, since: str, names: dict) -> list:
    out = ["5. ИИ-фильтр по городам (посты, полученные за промежуток)"]
    rows = conn.execute(
        "SELECT folder_id, COUNT(*) AS posts, SUM(ai_model IS NOT NULL) AS checked, "
        "SUM(ai_reject_reason LIKE '%реклама:%') AS ads, "          # перед причиной - метка вызова: "[фон] реклама: ..."
        "SUM(ai_reject_reason LIKE '%чужой регион:%') AS region, "
        "SUM(ai_reject_reason IS NOT NULL) AS rejected "
        "FROM posts WHERE parsed_at >= ? GROUP BY folder_id ORDER BY folder_id", (since,)).fetchall()
    for r in rows:
        if not r["checked"]:
            continue
        out.append(f"   {r['folder_id']:3d} {str(names.get(r['folder_id'], '?'))[:18]:18s} постов {r['posts']:4d}, "
                   f"проверено {r['checked']:4d}, отказ {r['rejected']:3d} "
                   f"(реклама {r['ads']}, чужой регион {r['region']})")
    fallback = sum(1 for r in records if "[AI_FALLBACK]" in r[3])
    out.append(f"   запасная модель вместо внешней [AI_FALLBACK]: {fallback}")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'folder_ai_settings'").fetchone():
        # #26: автопилот без фильтра шлёт посты без проверки (29.09, Воронеж) - сразу видно.
        unfiltered = [r[0] for r in conn.execute(
            "SELECT a.folder_id FROM autopilot_settings a WHERE a.is_enabled = 1 AND a.folder_id NOT IN "
            "(SELECT folder_id FROM folder_ai_settings WHERE mode <> 'off') ORDER BY a.folder_id")]
        out.append("   автопилот без ИИ-фильтра: "
                   + (", ".join(f"{f} {names.get(f, '?')}" for f in unfiltered) or "нет"))
        changes = conn.execute("SELECT COUNT(*) FROM ai_settings_log WHERE at >= ?", (since,)).fetchone()[0]
        out.append(f"   правок настроек фильтра: {changes}")
    # Пост плана без одобрения ИИ-фильтра при отправке (scheduler/delivery):
    # заменён одобренным, ждал вердикта (повтор каждые 3 мин - считаются слоты),
    # слот не отправлен (ERROR). Остальное - "уже в части каналов, не дослан".
    unchecked = [r for r in records if "[SCHED_UNCHECKED]" in r[3]]
    if unchecked:
        def slots(rows):
            return len({m.group(1) for r in rows if (m := re.search(r"слот id=(\d+)", r[3]))})
        swapped = [r for r in unchecked if "в слот поставлен" in r[3]]
        waited = [r for r in unchecked if "ждёт вердикта" in r[3]]
        failed = [r for r in unchecked if r[1] == "ERROR"]
        partial = [r for r in unchecked if r not in swapped and r not in waited and r not in failed]
        out.append(f"   пост плана без одобрения ИИ-фильтра [SCHED_UNCHECKED]: заменён {slots(swapped)}, "
                   f"ждал вердикта {slots(waited)}, не дослан {slots(partial)}, слот не отправлен {slots(failed)}")
    return out


def section_cleaner(conn, since: str) -> list:
    """Строки с признаками мусора в уже очищенных текстах новых постов -
    поиском ядра (bots_core.leftovers, bots-core #11): тот же, что в
    ежемесячной проверке, без второй очистки. Посты RSS не берутся: сбор RSS
    (только по /parse_now) их не очищает, находки там - не ошибки
    очистителя (max_parser #23, один конвейер)."""
    posts = conn.execute("SELECT id, text FROM posts WHERE parsed_at >= ? AND source != 'rss'",
                         (since,)).fetchall()
    found = leftovers.scan_clean((p["id"], p["text"]) for p in posts)
    out = [f"6. Очистка: строки с признаками мусора в новых постах (постов {len(posts)})"]
    for name in leftovers.CLASSES:
        lines = found.get(name, [])
        out.append(f"   {JUNK_LABELS.get(name, name)}: {sum(n for n, _, _ in lines)}")
        for n, pid, line in lines[:SHOW]:
            out.append(f"       #{pid}  {_short(line)}" + (f"  (×{n})" if n > 1 else ""))
    return out


def _moment(value: str) -> datetime:
    return datetime.fromisoformat(str(value)[:19])


# skipped - «Удалить» (до 1.1 - «Далее»); queued - ждут слота «Опубликовать все»,
# failed / missed - их слот не ушёл (срочные 1.1).
URGENT_STATES = (("found", "найдено"), ("ready", "на экран"), ("published", "опубликовано"),
                 ("queued", "в очереди"), ("skipped", "удалено"), ("duplicate", "дубль"),
                 ("rejected", "отказ ИИ"), ("no_media", "без медиа"), ("unchecked", "без ответа ИИ"),
                 ("expired", "истекли"), ("failed", "не ушли"), ("missed", "пропущены"))


def section_urgent(conn, records: list, since: str, names: dict) -> list:
    """Срочные (#81): включённые города, путь найденных за промежуток по
    городам, через сколько новость доходит до экрана, итоги [URGENT] и
    причины, по которым медиа не загрузилось."""
    out = ["8. Срочные"]
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'urgent_posts'").fetchone():
        return out + ["   таблицы срочных ещё нет (бот не перезапущен с #81)"]
    on = [r[0] for r in conn.execute("SELECT folder_id FROM urgent_cities WHERE mode <> 'off' ORDER BY folder_id")]
    out.append("   включены: " + (", ".join(str(names.get(f, f)) for f in on) or "нигде"))
    rows = conn.execute(
        "SELECT folder_id, COUNT(*) AS found, SUM(ready_at IS NOT NULL) AS ready, "
        + ", ".join(f"SUM(status = '{key}') AS {key}" for key, _ in URGENT_STATES[2:])
        + " FROM urgent_posts WHERE queued_at >= ? GROUP BY folder_id ORDER BY folder_id", (since,)).fetchall()
    for r in rows:
        out.append(f"   {r['folder_id']:3d} {str(names.get(r['folder_id'], '?'))[:18]:18s} "
                   + ", ".join(f"{label} {r[key]}" for key, label in URGENT_STATES))
    delays = sorted((_moment(r[0]) - _moment(r[1])).total_seconds() for r in conn.execute(
        "SELECT ready_at, news_at FROM urgent_posts WHERE queued_at >= ? AND ready_at IS NOT NULL", (since,)))
    if delays:
        out.append(f"   от новости до экрана: медиана {delays[len(delays) // 2] / 60:.0f} мин, "
                   f"дольше всех {delays[-1] / 60:.0f} мин")
    totals = Counter()
    for r in records:
        if r[3].startswith("[URGENT] queued="):
            totals.update({k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", r[3].split(" now:")[0])})
    out.append(f"   модель не ответила: {totals['noverdict']}, уведомлений: {totals['notices']}")
    media = [r for r in records if r[3].startswith("[URGENT]") and "медиа не загрузилось" in r[3]]
    out.append(f"   медиа не загрузилось: {len(media)}")
    for r in media[:SHOW]:
        out.append(f"       {r[0][5:16]}  {_short(r[3][9:])}")
    return out


QUIET_HOURS = 6         # город без новых постов дольше - в сводку владельцу
SWITCHED_OFF_SHOWN = 3  # выключившиеся за сутки источники по именам (17.11)


def summary(db_path: Path, log_dir: Path, hours: float, now: datetime) -> list:
    """Короткая сводка для сообщения владельцу в MAX (#16, 07.11): 10-15
    строк, полный отчёт - report(). Те же источники: база только чтением, лог."""
    since = (now - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    until = now.strftime("%Y-%m-%d %H:%M:%S")
    records = log_records(log_dir, since, hours)
    conn = _ro(db_path)
    try:
        names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM folders")}
        states = Counter(r["status"] for r in conn.execute(
            "SELECT status FROM scheduled_posts WHERE scheduled_at >= ? AND scheduled_at < ?", (since, until)))
        partial = conn.execute("SELECT COUNT(*) FROM scheduled_posts WHERE scheduled_at >= ? AND scheduled_at < ? "
                               "AND status = 'sent' AND outcome LIKE 'partial%'", (since, until)).fetchone()[0]
        ai = conn.execute("SELECT COUNT(*), SUM(ai_model IS NOT NULL), SUM(ai_reject_reason IS NOT NULL) "
                          "FROM posts WHERE parsed_at >= ?", (since,)).fetchone()
        urgent = conn.execute("SELECT COUNT(*), SUM(status = 'published') FROM urgent_posts WHERE queued_at >= ?",
                              (since,)).fetchone() if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'urgent_posts'").fetchone() else (0, 0)
        off = conn.execute("SELECT COUNT(*) FROM sources WHERE is_active = 0").fetchone()[0]
        columns = {r[1] for r in conn.execute("PRAGMA table_info(sources)")}     # база до 17.11 - без причин
        switched_off = [] if "disabled_at" not in columns else [f"{names.get(r['folder_id'], r['folder_id'])}: "
                        f"{sources.label(r['type'], r['value'])} ({r['disabled_reason'] or 'причина не записана'})"
                        for r in conn.execute("SELECT folder_id, type, value, disabled_reason FROM sources "
                                              "WHERE is_active = 0 AND disabled_at >= ? AND disabled_at < ? "
                                              "ORDER BY disabled_at", (since, until))]
        quiet_since = (now - timedelta(hours=QUIET_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
        quiet = [names.get(r[0], r[0]) for r in conn.execute(
            "SELECT s.folder_id FROM sources s WHERE s.is_active = 1 GROUP BY s.folder_id "
            "HAVING NOT EXISTS (SELECT 1 FROM posts p WHERE p.folder_id = s.folder_id AND p.parsed_at >= ?)",
            (quiet_since,))]
    finally:
        conn.close()
    starts = sum(1 for r in records if "Планировщик запущен" in r[3])
    errors = Counter(_kind(r[3]) for r in records if r[1] in ("ERROR", "CRITICAL"))
    cycles = Counter(m.group(1) for r in records for m in [re.match(r"(VK|Telegram) готово\.", r[3])] if m)
    no_ai = sum(1 for r in records if "модели не ответили" in r[3])
    expected = round(hours)
    bad = states.get("failed", 0) + states.get("missed", 0)
    out = [f"{'✅' if not bad else '⚠️'} Доставка: ушло {states.get('sent', 0)}, не доставлено "
           f"{states.get('failed', 0)}, пропущено {states.get('missed', 0)}, частично {partial}",
           f"{'✅' if min(cycles.get('VK', 0), cycles.get('Telegram', 0)) >= expected - 2 else '⚠️'} "
           f"Сбор: VK {cycles.get('VK', 0)}, Telegram {cycles.get('Telegram', 0)} циклов из {expected}; "
           f"повторов отсеяно {_collected(records)[1]}",
           f"{'✅' if not errors else 'ℹ️'} Ошибки: {sum(errors.values())}"
           + (f", перезапусков {starts}" if starts else "")]
    for kind, n in errors.most_common(3):
        out.append(f"      {n} × {_short(kind, 90)}")
    out.append(f"{'✅' if not no_ai else '⚠️'} ИИ-фильтр: постов {ai[0] or 0}, проверено {ai[1] or 0}, "
               f"отказов {ai[2] or 0}" + (f"; план недобран (ИИ молчал): {no_ai}" if no_ai else ""))
    out.append(f"ℹ️ Срочные: найдено {urgent[0] or 0}, опубликовано {urgent[1] or 0}")
    out.append(f"{'✅' if not switched_off else '⚠️'} Источники: выключилось за сутки {len(switched_off)}, "
               f"всего выключено {off}")
    for line in switched_off[:SWITCHED_OFF_SHOWN]:
        out.append(f"      {_short(line, 90)}")
    if len(switched_off) > SWITCHED_OFF_SHOWN:
        out.append(f"      и ещё {len(switched_off) - SWITCHED_OFF_SHOWN}: в боте - Источники -> город -> ⛔ Выключенные")
    out.append(f"{'✅' if not quiet else '⚠️'} Без новых постов дольше {QUIET_HOURS} ч: "
               + (", ".join(str(q) for q in quiet[:8]) + (f" и ещё {len(quiet) - 8}" if len(quiet) > 8 else "")
                  if quiet else "нет"))
    return out


def report(db_path: Path, log_dir: Path, hours: float, now: datetime) -> str:
    since = (now - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    until = now.strftime("%Y-%m-%d %H:%M:%S")
    records = log_records(log_dir, since, hours)
    conn = _ro(db_path)
    try:
        names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM folders")}
        parts = [f"Проверка за {hours:g} ч: {since[:16]} - {until[:16]} UTC", "",
                 *section_errors(records), "",
                 *section_delivery(conn, records, since, until, names), "",
                 *section_delay(records), "",
                 *section_collection(records), "",
                 *section_ai(conn, records, since, names), "",
                 *section_cleaner(conn, since), "",
                 *section_buttons(records), "",
                 *section_urgent(conn, records, since, names)]
    finally:
        conn.close()
    return "\n".join(parts)


def main(argv: list) -> int:
    hours = float(argv[0]) if argv else 24
    if not DB_PATH.exists():
        print(f"нет базы {DB_PATH}")
        return 2
    print(report(DB_PATH, LOG_DIR, hours, clock.utc_now()))
    return 0


if __name__ == "__main__":
    os.chdir(ROOT)
    sys.exit(main(sys.argv[1:]))
