"""Which model answers the AI filter (#53): the external one, the local one as a
spare, the circuit breaker between them and the switch by folder.

The external API and ollama are replaced (no network in CI); the chain, the
queue, the breaker and its table in the test database are real.
"""
import asyncio
import logging

import pytest

from utils import ai_filter as af
from utils import llm_api

ANSWER = {"ad_reason": "новость", "is_ad": False, "region_reason": "свой город", "is_wrong_region": False}
LOCAL_ANSWER = {**ANSWER, "ad_reason": "локальная модель"}


@pytest.fixture
def models(monkeypatch):
    """Both models replaced. `api` is an answer or an exception; calls are counted."""
    state = {"api": ANSWER, "api_calls": 0, "local_calls": 0, "timeouts": []}

    def fake_api(prompt, schema, *, model, api_key, timeout):
        state["api_calls"] += 1
        state["timeouts"].append(timeout)
        assert model == af.API_MODEL and api_key == "sk-test"
        if isinstance(state["api"], Exception):
            raise state["api"]
        return llm_api.Reply(data=state["api"], cost_rub=0.05)

    def fake_local(prompt, schema):
        state["local_calls"] += 1
        return LOCAL_ANSWER

    monkeypatch.setattr(af.llm_api, "complete_json", fake_api)
    monkeypatch.setattr(af, "_classify_sync", fake_local)
    monkeypatch.setattr(af, "_models", {"api": 0, "fallback": 0, "cost_rub": 0.0})
    monkeypatch.setenv(af.API_KEY_ENV, "sk-test")
    monkeypatch.setenv(af.API_SWITCH, "4")
    return state


# --- the switch ----------------------------------------------------------------------------------

def test_api_only_in_switched_folders_and_with_a_key(models, monkeypatch):
    assert af._use_api(4, "замена") is True
    assert af._use_api(7, "замена") is False
    monkeypatch.setenv(af.API_SWITCH, "*")
    assert af._use_api(7, "автопилот") is True
    monkeypatch.setenv(af.API_KEY_ENV, "")
    assert af._use_api(4, "замена") is False       # no key: the local model, as before


def test_urgent_posts_stay_on_the_local_model(models, monkeypatch):
    monkeypatch.setenv(af.API_SWITCH, "*")
    assert af._use_api(4, "срочные") is False
    assert af._use_api(4, "") is False             # an unknown caller does not spend money
    r = classify(4, monkeypatch, source="срочные")
    assert r["model"] == af.MODEL and models["api_calls"] == 0


def test_empty_switch_is_the_stop_tap(models, monkeypatch):
    monkeypatch.setenv(af.API_SWITCH, "")
    assert af._use_api(4, "замена") is False


# --- the chain -----------------------------------------------------------------------------------

def test_without_api_only_the_local_model_answers(models):
    assert af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, False) == (LOCAL_ANSWER, af.MODEL)
    assert models["api_calls"] == 0
    assert af.take_model_stats() == {"api": 0, "fallback": 0, "cost_rub": 0.0}


def test_api_answers_and_its_cost_is_counted(models):
    assert af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True) == (ANSWER, af.API_MODEL)
    assert models["local_calls"] == 0
    assert models["timeouts"] == [af.API_TIMEOUT_SECONDS]
    assert af.take_model_stats() == {"api": 1, "fallback": 0, "cost_rub": 0.05}
    assert af.take_model_stats() == {"api": 0, "fallback": 0, "cost_rub": 0.0}     # the hour starts over


def test_api_failure_falls_back_to_the_local_model(models, caplog):
    models["api"] = llm_api.LlmApiError("no answer: TimeoutError: timed out")
    with caplog.at_level(logging.WARNING):
        assert af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True) == (LOCAL_ANSWER, af.MODEL)
    assert "[AI_FALLBACK]" in caplog.text and "timed out" in caplog.text
    assert af.take_model_stats()["fallback"] == 1


def test_breaker_sends_checks_straight_to_the_local_model(models, caplog):
    models["api"] = llm_api.LlmApiError("HTTP 502: bad gateway")
    for _ in range(af.API_BREAKER_THRESHOLD):
        af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True)
    assert models["api_calls"] == af.API_BREAKER_THRESHOLD
    caplog.clear()
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            assert af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True) == (LOCAL_ANSWER, af.MODEL)
    assert models["api_calls"] == af.API_BREAKER_THRESHOLD      # the API is not asked while open
    assert "CIRCUIT BREAKER" not in caplog.text                 # and the log is not flooded per check
    assert af.take_model_stats()["fallback"] == af.API_BREAKER_THRESHOLD + 3


def test_api_success_resets_the_error_count(models):
    models["api"] = llm_api.LlmApiError("HTTP 502")
    for _ in range(af.API_BREAKER_THRESHOLD - 1):
        af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True)
    models["api"] = ANSWER
    af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True)
    models["api"] = llm_api.LlmApiError("HTTP 502")
    af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True)
    af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True)
    assert models["api_calls"] == af.API_BREAKER_THRESHOLD + 2  # still asked: the count started over


