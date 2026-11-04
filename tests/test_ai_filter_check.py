"""The check script (scripts/ai_filter_check.py, #53) counts and reports right.

The real model runs only on the server; here the script's own logic runs with
a stand-in classifier: verdict counts, a failed post does not stop the run,
the exit code, cost totals, and where the API key comes from.
"""
import pathlib
import sys

import pytest

from utils import llm_api

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import ai_filter_check as check  # noqa: E402
from filter_fixtures import seed_settings, settings as S  # noqa: E402

CASES = [
    {"id": 1, "folder_id": 7, "expected": "news", "note": "robots", "text": "ROBOTS"},
    {"id": 2, "folder_id": 7, "expected": "ad", "note": "show", "text": "SHOW"},
    {"id": 3, "folder_id": 7, "expected": "news", "note": "park", "text": "PARK"},
]


def verdict(is_ad, reason="r"):
    return {"ad_reason": reason, "is_ad": is_ad, "region_reason": "x", "is_wrong_region": False}


def classifier(answers, cost=None):
    """answers: text marker -> True/False (is_ad) or an exception to raise.
    Answers in the shape of the prompt's schema: city or aggregator."""
    def classify(prompt, schema):
        for marker, answer in answers.items():
            if marker in prompt:
                if isinstance(answer, Exception):
                    raise answer
                data = (verdict(answer) if schema is check.af.RESPONSE_SCHEMA_CITY
                        else {"reason": "r", "passed": not answer})
                return llm_api.Reply(data=data, cost_rub=cost, prompt_tokens=100, completion_tokens=10)
        raise AssertionError("unknown post")
    return classify


def run(answers, cost=None):
    lines = []
    code = check.run(CASES, classifier(answers, cost), seed_settings(), out=lines.append)
    return code, "\n".join(lines)


def test_all_right_exits_0():
    code, text = run({"ROBOTS": False, "SHOW": True, "PARK": False})
    assert code == 0
    assert "ads caught: 1/1   news passed: 2/2   no answer: 0" in text


def test_leaked_ad_exits_1():
    code, text = run({"ROBOTS": False, "SHOW": False, "PARK": False})
    assert code == 1
    assert "ads caught: 0/1" in text
    assert "FAIL: ads leaked: ['город 2', 'ИЗБА 2']" in text


def test_news_taken_as_ad_is_counted_and_shown():
    code, text = run({"ROBOTS": True, "SHOW": True, "PARK": False})
    assert code == 0
    assert "news passed: 1/2" in text
    assert "MISS #1" in text


def test_failed_post_does_not_stop_the_run():
    code, text = run({"ROBOTS": TimeoutError("timed out"), "SHOW": True, "PARK": False})
    assert code == 1
    assert "ERR  #1" in text and "TimeoutError: timed out" in text
    assert "ok   #3" in text                     # the run went on after the failure
    assert "news passed: 1/2   no answer: 1" in text
    assert "FAIL: no answer for: ['город 1', 'ИЗБА 1']" in text


def test_cost_is_summed_when_the_provider_reports_it():
    _, text = run({"ROBOTS": False, "SHOW": True, "PARK": False}, cost=0.05)
    assert "cost: 0.30 RUB for 6 answers, 0.0500 RUB per answer" in text      # two passes
    assert "tokens: prompt 600 completion 60 reasoning 0" in text


def test_no_cost_line_for_the_local_model():
    _, text = run({"ROBOTS": False, "SHOW": True, "PARK": False}, cost=None)
    assert "cost:" not in text


def test_the_prompts_are_the_bot_prompts():
    """A city post goes through its city's prompt and through the aggregator's."""
    seen = []
    check.run(CASES[:1], lambda p, schema: seen.append((p, schema)) or llm_api.Reply(
        data=verdict(False) if schema is check.af.RESPONSE_SCHEMA_CITY else {"reason": "r", "passed": True}),
        seed_settings(), out=lambda s: None)
    assert seen == [(check.af.city_prompt("ROBOTS", S(7)), check.af.RESPONSE_SCHEMA_CITY),
                    (check.af.aggregator_prompt("ROBOTS"), check.af.RESPONSE_SCHEMA_AGGREGATOR)]


def test_an_aggregator_post_goes_only_through_the_aggregator_prompt():
    case = {"id": 9, "folder_id": 14, "expected": "ad", "note": "casino", "text": "CASINO"}
    lines = []
    code = check.run([case], classifier({"CASINO": True}), seed_settings(), out=lines.append)
    text = "\n".join(lines)
    assert code == 0
    assert "== город: 0" in text and "== ИЗБА: 1" in text and "ok   #9" in text


def test_aggregator_verdict_passed_false_is_an_ad():
    code, text = run({"ROBOTS": False, "SHOW": True, "PARK": False})
    assert text.count("ads caught: 1/1   news passed: 2/2") == 2         # both passes


