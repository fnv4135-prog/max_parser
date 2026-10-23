"""How the bot logs (#14, utils/logging_setup.py, docs/logging.md).

On 06.10 bot.log and bot_error.log were the same file byte for byte (26 731
lines by 16:26 UTC, 1 error): the "error" log held every INFO line, and four
chatty loggers made 80% of the volume.
"""
import logging
import sys
import time
import types

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))   # main imports the parsers

from utils import logging_setup  # noqa: E402


@pytest.fixture
def configure(tmp_path):
    """Returns a function that runs setup_logging into a temporary folder.
    It is called inside the test, not here: pytest swaps sys.stdout between
    setup and the test itself, and the handler must hold the test's stdout.
    The root logger and the quiet loggers are put back afterwards."""
    root = logging.getLogger()
    saved = (root.level, list(root.handlers),
             {name: logging.getLogger(name).level for name in logging_setup.QUIET_LOGGERS})

    def run():
        logging_setup.setup_logging(str(tmp_path))
        return tmp_path / logging_setup.ERROR_LOG

    yield run
    for handler in [h for h in root.handlers if getattr(h, "_bot_handler", False)]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(saved[0])
    root.handlers[:] = saved[1]
    for name, level in saved[2].items():
        logging.getLogger(name).setLevel(level)


def _flush():
    for handler in logging.getLogger().handlers:
        handler.flush()


def test_error_log_holds_only_warnings_and_errors(configure, capsys):
    error_log = configure()
    log = logging.getLogger("scheduler.jobs")
    log.info("[TG_CYCLE] an ordinary line")
    log.warning("[SOURCE] a warning")
    log.error("[SEND] an error")
    _flush()
    errors = error_log.read_text(encoding="utf-8")
    assert "an ordinary line" not in errors
    assert "[WARNING] scheduler.jobs: [SOURCE] a warning" in errors
    assert "[ERROR] scheduler.jobs: [SEND] an error" in errors
    stdout = capsys.readouterr().out                      # bot.log is stdout, via systemd
    assert all(text in stdout for text in ("an ordinary line", "a warning", "an error"))


@pytest.mark.parametrize("name", [
    "apscheduler.executors.default",       # "Running job ..."
    "telethon.network.mtprotosender",      # connect / disconnect
    "telethon.client.users",               # "Sleeping for Ns on GetFileRequest"
    "aiohttp.access",                      # every webhook request
    "max_api",
])
def test_chatty_loggers_keep_only_warnings(configure, name):
    configure()
    logger = logging.getLogger(name)
    assert not logger.isEnabledFor(logging.INFO)
    assert logger.isEnabledFor(logging.WARNING)


@pytest.mark.parametrize("name", [
    "scheduler.jobs", "database", "utils.ai_filter", "parsers.tg_parser", "handlers.autopilot",
    "max_api.press",                       # one [PRESS] line per press, for the daily check
])
def test_our_own_loggers_stay_at_info(configure, name):
    configure()
    assert logging.getLogger(name).isEnabledFor(logging.INFO)


def test_planner_skip_warning_is_kept(configure):
    """APScheduler's "skipped: maximum number of running instances" is the only
    sign of a hung planner run, so its logger is not quietened."""
    configure()
    assert logging.getLogger("apscheduler.scheduler").isEnabledFor(logging.WARNING)


def test_dedup_line_is_debug(configure):
    configure()
    assert not logging.getLogger("scheduler.jobs").isEnabledFor(logging.DEBUG)


def test_time_is_utc(configure):
    configure()
    record = logging.LogRecord("x", logging.INFO, "", 0, "m", None, None)
    record.created = 0.0                                   # 1970-01-01 00:00:00 UTC
    assert logging.Formatter.converter is time.gmtime
    assert logging.Formatter(logging_setup.FORMAT).format(record).startswith("1970-01-01 00:00:00")


def test_second_call_does_not_double_the_lines(configure, capsys):
    configure()
    error_log = configure()
    logging.getLogger("scheduler.jobs").warning("once")
    _flush()
    assert error_log.read_text(encoding="utf-8").count("once") == 1
    assert capsys.readouterr().out.count("once") == 1
    assert logging.getLogger("parsers.tg_parser").filters.count(logging_setup._NOISY_FILTER) == 1


def test_stdout_handler_writes_to_stdout(configure):
    configure()
    [stdout] = [h for h in logging.getLogger().handlers
                if getattr(h, "_bot_handler", False) and not isinstance(h, logging.FileHandler)]
    assert stdout.stream is sys.stdout and stdout.level == logging.INFO


def test_main_sets_up_logging_before_anything_else(configure, monkeypatch):
    """main.py configures logging on import (the other modules log while they
    are imported). Run its top level again from a clean state."""
    import importlib

    import main
    monkeypatch.setattr(logging.Formatter, "converter", time.localtime)
    for handler in [h for h in logging.getLogger().handlers if getattr(h, "_bot_handler", False)]:
        logging.getLogger().removeHandler(handler)
        handler.close()
    importlib.reload(main)
    assert logging.Formatter.converter is time.gmtime
    files = [h.baseFilename for h in logging.getLogger().handlers
             if getattr(h, "_bot_handler", False) and isinstance(h, logging.FileHandler)]
    assert [f.replace("\\", "/").rsplit("/", 2)[-2:] for f in files] == [["logs", "bot_error.log"]]

