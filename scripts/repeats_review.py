"""Отсеянные пересказы за сутки: оригинал и повтор рядом, чтобы глазами проверить, не режем ли новости.

    cd /root/bots/max_parser && venv/bin/python scripts/repeats_review.py          # последние 24 ч
    cd /root/bots/max_parser && venv/bin/python scripts/repeats_review.py 48 50    # 48 ч, до 50 пар

Пересказ (похожесть меньше 1) бот пишет строкой [DEDUP] (database.log_repeat):
город, номер поста-оригинала, похожесть, начало текста повтора (сам повтор в
базу не попадает) и начало текста оригинала из его отпечатка (сам пост живёт в
базе 3-7 дней, отпечаток - 30). Пары - от самой низкой похожести: ошибки, если
они есть, живут у порога (bots_core.prints.THRESHOLD). Найденная ошибка - пара в
набор ядра (bots-core tests/data/repeats.json) и разбор порога там.

Точные копии (похожесть 1) не показываются: они пишутся в DEBUG (#14).

Только чтение: логи; из базы (mode=ro, как scripts/daily_check.py) - только названия городов.
"""
import re
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from daily_check import DB_PATH, LOG_DIR, log_records  # noqa: E402
from utils import clock  # noqa: E402  (только часы: база не открывается кодом бота)

REPEAT = re.compile(r"^\[DEDUP\] folder=(\d+) post=(\S+) like=(\S+) score=([\d.]+) at=(\S+) "
                    r"text=('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\") was=(.*)$", re.S)


def pairs(log_dir: Path, hours: float, now) -> list:
    """[(время, город, ключ повтора, похожесть, текст повтора, текст оригинала или None)]
    по строкам лога, от самой низкой похожести."""
    since = (now - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    found = []
    for at, _level, _logger, message in log_records(log_dir, since, hours):
        m = REPEAT.match(message)
        if not m:
            continue
        folder, key, _like, score, _where, text, was = m.groups()
        found.append((at, int(folder), key, float(score), _literal(text), _literal(was)))
    return sorted(found, key=lambda p: p[3])


def _literal(text: str) -> str:
    """Текст из строки лога: там он записан как repr (None - нет текста)."""
    import ast
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return text


def report(db_path: Path, log_dir: Path, hours: float, now, limit: int = 30) -> str:
    found = pairs(log_dir, hours, now)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        names = dict(conn.execute("SELECT id, name FROM folders"))
        lines = [f"Отсеянные пересказы за {hours:g} ч: {len(found)}"
                 + (f", показаны {limit} с самой низкой похожестью" if len(found) > limit else "")]
        for at, folder, key, score, text, was in found[:limit]:
            lines += ["", f"{score:.2f}  {at[5:16]}  {names.get(folder, folder)}  {key}",
                      "   было: " + (was or "текста оригинала нет (отпечаток до 18.11.2026)"),
                      "   повтор: " + _flat(text)]
        return "\n".join(lines)
    finally:
        conn.close()


def _flat(text: str) -> str:
    return " / ".join(part.strip() for part in (text or "").splitlines() if part.strip())


if __name__ == "__main__":
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else 24
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    print(report(DB_PATH, LOG_DIR, hours, clock.utc_now(), limit))
