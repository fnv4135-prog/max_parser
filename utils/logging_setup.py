"""
utils/logging_setup.py - how the bot logs (#14, docs/logging.md).

Two files, one writer each:
- logs/bot.log       - everything from INFO: stdout, appended by systemd
                       (max_news_parser.service, StandardOutput).
- logs/bot_error.log - WARNING and above only, written here; systemd appends
                       stderr (a crash traceback) to the same file.
Rotation: logrotate, deploy/logrotate.conf (daily at 00:00 UTC, a year, compressed).

Time in the log is UTC explicitly, not "the server's time, which happens to be
UTC" (docs/time.md): log commands cut the log by UTC.
"""
import logging
import os
import sys
import time

FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
ERROR_LOG = "bot_error.log"

# Loggers whose INFO is per-operation chatter, measured on 06.10 (26 731 lines
# by 16:26 UTC). Their warnings and errors still reach both files.
QUIET_LOGGERS = {
    "apscheduler.executors": logging.WARNING,  # "Running job" / "executed successfully": 5 127 lines
    "telethon": logging.WARNING,               # connect/disconnect, "Sleeping for Ns": ~1 700 lines;
                                               # FloodWait is counted in [TG_CYCLE] flood=
    "aiohttp.access": logging.WARNING,         # every MAX webhook request: 1 069 lines
    "max_api": logging.WARNING,                # upload URLs, chunks (20.08)
    "max_api.press": logging.INFO,             # one [PRESS] line per button press: kept (#81, 23.10)
}
# Kept on purpose: apscheduler.scheduler warnings ("skipped: maximum number of
# running instances") - for the planner it is the only sign of a hung run.


class _DropNoisyLines(logging.Filter):
    """Drops one line that was written for every photo and hid the rare useful
    lines of the same logger (e.g. "TG видео слишком длинное"). The logger
    stays at INFO; only this text is dropped."""
    _NOISY = ("[TG] Фото загружено, token получен",)

    def filter(self, record):
        msg = record.getMessage()
        return not any(s in msg for s in self._NOISY)


_NOISY_FILTER = _DropNoisyLines()


def setup_logging(log_dir: str = "logs") -> None:
    """Configures logging once at start; calling it again replaces the bot's
    own handlers instead of adding a second copy."""
    logging.Formatter.converter = time.gmtime
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in [h for h in root.handlers if getattr(h, "_bot_handler", False)]:
        root.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(FORMAT)
    stdout = logging.StreamHandler(sys.stdout)
    stdout.setLevel(logging.INFO)
    os.makedirs(log_dir, exist_ok=True)
    errors = logging.FileHandler(os.path.join(log_dir, ERROR_LOG), encoding="utf-8")
    errors.setLevel(logging.WARNING)
    for handler in (stdout, errors):
        handler.setFormatter(formatter)
        handler._bot_handler = True
        root.addHandler(handler)

    for name, level in QUIET_LOGGERS.items():
        logging.getLogger(name).setLevel(level)
    logging.getLogger("parsers.tg_parser").addFilter(_NOISY_FILTER)   # adds it once, even if called again
