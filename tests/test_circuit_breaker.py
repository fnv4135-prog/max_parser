"""Circuit breaker for the VK and Telegram APIs (#17).

These tests pin the current behaviour before the parsing rewrites (#22, #23):
CLOSED -> OPEN after N errors in a row, a pause that doubles after every
failed test request up to a ceiling, and a reset on success. They run on the
real database layer; an expired pause is made by writing resume_at into the
past through the same database method the breaker uses, not by patching time.
"""
import logging
import sys
import types
from datetime import datetime, timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import db  # noqa: E402
from utils import clock  # noqa: E402
from utils.circuit_breaker import CircuitBreaker  # noqa: E402

HOUR = 3600


def vk_breaker():
    return CircuitBreaker(db, threshold=5, initial_pause=3 * HOUR, max_pause=24 * HOUR)


def tg_breaker():
    return CircuitBreaker(db, threshold=3, initial_pause=6 * HOUR, max_pause=48 * HOUR)


def state(source_type="vk"):
    return db.get_circuit_breaker_state(source_type)


def expire_pause(source_type="vk"):
    """The pause is over: same state, resume_at one second in the past."""
    s = state(source_type)
    past = (clock.utc_now() - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")
    db.update_circuit_breaker(source_type, s["state"], s["consecutive_errors"], s["pause_seconds"],
                              s["opened_at"], past)


def resume_in(source_type="vk") -> float:
    resume = datetime.strptime(state(source_type)["resume_at"][:19], "%Y-%m-%d %H:%M:%S")
    return (resume - clock.utc_now()).total_seconds()


def trip(breaker, source_type="vk"):
    for _ in range(breaker.threshold):
        tripped = breaker.record_error(source_type, 9)
    assert tripped


# --- CLOSED -> OPEN --------------------------------------------------------------

def test_new_breaker_lets_requests_through():
    assert vk_breaker().is_open("vk") is False
    assert state()["state"] == "closed"


def test_opens_on_the_fifth_error_in_a_row():
    cb = vk_breaker()
    assert [cb.record_error("vk", 9) for _ in range(4)] == [False] * 4
    assert (state()["state"], state()["consecutive_errors"]) == ("closed", 4)
    assert cb.is_open("vk") is False

    assert cb.record_error("vk", 9) is True
    assert state()["state"] == "open" and state()["pause_seconds"] == 3 * HOUR
    assert 3 * HOUR - 60 < resume_in() <= 3 * HOUR
    assert cb.is_open("vk") is True


def test_success_resets_the_count():
    cb = vk_breaker()
    for _ in range(4):
        cb.record_error("vk", 9)
    cb.record_success("vk")
    assert state()["consecutive_errors"] == 0
    assert [cb.record_error("vk", 9) for _ in range(4)] == [False] * 4     # counting starts again


# --- OPEN -> HALF_OPEN -> OPEN / CLOSED ------------------------------------------------

def test_after_the_pause_one_test_request_is_allowed():
    cb = vk_breaker()
    trip(cb)
    expire_pause()
    assert cb.is_open("vk") is False
    assert state()["state"] == "half_open"


def test_failed_test_request_doubles_the_pause_up_to_the_ceiling():
    cb = vk_breaker()
    trip(cb)
    pauses = []
    for _ in range(5):
        expire_pause()
        cb.is_open("vk")                                   # -> half_open
        assert cb.record_error("vk", 9) is True            # the test request failed
        pauses.append(state()["pause_seconds"] // HOUR)
        assert cb.is_open("vk") is True
    assert pauses == [6, 12, 24, 24, 24]
    assert 24 * HOUR - 60 < resume_in() <= 24 * HOUR


def test_successful_test_request_closes_and_restores_the_first_pause():
    cb = vk_breaker()
    trip(cb)
    expire_pause()
    cb.is_open("vk")
    cb.record_error("vk", 9)                               # pause 6 h now
    expire_pause()
    cb.is_open("vk")
    cb.record_success("vk")
    s = state()
    assert (s["state"], s["consecutive_errors"], s["pause_seconds"], s["opened_at"], s["resume_at"]) == \
        ("closed", 0, 3 * HOUR, None, None)

    trip(cb)                                               # a new incident starts from 3 h again
    assert state()["pause_seconds"] == 3 * HOUR


# --- Telegram has its own settings and its own state ------------------------------------

def test_telegram_opens_after_three_errors_for_six_hours_up_to_two_days():
    cb = tg_breaker()
    assert [cb.record_error("tg") for _ in range(3)] == [False, False, True]
    assert state("tg")["pause_seconds"] == 6 * HOUR
    pauses = []
    for _ in range(4):
        expire_pause("tg")
        cb.is_open("tg")
        cb.record_error("tg")
        pauses.append(state("tg")["pause_seconds"] // HOUR)
    assert pauses == [12, 24, 48, 48]


def test_vk_and_telegram_do_not_share_state():
    trip(vk_breaker())
    assert tg_breaker().is_open("tg") is False
    assert state("tg")["consecutive_errors"] == 0


@pytest.mark.parametrize("name,threshold,initial,ceiling", [
    ("cb", 5, 3 * HOUR, 24 * HOUR),
    ("cb_tg", 3, 6 * HOUR, 48 * HOUR),
])
def test_the_bot_uses_these_settings(name, threshold, initial, ceiling):
    import scheduler.jobs as jobs
    breaker = getattr(jobs, name)
    assert (breaker.threshold, breaker.initial_pause, breaker.max_pause) == (threshold, initial, ceiling)


# --- pause_until: the API said when to come back (#22) -------------------------------------

def test_pause_until_opens_at_once_until_the_given_time():
    breaker = vk_breaker()
    until = clock.utc_now() + timedelta(hours=10)
    breaker.pause_until("vk", until, "daily quota")
    state = db.get_circuit_breaker_state("vk")
    assert state["state"] == "open" and state["resume_at"] == until.strftime("%Y-%m-%d %H:%M:%S")
    assert state["pause_seconds"] == 3 * HOUR               # the usual pause is kept
    assert breaker.is_open("vk")


def test_after_pause_until_a_failed_test_request_doubles_the_usual_pause():
    breaker = vk_breaker()
    breaker.pause_until("vk", clock.utc_now() - timedelta(minutes=1), "daily quota")
    assert not breaker.is_open("vk")                         # time has come: test request
    assert db.get_circuit_breaker_state("vk")["state"] == "half_open"
    assert breaker.record_error("vk", 29)
    assert db.get_circuit_breaker_state("vk")["pause_seconds"] == 6 * HOUR


def test_short_pause_is_logged_in_minutes(caplog):
    """The AI filter's breaker pauses for minutes; "OPEN на 0ч" would mislead."""
    ai = CircuitBreaker(db, threshold=2, initial_pause=600, max_pause=3600)
    for _ in range(2):
        ai.record_error("ai_api")
    assert "OPEN на 10мин" in caplog.text
    caplog.clear()
    vk = vk_breaker()
    for _ in range(5):
        vk.record_error("vk")
    assert "OPEN на 3ч" in caplog.text


def test_quiet_check_does_not_log_while_open(caplog):
    caplog.set_level(logging.INFO)
    ai = CircuitBreaker(db, threshold=1, initial_pause=600, max_pause=3600)
    ai.record_error("ai_api")
    caplog.clear()
    assert ai.is_open("ai_api", quiet=True) is True
    assert "CIRCUIT BREAKER" not in caplog.text
    assert ai.is_open("ai_api") is True
    assert "CIRCUIT BREAKER" in caplog.text