def test_api_classifier_sends_the_bot_schema(monkeypatch):
    calls = []
    monkeypatch.setattr(check.llm_api, "complete_json",
                        lambda prompt, schema, **kw: calls.append((prompt, schema, kw)) or llm_api.Reply(data={}))
    check.api_classifier("deepseek/deepseek-chat-v3.1", "sk-1")("P", check.af.RESPONSE_SCHEMA_CITY)
    assert calls == [("P", check.af.RESPONSE_SCHEMA_CITY,
                      {"model": "deepseek/deepseek-chat-v3.1", "api_key": "sk-1"})]


@pytest.fixture
def no_run(monkeypatch):
    """main() up to the run: records which classifier and key it got."""
    got = {}
    monkeypatch.setattr(check, "load_cases", lambda: CASES)
    monkeypatch.setattr(check, "api_classifier", lambda model, key: got.update(model=model, key=key) or "api")
    monkeypatch.setattr(check, "run", lambda cases, classify, settings: got.update(classify=classify) or 0)
    monkeypatch.setattr(check, "load_settings", lambda path: seed_settings())
    monkeypatch.setattr(check, "DB_PATH", ROOT)                    # exists
    return got


def test_key_from_the_environment(monkeypatch, no_run):
    monkeypatch.setenv("POLZA_API_KEY", " sk-env ")
    monkeypatch.setattr(check.getpass, "getpass", lambda prompt: pytest.fail("must not ask"))
    assert check.main(["--model", "google/gemini-2.5-flash"]) == 0
    assert no_run == {"model": "google/gemini-2.5-flash", "key": "sk-env", "classify": "api"}


def test_key_asked_hidden_when_not_in_the_environment(monkeypatch, no_run, capsys):
    monkeypatch.delenv("POLZA_API_KEY", raising=False)
    monkeypatch.setattr(check.getpass, "getpass", lambda prompt: "sk-typed")
    check.main(["--model", "m"])
    assert no_run["key"] == "sk-typed"
    assert "sk-typed" not in capsys.readouterr().out


def test_empty_key_stops_before_any_call(monkeypatch, no_run):
    monkeypatch.delenv("POLZA_API_KEY", raising=False)
    monkeypatch.setattr(check.getpass, "getpass", lambda prompt: "  ")
    assert check.main(["--model", "m"]) == 2
    assert "classify" not in no_run


def test_without_model_the_local_model_is_used(monkeypatch, no_run):
    monkeypatch.setattr(check.getpass, "getpass", lambda prompt: pytest.fail("must not ask"))
    check.main([])
    assert no_run["classify"] is check.ollama_classify


def test_local_model_answer_is_checked_by_the_same_schema(monkeypatch):
    monkeypatch.setattr(check.af, "_classify_sync", lambda prompt, schema: {"ad_reason": "r"})
    with pytest.raises(llm_api.LlmApiError, match="no field"):
        check.ollama_classify("P", check.af.RESPONSE_SCHEMA_CITY)


def test_local_model_broken_answer_is_err_not_a_crash(monkeypatch):
    monkeypatch.setattr(check.af, "_classify_sync", lambda prompt, schema: ["not", "a", "dict"])
    lines = []
    code = check.run(CASES, check.ollama_classify, seed_settings(), out=lines.append)
    assert code == 1
    assert "no answer: 3" in "\n".join(lines)


def test_text_of_an_unknown_error_is_not_printed():
    secret = "sk-SECRET-123"
    code, text = run({"ROBOTS": ValueError(f"Invalid header value b'Bearer {secret}\\n'"),
                      "SHOW": True, "PARK": False})
    assert secret not in text
    assert "error: ValueError" in text


@pytest.mark.parametrize("key", ["sk-abc\npasted", "sk-abc…", "sk abc", "ключ"])
def test_key_with_bad_characters_stops_and_is_not_printed(monkeypatch, no_run, capsys, key):
    monkeypatch.setenv("POLZA_API_KEY", key)
    assert check.main(["--model", "m"]) == 2
    assert "classify" not in no_run
    assert key not in capsys.readouterr().out


def test_settings_come_from_the_bot_database_read_only(tmp_path):
    """The script reads the same settings the bot uses (#26), without database.py."""
    from database import Database
    import sqlite3
    path = tmp_path / "news.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE folders (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany("INSERT INTO folders (id, name) VALUES (?, ?)", [(7, "Т"), (14, "И"), (2, "Без фильтра")])
    conn.commit()
    conn.close()
    Database(str(path))
    got = check.load_settings(path)
    assert got == {7: S(7), 14: S(14)}


def test_no_database_stops_before_any_call(monkeypatch, tmp_path):
    monkeypatch.setattr(check, "DB_PATH", tmp_path / "none.db")
    monkeypatch.setattr(check, "run", lambda *a: pytest.fail("must not run"))
    assert check.main([]) == 2


def test_a_database_from_before_the_settings_stops_before_any_call(monkeypatch, tmp_path):
    import sqlite3
    path = tmp_path / "news.db"
    sqlite3.connect(path).execute("CREATE TABLE folders (id INTEGER PRIMARY KEY, name TEXT)").connection.close()
    monkeypatch.setattr(check, "DB_PATH", path)
    monkeypatch.setattr(check, "run", lambda *a: pytest.fail("must not run"))
    assert check.load_settings(path) is None
    assert check.main([]) == 2
