"""Прогон набора реальных постов через ИИ-фильтр на сервере (#53).

Зачем. Промпт правится словами, и одно изменение может починить один случай и
сломать другой. Набор tests/data/ai_filter_cases.json - реальные посты из
каналов с правильным ответом: новости, которые модель раньше ошибочно считала
рекламой, и настоящая реклама (в том числе нативная), которая должна
по-прежнему отсекаться. Каждое изменение промпта или модели проверяется этим
прогоном: до правки и после.

Что проверяется. Только вердикт по рекламе: промпт тот же, что у бота
(ai_filter.ad_check), но регион здесь не смотрим, иначе реклама, отклонённая
за чужой регион, засчиталась бы как пойманная. Два прохода (15.10):
- "город" - каждый городской пост своим промптом;
- "ИЗБА" - промпт агрегатора (папки без региона): посты ИЗБЫ из набора и все
  городские тоже - реклама и новость не зависят от канала, а у ИЗБЫ своих
  размеченных постов пока мало.
Определение рекламы у обоих промптов общее (ai_filter.AD_DEFINITION).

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

Настройки городов (регион, название для модели) - из базы бота, только
чтение (#26): прогон проверяет те же промпты, что бот сейчас. database.py не
импортируется - импорт запускает миграции на живой базе (как у daily_check.py).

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
import sqlite3
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from utils import ai_filter as af  # noqa: E402
from utils import llm_api  # noqa: E402
from database_read import read_ai_settings  # noqa: E402

CASES = ROOT / "tests" / "data" / "ai_filter_cases.json"
DB_PATH = ROOT / "data" / "news.db"
KEY_ENV = "POLZA_API_KEY"
_ERROR_CHARS = 200


def load_cases() -> list:
    return json.loads(CASES.read_text(encoding="utf-8"))


def ollama_classify(prompt: str, schema: dict) -> llm_api.Reply:
    """Локальная модель бота, ровно тот вызов, что делает бот. Ответ проверяется
    по той же схеме, что у внешней модели: обе судятся одним правилом."""
    data = af._classify_sync(prompt, schema)
    llm_api.check_schema(data, schema)
    return llm_api.Reply(data=data)


def api_classifier(model: str, api_key: str):
    """Внешняя модель: тот же промпт и та же схема ответа, что у бота."""
    def classify(prompt: str, schema: dict) -> llm_api.Reply:
        return llm_api.complete_json(prompt, schema, model=model, api_key=api_key)
    return classify


def load_settings(db_path) -> dict | None:
    """{папка: FilterSettings} включённых городов из базы бота, только чтение,
    тем же читателем, что у бота (database_read.read_ai_settings).
    None - в базе ещё нет таблиц настроек: бот не перезапускался после #26."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return read_ai_settings(conn)
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return None
        raise
    finally:
        conn.close()


def passes(cases: list, settings: dict) -> list:
    """[(название прохода, [(пост, настройки, чьим промптом проверять)])]. Пост
    папки, у которой фильтр выключен, в «город» не идёт."""
    aggregators = sorted(f for f, s in settings.items() if s.is_aggregator)
    city = [(c, settings[c["folder_id"]]) for c in cases
            if c["folder_id"] in settings and not settings[c["folder_id"]].is_aggregator]
    aggregator = [(c, settings[aggregators[0]]) for c in cases] if aggregators else []
    return [("город", city), ("ИЗБА", aggregator)]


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


def run_pass(checks: list, classify, out) -> tuple:
    """Один проход: (утекла реклама, нет ответа, ответы)."""
    caught, passed, leaked, no_answer = 0, 0, [], []
    seconds, replies = [], []
    for case, settings in checks:
        prompt, schema = af.ad_check(case["text"], settings)
        started = time.monotonic()
        try:
            reply = classify(prompt, schema)
        except Exception as e:  # любой сбой одного поста не должен обрывать прогон
            no_answer.append(case["id"])
            out(f"ERR  #{case['id']} want={case['expected']:6s} "
                f"{time.monotonic() - started:4.1f}s  {case['note']}")
            out(f"       error: {describe(e)}")
            continue
        took = time.monotonic() - started
        seconds.append(took)
        replies.append(reply)
        is_ad = af.answer_is_ad(reply.data, settings)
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
            out(f"       model: {reply.data.get('ad_reason') or reply.data.get('reason') or ''}")

    ads = sum(c["expected"] == "ad" for c, _ in checks)
    news = len(checks) - ads
    out(f"ads caught: {caught}/{ads}   news passed: {passed}/{news}   no answer: {len(no_answer)}")
    if seconds:
        out(f"time per answer: avg {sum(seconds) / len(seconds):.1f}s, max {max(seconds):.1f}s")
    return leaked, no_answer, replies


def run(cases: list, classify, settings: dict, out=print) -> int:
    leaked, no_answer, replies = [], [], []
    for name, checks in passes(cases, settings):
        out(f"== {name}: {len(checks)}")
        p_leaked, p_none, p_replies = run_pass(checks, classify, out)
        out("")
        leaked += [f"{name} {i}" for i in p_leaked]
        no_answer += [f"{name} {i}" for i in p_none]
        replies += p_replies
    costs = [r.cost_rub for r in replies if r.cost_rub is not None]
    if costs:
        total = sum(costs)
        out(f"cost: {total:.2f} RUB for {len(costs)} answers, {total / len(costs):.4f} RUB per answer")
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
    if not DB_PATH.exists():
        print(f"нет базы бота {DB_PATH}: настройки городов берутся оттуда")
        return 2
    settings = load_settings(DB_PATH)
    if settings is None:
        print(f"в базе {DB_PATH} нет настроек ИИ-фильтра: бот ещё не перезапускался с ними (#26)")
        return 2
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
    return run(cases, classify, settings)


if __name__ == "__main__":
    sys.exit(main())