# --- through the real queue ----------------------------------------------------------------------

def classify(folder_id, monkeypatch, source="замена"):
    async def go():
        monkeypatch.setattr(af, "_QUEUE", asyncio.PriorityQueue())
        monkeypatch.setattr(af, "_worker_task", None)
        try:
            return await af.classify_post("Пост", folder_id=folder_id, city="Город", source=source, post_id=7)
        finally:
            af._worker_task.cancel()
    return asyncio.run(go())


def test_verdict_names_the_model_that_answered(models, monkeypatch, caplog):
    with caplog.at_level(logging.INFO):
        r = classify(4, monkeypatch)
    assert r["passed"] is True and r["model"] == af.API_MODEL
    assert f"{af.API_MODEL}) - [замена] ок" in caplog.text

    r = classify(7, monkeypatch)                               # folder not switched
    assert r["model"] == af.MODEL


def test_fallback_verdict_is_stored_as_the_local_model(models, monkeypatch):
    models["api"] = llm_api.LlmApiError("HTTP 500")
    r = classify(4, monkeypatch)
    assert r["model"] == af.MODEL and models["local_calls"] == 1


def test_both_models_failing_still_lets_the_post_through(models, monkeypatch):
    models["api"] = llm_api.LlmApiError("HTTP 500")

    def local_down(prompt, schema):
        raise ConnectionRefusedError("ollama is down")
    monkeypatch.setattr(af, "_classify_sync", local_down)
    r = classify(4, monkeypatch)
    assert r == {"passed": True, "reason": ""}                  # fail open, no "model": not checked


# --- the prompt ----------------------------------------------------------------------------------

def test_film_and_music_selections_are_ads_in_the_prompt():
    prompt = af.city_prompt("текст", 4)
    assert "фильмов, сериалов, музыки и концертов" in prompt


# --- review findings -----------------------------------------------------------------------------

def test_unexpected_api_error_still_falls_back_and_hides_its_text(models, caplog):
    models["api"] = ValueError("Invalid header value b'Bearer sk-test\\n'")
    with caplog.at_level(logging.WARNING):
        assert af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True) == (LOCAL_ANSWER, af.MODEL)
    assert "sk-test" not in caplog.text and "ValueError" in caplog.text


def test_breaker_database_failure_does_not_skip_the_check(models, monkeypatch, caplog):
    class BrokenBreaker:
        def is_open(self, *a, **k):
            raise RuntimeError("database is locked")
        record_success = record_error = is_open
    monkeypatch.setattr(af, "_breaker", BrokenBreaker())
    with caplog.at_level(logging.WARNING):
        assert af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True) == (ANSWER, af.API_MODEL)
    assert "database is locked" in caplog.text


def test_key_is_stripped(models, monkeypatch):
    monkeypatch.setenv(af.API_KEY_ENV, " sk-test \n")
    assert af._use_api(4, "замена") is True
    # fake_api asserts the key; a failed assert there would show up as a fallback
    assert af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True) == (ANSWER, af.API_MODEL)


def test_half_open_asks_the_api_once_and_doubles_the_pause(models):
    from datetime import timedelta

    from database import db
    from utils import clock
    models["api"] = llm_api.LlmApiError("HTTP 502")
    for _ in range(af.API_BREAKER_THRESHOLD):
        af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True)
    state = db.get_circuit_breaker_state(af.API_BREAKER)
    past = (clock.utc_now() - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")
    db.update_circuit_breaker(source_type=af.API_BREAKER, state="open", consecutive_errors=state["consecutive_errors"],
                              pause_seconds=state["pause_seconds"], opened_at=state["opened_at"], resume_at=past)
    for _ in range(3):
        af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True)
    assert models["api_calls"] == af.API_BREAKER_THRESHOLD + 1      # one test request, not three
    assert db.get_circuit_breaker_state(af.API_BREAKER)["pause_seconds"] == 2 * af.API_BREAKER_PAUSE


def test_aggregator_folder_uses_its_own_schema_through_the_api(models, monkeypatch):
    monkeypatch.setenv(af.API_SWITCH, "*")
    models["api"] = {"passed": False, "reason": "продажа курсов"}
    r = classify(next(iter(af.AD_ONLY_FOLDER_IDS)), monkeypatch)
    assert r == {"passed": False, "reason": "[замена] реклама: продажа курсов", "model": af.API_MODEL}


def test_empty_switch_never_touches_the_breaker(models, monkeypatch):
    from database import db
    monkeypatch.setenv(af.API_SWITCH, "")
    monkeypatch.setattr(af, "_breaker", None)
    classify(4, monkeypatch)
    assert af._breaker is None and models["api_calls"] == 0
    assert db.get_circuit_breaker_state(af.API_BREAKER)["state"] == "closed"
