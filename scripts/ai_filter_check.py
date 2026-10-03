"""Прогон набора реальных постов через ИИ-фильтр на сервере (#53).

Зачем. Промпт правится словами, и одно изменение может починить один случай и
сломать другой. Набор tests/data/ai_filter_cases.json - реальные посты из
каналов с правильным ответом: новости, которые модель раньше ошибочно считала
рекламой, и настоящая реклама (в том числе нативная), которая должна
по-прежнему отсекаться. Каждое изменение промпта проверяется этим прогоном:
до правки и после.

Что проверяется. Только вердикт по рекламе (is_ad): промпт и модель те же,
что у бота (ai_filter.city_prompt, ai_filter._classify_sync), но регион здесь
не смотрим, иначе реклама, отклонённая за чужой регион, засчиталась бы как
пойманная.

Модель есть только на сервере, в CI этот прогон не идёт. Запуск:
    cd /root/bots/max_parser && venv/bin/python scripts/ai_filter_check.py
Модель общая с работающим ботом: 14 постов идут 2-4 минуты, бот в это время
проверяет свои посты чуть медленнее.

Код выхода 1, если хотя бы одна реклама прошла: это недопустимо при любой
правке. Сколько новостей проходит - смотрим глазами по итогу, цель "больше,
чем было", а не ноль ошибок.
"""
import json
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from utils import ai_filter as af  # noqa: E402

CASES = ROOT / "tests" / "data" / "ai_filter_cases.json"


def load_cases() -> list:
    return json.loads(CASES.read_text(encoding="utf-8"))


def check(case: dict) -> tuple:
    """(is_ad, причина модели, секунды)."""
    started = time.monotonic()
    raw = af._classify_sync(af.city_prompt(case["text"], case["folder_id"]), af.RESPONSE_SCHEMA_CITY)
    return bool(raw.get("is_ad")), raw.get("ad_reason") or "", time.monotonic() - started


def main() -> int:
    cases = load_cases()
    print(f"model={af.MODEL} cases={len(cases)}")
    caught, passed, leaked = 0, 0, []
    for case in cases:
        is_ad, reason, seconds = check(case)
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
        print(f"{mark} #{case['id']} want={case['expected']:6s} got={got:4s} {seconds:4.1f}s  {case['note']}")
        if not ok:
            print(f"       model: {reason}")
    ads = sum(c["expected"] == "ad" for c in cases)
    news = len(cases) - ads
    print(f"\nads caught: {caught}/{ads}   news passed: {passed}/{news}")
    if leaked:
        print(f"FAIL: ads leaked: {leaked}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
