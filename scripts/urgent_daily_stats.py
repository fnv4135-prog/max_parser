"""Сколько срочных новостей за день дошло до очереди и сколько отклонил
ИИ-фильтр, по городам. Читает логи бота, в базу не ходит.

Запуск из папки бота (пути к логам относительные):
    cd /root/bots/max_parser && venv/bin/python scripts/urgent_daily_stats.py [ГГГГ-ММ-ДД]
Без даты - вчерашний день (UTC). Логи хранятся 14 дней (docs/logging.md),
старше не посчитать. Читает bot.log: в bot_error.log с #14 только предупреждения.
"""
import re, gzip, glob, sys, subprocess
from collections import defaultdict

# дата берётся аргументом (YYYY-MM-DD), без аргумента - вчера
if len(sys.argv) > 1:
    target_day = sys.argv[1]
else:
    target_day = subprocess.check_output(
        ["date", "-u", "-d", "yesterday", "+%Y-%m-%d"]
    ).decode().strip()

files = ["logs/bot.log"] + sorted(glob.glob("logs/bot.log.*"))
pat = re.compile(r'^(\d{4}-\d{2}-\d{2}).*\[AI-фильтр\]\s+(?:post=\d+\s+)?([^:]+):\s+(OK|REJECT).*?\[срочные\]')

counts = defaultdict(lambda: [0, 0])

for path in files:
    try:
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line[:10] != target_day:
                    continue
                m = pat.search(line)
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
    print("  Нет данных за этот день - либо ничего не было, либо лог уже сгорел ротацией (rotate 7 = неделя)")
