"""scripts/urgent_daily_stats.py reads only the log files of the asked day:
with a year of logs (docs/logging.md) reading every file meant up to 365 archives."""
import gzip
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import urgent_daily_stats as uds  # noqa: E402

TODAY = date(2026, 11, 10)


def names(day):
    return [p.name for p in uds.log_paths(day, TODAY)]


def test_the_file_of_the_day_and_its_neighbours_only():
    assert names(TODAY) == ["bot.log", "bot.log.1", "bot.log.1.gz"]
    assert names(date(2026, 11, 9)) == ["bot.log", "bot.log.1", "bot.log.1.gz", "bot.log.2", "bot.log.2.gz"]
    assert names(date(2026, 5, 1)) == ["bot.log.192", "bot.log.192.gz", "bot.log.193", "bot.log.193.gz",
                                        "bot.log.194", "bot.log.194.gz"]


def line(day, city, verdict):
    return f"{day} 10:00:00,001 [INFO] utils.ai_filter: [AI-фильтр] post=5 {city}: {verdict} (1.0s, m) - [срочные] ок\n"


def test_counts_the_day_from_its_file(tmp_path, monkeypatch, capsys):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "bot.log.1").write_text(line("2026-11-09", "Казань", "OK") + line("2026-11-09", "Казань", "REJECT")
                                    + line("2026-11-10", "Казань", "OK"), encoding="utf-8")
    with gzip.open(logs / "bot.log.50.gz", "wt", encoding="utf-8") as f:      # far away: not read
        f.write(line("2026-11-09", "Казань", "OK"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["urgent_daily_stats.py", "2026-11-09"])
    monkeypatch.setattr(uds.clock, "utc_now", lambda: datetime(2026, 11, 10, 3, 0))
    uds.main()
    out = capsys.readouterr().out
    assert "дошло до очереди: 1, отклонено фильтром: 1" in out
    assert "Казань" in out and "дошло=  1  отклонено=  1" in out


def run(monkeypatch, tmp_path, *argv):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["urgent_daily_stats.py", *argv])
    monkeypatch.setattr(uds.clock, "utc_now", lambda: datetime(2026, 11, 10, 3, 0))
    uds.main()


def test_a_future_or_malformed_date_is_said_plainly(tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="дата в будущем"):
        run(monkeypatch, tmp_path, "2026-11-12")
    with pytest.raises(SystemExit, match="ГГГГ-ММ-ДД"):
        run(monkeypatch, tmp_path, "9 ноября")
