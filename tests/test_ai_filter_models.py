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
    monkeypatch.setattr(af, "_models", {"api": 0, "fallback": 0, "cost_rub": 0.0, "api_seconds": 0.0})
    monkeypatch.setenv(af.API_KEY_ENV, "sk-test")
    monkeypatch.setenv(af.API_SWITCH, "4")
    return state


def counts(stats):
    """The stats without the time, which is not the same twice."""
    return {k: v for k, v in stats.items() if k != "api_seconds"}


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
    assert counts(af.take_model_stats()) == {"api": 0, "fallback": 0, "cost_rub": 0.0}


def test_api_answers_and_its_cost_is_counted(models):
    assert af._classify_chain("p", af.RESPONSE_SCHEMA_CITY, True) == (ANSWER, af.API_MODEL)
    assert models["local_calls"] == 0
    assert models["timeouts"] == [af.API_TIMEOUT_SECONDS]
    assert counts(af.take_model_stats()) == {"api": 1, "fallback": 0, "cost_rub": 0.05}
    assert af.take_model_stats() == {"api": 0, "fallback": 0, "cost_rub": 0.0, "api_seconds": 0.0}  # the hour starts over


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
            return await af.classify_post("Пост", settings=S(folder_id), source=source, post_id=7)
        finally:
            if af._worker_task:                  # no local check, no worker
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
    prompt = af.city_prompt("текст", S(4))
    assert "подборки фильмов, сериалов, музыки, концертов" in " ".join(prompt.split())   # owner's rule (#84)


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
    r = classify(next(iter({f for f, st in seed_settings().items() if st.is_aggregator})), monkeypatch)
    assert r == {"passed": False, "reason": "[замена] реклама: продажа курсов", "model": af.API_MODEL, "says": ("ad",)}


def test_empty_switch_never_touches_the_breaker(models, monkeypatch):
    from database import db
    monkeypatch.setenv(af.API_SWITCH, "")
    monkeypatch.setattr(af, "_breaker", None)
    classify(4, monkeypatch)
    assert af._breaker is None and models["api_calls"] == 0
    assert db.get_circuit_breaker_state(af.API_BREAKER)["state"] == "closed"


# --- the external model does not wait for the local one (14.10) -----------------------------
#
# One queue and one worker: an API check waited behind urgent checks on the
# local model (~30 s each) - up to 50 s in the log for a 3-5 s answer, and the
# hour's checks went to the spare model. Now up to API_PARALLEL API checks go at
# once, outside the queue; one the API does not answer joins the local queue
# with its own priority.

import re  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from filter_fixtures import seed_settings, settings as S  # noqa: E402


def run_checks(monkeypatch, *checks):
    """classify_post for each (folder_id, source) at once, through the real
    queue; returns the results in the same order and the order they finished."""
    finished = []

    async def go():
        monkeypatch.setattr(af, "_QUEUE", asyncio.PriorityQueue())
        monkeypatch.setattr(af, "_worker_task", None)

        async def one(i, folder_id, source):
            r = await af.classify_post(f"Пост {i}", settings=S(folder_id), source=source, post_id=i)
            finished.append(i)
            return r
        try:
            return await asyncio.gather(*(one(i, f, s) for i, (f, s) in enumerate(checks)))
        finally:
            if af._worker_task:
                af._worker_task.cancel()
    return asyncio.run(go()), finished


def test_api_check_does_not_wait_for_a_busy_local_model(models, monkeypatch):
    local_free = threading.Event()

    def slow_local(prompt, schema):
        local_free.wait(5)
        models["local_calls"] += 1
        return LOCAL_ANSWER
    monkeypatch.setattr(af, "_classify_sync", slow_local)

    async def scenario():
        monkeypatch.setattr(af, "_QUEUE", asyncio.PriorityQueue())
        monkeypatch.setattr(af, "_worker_task", None)
        try:
            urgent = asyncio.create_task(af.classify_post("Срочный", settings=S(7), source="срочные"))
            await asyncio.sleep(0.05)                    # the local model is busy with it
            replace = await asyncio.wait_for(
                af.classify_post("Замена", settings=S(4), source="замена"), timeout=2)
            busy = not urgent.done()
            local_free.set()
            return replace, busy, await urgent
        finally:
            local_free.set()
            if af._worker_task:
                af._worker_task.cancel()

    replace, local_was_busy, urgent = asyncio.run(scenario())
    assert replace["model"] == af.API_MODEL and local_was_busy
    assert urgent["model"] == af.MODEL


