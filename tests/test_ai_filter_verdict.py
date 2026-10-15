"""What the AI filter does with the model's answer (#53).

The model itself is replaced here (there is none in CI): these tests check our
side. The reason starts with a label, so the database and the logs show why a
post was rejected; the own-region safety net still overrides the model; a
failure of the model lets the post through. The prompt wording is checked on
the server against real posts: scripts/ai_filter_check.py.
"""
import asyncio

import pytest

from utils import ai_filter as af


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def model(monkeypatch):
    """The model's raw answer for the next call; the prompt it got is kept."""
    state = {"answer": None, "prompts": []}

    async def fake_enqueue(prompt, schema, source, background, use_api):
        state["prompts"].append(prompt)
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"], af.MODEL

    monkeypatch.setattr(af, "_enqueue", fake_enqueue)
    return state


def city_answer(is_ad=False, is_wrong_region=False):
    return {"ad_reason": "продажа билетов", "is_ad": is_ad,
            "region_reason": "событие в Казани", "is_wrong_region": is_wrong_region}


@pytest.mark.parametrize("is_ad,wrong,passed,reason", [
    (False, False, True, "ок"),
    (True, False, False, "реклама: продажа билетов"),
    (False, True, False, "чужой регион: событие в Казани"),
    (True, True, False, "реклама: продажа билетов; чужой регион: событие в Казани"),
])
def test_reason_says_why(model, is_ad, wrong, passed, reason):
    model["answer"] = city_answer(is_ad, wrong)
    r = run(af.classify_post("Пост", folder_id=4, city="Челябинск"))
    assert r["passed"] is passed and r["reason"] == reason and r["model"] == af.MODEL


def test_source_tag_comes_before_the_label(model):
    model["answer"] = city_answer(is_ad=True)
    r = run(af.classify_post("Пост", folder_id=4, city="Челябинск", source="замена"))
    assert r["reason"] == "[замена] реклама: продажа билетов"


def test_own_region_in_the_text_overrides_the_model(model):
    model["answer"] = city_answer(is_wrong_region=True)
    r = run(af.classify_post("В Челябинске открыли мост", folder_id=4, city="Челябинск"))
    assert r["passed"] is True and r["reason"] == "ок"


def test_aggregator_rejection_is_labelled_as_ad(model):
    model["answer"] = {"reason": "скидка в магазине", "passed": False}
    r = run(af.classify_post("Скидка 50%", folder_id=14))
    assert r["passed"] is False and r["reason"] == "реклама: скидка в магазине"


def test_aggregator_pass_keeps_the_model_reason(model):
    model["answer"] = {"reason": "новость", "passed": True}
    r = run(af.classify_post("Новость", folder_id=14))
    assert r["passed"] is True and r["reason"] == "новость"


def test_model_failure_lets_the_post_through(model):
    model["answer"] = TimeoutError("ollama")
    r = run(af.classify_post("Пост", folder_id=4, city="Челябинск"))
    assert r == {"passed": True, "reason": ""}


def test_the_bot_sends_the_same_prompt_as_the_check_script(model):
    model["answer"] = city_answer()
    run(af.classify_post("Пост про мост", folder_id=4, city="Челябинск"))
    assert model["prompts"] == [af.ad_check("Пост про мост", 4)[0]]          # what the script sends


def test_prompt_keeps_native_ads_and_drops_price_as_a_sign():
    prompt = af.city_prompt("Пост", 4)
    assert "— нативная:" in prompt
    kinds = af.AD_DEFINITION[af.AD_DEFINITION.index("Виды рекламы"):af.AD_DEFINITION.index("Не реклама")]
    for word in ("цен", "контакт", "адрес"):                # not signs of an ad (#65)
        assert word not in kinds, word
