"""Stop words are counted per parse cycle (#53).

A post with a stop word never reaches the database, so without a count it is
invisible what each word cuts. Example: the word "опасность" also matched
"безопасность" and silently dropped posts about safety. Each parse cycle now
ends with one line: [STOP_WORDS] <source>: word=count; ...
"""
import asyncio
import logging
import sys
import types
from collections import Counter

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import db  # noqa: E402
from scheduler import jobs  # noqa: E402
from test_vk_video import _vk_source, parse_job  # noqa: E402,F401  (fixture, taken by name below)


def test_summary_line_lists_words_by_count():
    hits = Counter({"бпла": 1, "цены на бензин": 3})
    assert jobs._stop_words_line("VK", hits) == "[STOP_WORDS] VK: цены на бензин=3; бпла=1"


def test_vk_cycle_counts_the_post_cut_by_a_stop_word(request, monkeypatch, caplog):
    parse_job_module, _ = request.getfixturevalue("parse_job")
    monkeypatch.setenv("VK_VIDEO_FOLDERS", "")
    db.add_stop_word("пожар")
    _vk_source(1)
    with caplog.at_level(logging.INFO):
        asyncio.run(parse_job_module.parse_vk_and_save())
    assert db.get_post_by_source_id("vk_-1_10") is None          # "Пожар на улице Ленина" is cut
    assert "[STOP_WORDS] VK: пожар=1" in caplog.text


def test_no_summary_line_without_hits(request, monkeypatch, caplog):
    parse_job_module, _ = request.getfixturevalue("parse_job")
    monkeypatch.setenv("VK_VIDEO_FOLDERS", "")
    _vk_source(1)
    with caplog.at_level(logging.INFO):
        asyncio.run(parse_job_module.parse_vk_and_save())
    assert "[STOP_WORDS]" not in caplog.text
    assert db.get_post_by_source_id("vk_-1_10") is not None
