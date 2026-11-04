"""The set of real posts for the AI filter check is valid (#53).

The check itself runs on the server against the real model
(scripts/ai_filter_check.py); there is no model in CI. Here CI makes sure the
set stays usable: every case has a known answer, a folder with the filter and a prompt
that builds (a city's or the aggregator's), and both kinds of cases are present.
"""
import json
import pathlib
import sys

import pytest

from utils import ai_filter as af
from filter_fixtures import seed_settings, settings as S  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
CASES = json.loads((ROOT / "tests" / "data" / "ai_filter_cases.json").read_text(encoding="utf-8"))
CITY_FOLDERS = {f for f, st in seed_settings().items() if not st.is_aggregator}


def test_both_kinds_of_cases_are_present():
    kinds = [c["expected"] for c in CASES]
    assert kinds.count("ad") >= 3 and kinds.count("news") >= 3


def test_ids_are_unique():
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("case", CASES, ids=lambda c: str(c["id"]))
def test_case_is_complete_and_its_prompt_builds(case):
    assert case["expected"] in ("ad", "news")
    assert case["folder_id"] in set(seed_settings())
    assert case["note"].strip() and case["text"].strip()
    prompt, schema = af.ad_check(case["text"], S(case["folder_id"]))
    assert case["text"] in prompt
    if case["folder_id"] in CITY_FOLDERS:
        assert S(case["folder_id"]).city in prompt and schema is af.RESPONSE_SCHEMA_CITY
    else:
        assert schema is af.RESPONSE_SCHEMA_AGGREGATOR


def test_aggregator_cases_are_present():
    """ИЗБА has its own prompt: the set has ads posted there (15.10)."""
    assert sum(c["folder_id"] in {f for f, st in seed_settings().items() if st.is_aggregator} and c["expected"] == "ad" for c in CASES) >= 2


def test_check_script_reads_the_same_set():
    sys.path.insert(0, str(ROOT / "scripts"))
    import ai_filter_check
    assert ai_filter_check.load_cases() == CASES
