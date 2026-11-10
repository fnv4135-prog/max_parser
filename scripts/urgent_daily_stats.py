"""Сколько срочных новостей за день дошло до очереди и сколько отклонил
ИИ-фильтр, по городам. Читает логи бота, в базу не ходит.

Запуск из папки бота (пути к логам относительные):
    cd /root/bots/max_parser && venv/bin/python scripts/urgent_daily_stats.py [ГГГГ-ММ-ДД]
Без даты - вчерашний день (UTC). Логи хранятся год (docs/logging.md),
старше не посчитать. Читает bot.log: в bot_error.log с #14 только предупреждения.
"""
import gzip
import re
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from utils import clock  # noqa: E402  (время - только через часы бота, docs/time.md)


def log_paths(target_day: date, today: date, log_dir: Path = Path("logs")) -> list:
    """Файлы лога, где может быть target_day. Ротация в 00:00 UTC: bot.log -
    сегодня, bot.log.N - N дней назад (с N=2 - .gz); год хранения
    (docs/logging.md) - до 365 файлов, поэтому читается только нужный номер
    и соседние (на случай второй ротации за день), а не все подряд."""
    back = (today - target_day).days
    paths = []
    for n in range(max(back - 1, 0), back + 2):
        paths += [log_dir / "bot.log"] if n == 0 else [log_dir / f"bot.log.{n}", log_dir / f"bot.log.{n}.gz"]
    return paths


PAT = re.compile(r'^(\d{4}-\d{2}-\d{2}).*\[AI-фильтр\]\s+(?:post=\d+\s+)?([^:]+):\s+(OK|REJECT).*?\[срочные\]')


def main() -> None:
    today = clock.utc_now().date()
    # дата берётся аргументом (YYYY-MM-DD), без аргумента - вчера (UTC)
    target_day = sys.argv[1] if len(sys.argv) > 1 else (today - timedelta(days=1)).isoformat()
    try:
        day = date.fromisoformat(target_day)
    except ValueError:
        sys.exit(f"Дата - в виде ГГГГ-ММ-ДД, например {today.isoformat()}; получено: {target_day}")
    if day > today:
        sys.exit(f"{target_day} - дата в будущем (сегодня по UTC {today.isoformat()})")
    target_day = day.isoformat()
    files = [str(p) for p in log_paths(day, today)]

    counts = defaultdict(lambda: [0, 0])

    for path in files:
        try:
            opener = gzip.open if path.endswith(".gz") else open
            with opener(path, "rt", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line[:10] != target_day:
                        continue
                    m = PAT.search(line)
                    if not m:
                        continue
                    _, city, verdict = m.groups()
                    idx = 0 if verdict == "OK" else 1
                    counts[city.strip()][idx] += 1
        except FileNotFoundError:
            pass

    total_ok = sum(v[0] for v in counts.values())
    total_rej = sum(v[1] for v in counts.values())
    print(f"=== Срочные за {target_day} (дошло до очереди: {total_ok}, отклонено фильтром: {total_rej}) ===")
    for city, (ok, rej) in sorted(counts.items(), key=lambda x: -(x[1][0]+x[1][1])):
        print(f"  {city:32s} дошло={ok:3d}  отклонено={rej:3d}")

    if not counts:
        print("  Нет данных за этот день - либо ничего не было, либо день старше года (логи хранятся год, docs/logging.md)")


if __name__ == "__main__":
    main()
