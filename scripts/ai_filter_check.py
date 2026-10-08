"""Прогон набора реальных постов через ИИ-фильтр на сервере (#53).

Зачем. Промпт правится словами, и одно изменение может починить один случай и
сломать другой. Набор tests/data/ai_filter_cases.json - реальные посты из
каналов с правильным ответом: новости, которые модель раньше ошибочно считала
рекламой, и настоящая реклама (в том числе нативная), которая должна
по-прежнему отсекаться. Каждое изменение промпта или модели проверяется этим
прогоном: до правки и после.

Что проверяется. Только вердикт по рекламе (is_ad): промпт тот же, что у бота
(ai_filter.city_prompt), но регион здесь не смотрим, иначе реклама, отклонённая
за чужой регион, засчиталась бы как пойманная.

Какая модель.
- Без параметров - локальная модель бота (ollama, ai_filter._classify_sync):
      cd /root/bots/max_parser && venv/bin/python scripts/ai_filter_check.py
  Модель общая с работающим ботом: прогон идёт 10-25 минут и больше, бот в это
  время проверяет свои посты медленнее. Запускать вне циклов сбора.
- --model <id> - внешняя модель через API (utils/llm_api.py, polza.ai):
      venv/bin/python scripts/ai_filter_check.py --model google/gemini-2.5-flash
  Ключ берётся из переменной POLZA_API_KEY, а если её нет - спрашивается скрытым
  вводом. Ключ не пишется ни в .env, ни в историю команд, ни в вывод. Итог
  показывает цену прогона в рублях: это и есть оценка цены одной проверки.

Пост, на который модель не ответила (таймаут, ошибка API, ответ не по схеме),
помечается ERR, и прогон идёт дальше: один сбой не обнуляет остальные ответы.

Код выхода 1, если хотя бы одна реклама прошла или не на все посты есть ответ:
такой прогон не годится для решения. Сколько новостей проходит - смотрим по
итогу, цель "больше, чем было", а не ноль ошибок.
"""
import argparse
import getpass
import json
import os
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from utils import ai_filter as af  # noqa: E402
from utils import llm_api  # noqa: E402

CASES = ROOT / "tests" / "data" / "ai_filter_cases.json"
KEY_ENV = "POLZA_API_KEY"
_ERROR_CHARS = 200


def load_cases() -> list:
    return json.loads(CASES.read_text(encoding="utf-8"))


def ollama_classify(prompt: str) -> llm_api.Reply:
    """Локальная модель бота, ровно тот вызов, что делает бот. Ответ проверяется
    по той же схеме, что у внешней модели: обе судятся одним правилом."""
    data = af._classify_sync(prompt, af.RESPONSE_SCHEMA_CITY)
    llm_api.check_schema(data, af.RESPONSE_SCHEMA_CITY)
    return llm_api.Reply(data=data)


def api_classifier(model: str, api_key: str):
    """Внешняя модель: тот же промпт и та же схема ответа, что у бота."""
    def classify(prompt: str) -> llm_api.Reply:
        return llm_api.complete_json(prompt, af.RESPONSE_SCHEMA_CITY, model=model, api_key=api_key)
    return classify


def describe(e: Exception) -> str:
    """Текст ошибки - только у известных типов (ответ API, сеть). Текст прочих
    исключений не печатается: в нём могут оказаться данные запроса, например ключ."""
    if isinstance(e, (llm_api.LlmApiError, OSError)):
        return f"{type(e).__name__}: {str(e)[:_ERROR_CHARS]}"
    return type(e).__name__


def valid_key(key: str) -> bool:
    """Ключ уходит в заголовок HTTP: только видимые ASCII-символы. Иначе (перенос
    строки или "…" при вставке) запрос упадёт с ошибкой, в тексте которой будет ключ."""
    return bool(key) and key.isascii() and key.isprintable() and " " not in key


def run(cases: list, classify, out=print) -> int:
    caught, passed, leaked, no_answer = 0, 0, [], []
    seconds, replies = [], []
    for case in cases:
        started = time.monotonic()
        try:
            reply = classify(af.city_prompt(case["text"], case["folder_id"]))
        except Exception as e:  # любой сбой одного поста не должен обрывать прогон
            no_answer.append(case["id"])
            out(f"ERR  #{case['id']} want={case['expected']:6s} "
                f"{time.monotonic() - started:4.1f}s  {case['note']}")
            out(f"       error: {describe(e)}")
            continue
        took = time.monotonic() - started
        seconds.append(took)
        replies.append(reply)
        is_ad = bool(reply.data.get("is_ad"))
        want_ad = case["expected"] == "ad"
        ok = is_ad == want_ad
        if want_ad:
            caught += ok
            if not ok:
                leaked.append(case["id"])
        else:
            passed += ok
        mark = "ok  " if ok else "MISS"
        got = "ad" if is_ad else "news"
        out(f"{mark} #{case['id']} want={case['expected']:6s} got={got:4s} {took:4.1f}s  {case['note']}")
        if not ok:
            out(f"       model: {reply.data.get('ad_reason') or ''}")

    ads = sum(c["expected"] == "ad" for c in cases)
    news = len(cases) - ads
    out("")
    out(f"ads caught: {caught}/{ads}   news passed: {passed}/{news}   no answer: {len(no_answer)}")
    if seconds:
        out(f"time per answer: avg {sum(seconds) / len(seconds):.1f}s, max {max(seconds):.1f}s")
    costs = [r.cost_rub for r in replies if r.cost_rub is not None]
    if costs:
        total = sum(costs)
        out(f"cost: {total:.2f} RUB for {len(costs)} answers, {total / len(costs):.4f} RUB per check")
        out("tokens: prompt {} completion {} reasoning {}".format(
            sum(r.prompt_tokens for r in replies), sum(r.completion_tokens for r in replies),
            sum(r.reasoning_tokens for r in replies)))
    if leaked:
        out(f"FAIL: ads leaked: {leaked}")
    if no_answer:
        out(f"FAIL: no answer for: {no_answer}")
    return 1 if leaked or no_answer else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run the real-post set through the AI filter (#53).")
    parser.add_argument("--model", help="external model id via API, e.g. google/gemini-2.5-flash; "
                                        "without it the bot's local ollama model is used")
    args = parser.parse_args(argv)
    cases = load_cases()
    if args.model:
        api_key = (os.environ.get(KEY_ENV) or getpass.getpass(f"{KEY_ENV} (input is hidden): ")).strip()
        if not valid_key(api_key):
            print(f"no valid API key: set {KEY_ENV} or type it when asked "
                  "(one line, no spaces, latin letters, digits and signs only)")
            return 2
        print(f"model={args.model} via=api cases={len(cases)}")
        classify = api_classifier(args.model, api_key)
    else:
        print(f"model={af.MODEL} via=ollama cases={len(cases)}")
        classify = ollama_classify
    return run(cases, classify)


if __name__ == "__main__":
    sys.exit(main())