def test_check_the_api_did_not_answer_keeps_its_priority_in_the_local_queue(models, monkeypatch):
    models["api"] = llm_api.LlmApiError("no answer: TimeoutError")
    gate = threading.Event()
    order = []

    def local(prompt, schema):
        order.append(prompt)
        if len(order) == 1:
            gate.wait(5)                         # the first check holds the model
        return LOCAL_ANSWER
    monkeypatch.setattr(af, "_classify_sync", local)

    async def scenario():
        monkeypatch.setattr(af, "_QUEUE", asyncio.PriorityQueue())
        monkeypatch.setattr(af, "_worker_task", None)
        try:
            first = asyncio.create_task(af.classify_post("Первый", settings=S(7), source="срочные"))
            await asyncio.sleep(0.05)
            urgent = asyncio.create_task(af.classify_post("Срочный", settings=S(7), source="срочные"))
            await asyncio.sleep(0.05)
            replace = asyncio.create_task(af.classify_post("Замена", settings=S(4), source="замена"))
            for _ in range(200):                 # until the API failed and "Заменить" is in the queue
                if af._QUEUE.qsize() == 2:
                    break
                await asyncio.sleep(0.01)
            gate.set()
            return await asyncio.gather(first, urgent, replace)
        finally:
            if af._worker_task:
                af._worker_task.cancel()

    results = asyncio.run(scenario())
    assert all(r["model"] == af.MODEL for r in results)
    assert ["Первый" in p for p in order] == [True, False, False]
    assert "Замена" in order[1] and "Срочный" in order[2]      # "Заменить" (0) before urgent (2)


def test_at_most_api_parallel_checks_at_once(models, monkeypatch):
    lock = threading.Lock()
    now = {"in": 0, "max": 0}

    all_in = threading.Barrier(af.API_PARALLEL, timeout=5)

    def slow_api(prompt, schema, *, model, api_key, timeout):
        with lock:
            now["in"] += 1
            now["max"] = max(now["max"], now["in"])
        if now["max"] < af.API_PARALLEL or all_in.n_waiting:
            try:
                all_in.wait()                    # the first API_PARALLEL meet here: they run at once
            except threading.BrokenBarrierError:
                pass
        time.sleep(0.05)
        with lock:
            now["in"] -= 1
        return llm_api.Reply(data=ANSWER, cost_rub=0.05)
    monkeypatch.setattr(af.llm_api, "complete_json", slow_api)

    results, _ = run_checks(monkeypatch, *[(4, "автопилот")] * (af.API_PARALLEL + 2))

    assert all(r["model"] == af.API_MODEL for r in results)
    assert now["max"] == af.API_PARALLEL == 4               # in parallel, but not all at once


def test_api_time_is_counted_without_the_queue(models, monkeypatch):
    def api_in_a_while(prompt, schema, *, model, api_key, timeout):
        time.sleep(0.05)
        return llm_api.Reply(data=ANSWER, cost_rub=0.05)
    monkeypatch.setattr(af.llm_api, "complete_json", api_in_a_while)

    run_checks(monkeypatch, (4, "замена"))

    stats = af.take_model_stats()
    assert stats["api"] == 1 and 0.05 <= stats["api_seconds"] < 1


def test_fallback_line_says_how_long_the_api_took(models, monkeypatch, caplog):
    models["api"] = llm_api.LlmApiError("no answer: TimeoutError: The read operation timed out")
    run_checks(monkeypatch, (4, "замена"))
    [line] = [r.getMessage() for r in caplog.records if "[AI_FALLBACK]" in r.getMessage()]
    assert re.search(r"timed out \(\d+\.\ds\); проверяет", line)


def test_unexpected_error_around_the_api_goes_to_the_local_model(models, monkeypatch):
    def broken(prompt, schema):
        raise RuntimeError("executor is gone")
    monkeypatch.setattr(af, "_ask_api", broken)

    results, _ = run_checks(monkeypatch, (4, "замена"))

    assert results[0]["model"] == af.MODEL and models["local_calls"] == 1
    assert af.take_model_stats()["fallback"] == 1               # counted in [AI_POOL] too
