"""Smoke test of the whole bot: every command and every input state.

Each case goes through the real dispatcher built by main._build_dispatcher,
with the same handler order as in production. Two things are checked for
each case:
  - no handler crashes (the dispatcher logs and swallows exceptions, so the
    log is where a crash shows up);
  - the bot never edits or deletes the admin's own message. MAX refuses that
    in a dialog, see tests/fakes.py; conftest.py turns it into a failure (#36).

/parse_now is left out: it starts real VK and RSS parsing over the network.
"""
import logging
import sys
import types

import pytest

# parsers/tg_parser.py imports tg_identity from /root/bots/shared, outside this
# repository; main.py pulls the parsers in through scheduler.jobs.
sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
import state  # noqa: E402
from fakes import ADMIN, Admin, FakeBot, photo  # noqa: E402

NETWORK_COMMANDS = {"/parse_now"}


def registered_commands():
    bot = FakeBot()
    dp = main._build_dispatcher(bot)
    FakeBot.instances.remove(bot)
    return sorted(p for p, _ in dp._message_handlers if p and p not in NETWORK_COMMANDS)


# Known crash, tracked as a separate issue: the source input state without the
# city and type saved by the previous steps (the two dicts are shared with the
# channel flow) crashes on a NOT NULL constraint instead of asking to start over.
KNOWN_CRASHES = {("SourceStates:waiting_value", "text")}


def input_states():
    return sorted(
        value
        for cls in vars(state).values()
        if isinstance(cls, type) and cls.__name__.endswith("States")
        for name, value in vars(cls).items()
        if not name.startswith("_") and isinstance(value, str)
    )


def input_cases():
    for input_state in input_states():
        for message in ("text", "photo"):
            marks = []
            if (input_state, message) in KNOWN_CRASHES:
                marks = [pytest.mark.xfail(strict=True, reason="known crash, separate issue")]
            yield pytest.param(input_state, message, marks=marks, id=f"{input_state}-{message}")


@pytest.fixture
def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def assert_no_crash(caplog):
    crashes = [r.getMessage() for r in caplog.records if "Исключение в хэндлере" in r.getMessage()]
    assert not crashes, crashes[0]


def test_every_command_is_covered():
    """New commands join the guard automatically; this keeps the list honest."""
    commands = registered_commands()
    assert "/start" in commands and "/posts" in commands and "/ad" in commands
    assert len(commands) >= 14


@pytest.mark.parametrize("command", registered_commands())
def test_command(admin, caplog, command):
    caplog.set_level(logging.ERROR)
    admin.say(command)
    assert_no_crash(caplog)
    assert admin.bot.calls, f"{command} did not answer"


@pytest.mark.parametrize("input_state,message", input_cases())
def test_input_state(admin, caplog, input_state, message):
    caplog.set_level(logging.ERROR)
    state.set_state(ADMIN, input_state)
    if message == "text":
        admin.say("12:30")
    else:
        admin.say(attachments=[photo("tok-1")])
    assert_no_crash(caplog)


def test_plain_text_without_state(admin, caplog):
    caplog.set_level(logging.ERROR)
    admin.say("привет")
    assert_no_crash(caplog)
    assert admin.bot.calls


def test_add_source_with_its_saved_steps(admin, caplog):
    """The full source input: city and type saved by the previous steps."""
    caplog.set_level(logging.ERROR)
    state.user_target_folder[ADMIN] = 1
    state.user_source_type[ADMIN] = "vk"
    state.set_state(ADMIN, state.SourceStates.waiting_value)
    admin.say("https://vk.com/club1")
    assert_no_crash(caplog)
    text, _ = admin.bot.last_screen()
    assert "Источник добавлен" in text
