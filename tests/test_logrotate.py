"""deploy/logrotate.conf keeps a year of logs, compressed (docs/logging.md):
one rule for both bots (bots-core docs/architecture.md, layer "Наблюдаемость")."""
import re
from pathlib import Path

CONF = (Path(__file__).resolve().parent.parent / "deploy" / "logrotate.conf").read_text(encoding="utf-8")


def test_a_year_of_daily_compressed_logs():
    body = CONF[CONF.index("{"):]
    assert re.findall(r"^\s*rotate (\d+)$", body, re.M) == ["365"]
    for directive in ("daily", "compress", "delaycompress", "copytruncate"):
        assert re.search(rf"^\s*{directive}$", body, re.M), directive


def test_both_log_files_are_rotated():
    head = CONF[:CONF.index("{")]
    assert "/root/bots/max_parser/logs/bot.log " in head and "/root/bots/max_parser/logs/bot_error.log" in head
