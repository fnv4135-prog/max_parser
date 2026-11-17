"""VK parser contracts and what the VK job does with each error (#17, #22).

Written in #17 to pin the behaviour before the parsing rewrites. #22 changed
two of the pinned points on purpose:
  - VK error 6 (too many requests per second) that does not go away after
    three tries is reported as 6, not as "network";
  - wall.get is no longer repeated on top of _api_call: a VK error costs one
    request, a network failure at most three.
#22 also added error 29 (daily quota of the method): the job stops the VK
cycle and pauses VK until the quota is expected back.

Only VK itself is replaced (a fake HTTP session answering per API method);
the parser, the job, the circuit breaker and the database are the real code.
"""
import asyncio
import sqlite3

import pytest


from database import db  # noqa: E402
from parsers import vk_parser  # noqa: E402
from parsers.vk_parser import VKParser  # noqa: E402

GROUP = {"id": 42, "name": "Новости города", "screen_name": "club42"}
WALL = {"count": 1, "items": [{"id": 7, "owner_id": -42, "date": 1759300000, "text": "Пожар на улице Ленина"}]}


def ok(response):
    return {"response": response}


def vk_error(code):
    return {"error": {"error_code": code, "error_msg": f"error {code}"}}


class Network(Exception):
    pass


class FakeVK:
    """aiohttp session stand-in. answers: method -> list of replies, used in
    order (the last one repeats); a reply is a VK JSON dict or an exception."""

    def __init__(self, **answers):
        self.answers = {m.replace("_", "."): list(r) for m, r in answers.items()}
        self.calls = []

    def get(self, url, params=None, timeout=None):
        method = url.rsplit("/", 1)[-1]
        self.calls.append(method)
        replies = self.answers[method]
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        return _Reply(reply)


class _Reply:
    def __init__(self, reply):
        self.reply = reply

    async def __aenter__(self):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self.reply


@pytest.fixture
def waits(monkeypatch):
    """No real sleeping; the pauses the parser asked for are recorded."""
    asked = []

    async def sleep(seconds):
        asked.append(seconds)

    monkeypatch.setattr(vk_parser.asyncio, "sleep", sleep)
    return asked


def parser_with(vk):
    parser = VKParser("token")
    parser.session = vk
    return parser


def run(coro):
    return asyncio.run(coro)


# --- one API call -------------------------------------------------------------------

def test_answer_is_returned_without_error():
    vk = FakeVK(groups_getById=[ok([GROUP])])
    assert run(parser_with(vk)._api_call("groups.getById", {})) == ([GROUP], None)


@pytest.mark.parametrize("code", [5, 15, 18, 29, 100])
def test_vk_error_code_is_passed_up_at_once(code, waits):
    vk = FakeVK(groups_getById=[vk_error(code)])
    assert run(parser_with(vk)._api_call("groups.getById", {})) == (None, code)
    assert vk.calls == ["groups.getById"] and waits == []


def test_too_many_requests_is_waited_out(waits):
    vk = FakeVK(groups_getById=[vk_error(6), ok([GROUP])])
    assert run(parser_with(vk)._api_call("groups.getById", {})) == ([GROUP], None)
    assert waits == [1.5]


def test_too_many_requests_that_persists_is_reported_as_itself(waits):
    vk = FakeVK(groups_getById=[vk_error(6)])
    assert run(parser_with(vk)._api_call("groups.getById", {})) == (None, 6)
    assert len(vk.calls) == 3 and waits == [1.5, 3.0]     # no pause after the last try


def test_network_failure_is_retried_then_reported(waits):
    vk = FakeVK(groups_getById=[Network("connection reset")])
    assert run(parser_with(vk)._api_call("groups.getById", {})) == (None, "network")
    assert len(vk.calls) == 3 and waits == [1, 1]


def test_network_failure_once_is_survived(waits):
    vk = FakeVK(groups_getById=[Network("timeout"), ok([GROUP])])
    assert run(parser_with(vk)._api_call("groups.getById", {})) == ([GROUP], None)


# --- a group's wall ----------------------------------------------------------------------

def test_wall_posts_are_returned():
    vk = FakeVK(groups_getById=[ok([GROUP])], wall_get=[ok(WALL)])
    posts, err = run(parser_with(vk).get_wall_posts("https://vk.com/club42"))
    assert err is None and [p.post_id for p in posts] == ["vk_-42_7"]
    assert posts[0].author == "Новости города"


def test_cleaner_knows_the_group():
    """bots-core v0.4.0: the group is the cleaner's source - its title as a
    signature line and a digest of its own wall posts are cut."""
    digest = "\n".join(f"Ранее мы писали про это вот тут: https://vk.ru/wall-42_{i}" for i in range(3))
    text = f"Пожар на улице Ленина потушили за час.\n\n{digest}\n\nНовости города"
    wall = {"count": 1, "items": [{"id": 7, "owner_id": -42, "date": 1759300000, "text": text}]}
    vk = FakeVK(groups_getById=[ok([GROUP])], wall_get=[ok(wall)])
    posts, _ = run(parser_with(vk).get_wall_posts("https://vk.com/club42"))
    assert posts[0].text == "Пожар на улице Ленина потушили за час."
    assert posts[0].text_raw == text


@pytest.mark.parametrize("code", [15, 100])
def test_unavailable_group_stops_before_reading_the_wall(code):
    vk = FakeVK(groups_getById=[vk_error(code)], wall_get=[ok(WALL)])
    assert run(parser_with(vk).get_wall_posts("club42")) == ([], code)
    assert vk.calls == ["groups.getById"]


@pytest.mark.parametrize("code", [15, 29, 100])
def test_wall_error_costs_one_request(waits, code):
    vk = FakeVK(groups_getById=[ok([GROUP])], wall_get=[vk_error(code)])
    assert run(parser_with(vk).get_wall_posts("club42")) == ([], code)
    assert vk.calls == ["groups.getById", "wall.get"] and waits == []


def test_wall_network_failure_makes_at_most_three_requests(waits):
    vk = FakeVK(groups_getById=[ok([GROUP])], wall_get=[Network("connection reset")])
    assert run(parser_with(vk).get_wall_posts("club42")) == ([], "network")
    assert vk.calls == ["groups.getById"] + ["wall.get"] * 3 and waits == [1, 1]


def test_wall_survives_one_network_failure(waits):
    vk = FakeVK(groups_getById=[ok([GROUP])], wall_get=[Network("timeout"), ok(WALL)])
    posts, err = run(parser_with(vk).get_wall_posts("club42"))
    assert err is None and len(posts) == 1


# --- what the VK job does with each result ------------------------------------------------

class FakeParser:
    result = ([], None)

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get_wall_posts(self, value, count=20):
        return FakeParser.result


@pytest.fixture
def vk_job(monkeypatch):
    import scheduler.jobs as jobs

    async def no_sleep(*_):
        return None

    monkeypatch.setenv("VK_TOKEN", "token")
    monkeypatch.setattr(jobs, "VKParser", FakeParser)
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    conn = sqlite3.connect(db.db_path)
    conn.execute("INSERT INTO sources (id, folder_id, type, value, name) VALUES (5, 1, 'vk', 'club42', 'club42')")
    conn.commit()
    conn.close()

    def run_with(result):
        FakeParser.result = result
        run(jobs.parse_vk_and_save())
        conn = sqlite3.connect(db.db_path)
        active = conn.execute("SELECT is_active FROM sources WHERE id = 5").fetchone()[0]
        conn.close()
        return active, db.get_circuit_breaker_state("vk")["consecutive_errors"]

    return run_with


@pytest.mark.parametrize("code", [15, 100])
def test_job_keeps_a_source_after_one_refusal(vk_job, code):
    """17.11: a refusal switches a source off only on its third day
    (tests/test_source_health.py); one refusal is not counted against VK."""
    assert vk_job(([], code)) == (1, 0)


def test_job_counts_flood_control_against_vk(vk_job):
    assert vk_job(([], 9)) == (1, 1)


def test_job_counts_network_failure_against_vk(vk_job):
    assert vk_job(([], "network")) == (1, 1)


def test_job_counts_too_many_requests_against_vk(vk_job):
    assert vk_job(([], 6)) == (1, 1)


def test_job_ignores_other_codes(vk_job):
    assert vk_job(([], 18)) == (1, 0)


def test_job_success_resets_the_vk_count(vk_job):
    vk_job(([], 9))
    assert vk_job(([], None)) == (1, 0)


# --- error 29: daily quota of the method ----------------------------------------------------

def test_quota_pause_ends_at_five_past_midnight_moscow():
    """00:05 по Москве = 21:05 UTC; всё время бота - UTC без tzinfo (#18)."""
    import scheduler.jobs as jobs
    from datetime import datetime

    assert jobs._vk_quota_resume_at(datetime(2026, 10, 3, 10, 0)) == datetime(2026, 10, 3, 21, 5)
    assert jobs._vk_quota_resume_at(datetime(2026, 10, 3, 21, 4)) == datetime(2026, 10, 3, 21, 5)
    assert jobs._vk_quota_resume_at(datetime(2026, 10, 3, 21, 5)) == datetime(2026, 10, 4, 21, 5)


def test_job_daily_quota_stops_the_cycle_and_pauses_vk(monkeypatch, caplog):
    import logging
    import scheduler.jobs as jobs
    from datetime import datetime

    asked = []

    class QuotaParser(FakeParser):
        async def get_wall_posts(self, value, count=20):
            asked.append(value)
            return [], 29

    async def no_sleep(*_):
        return None

    resume = datetime(2030, 1, 2, 3, 5)
    monkeypatch.setenv("VK_TOKEN", "token")
    monkeypatch.setattr(jobs, "VKParser", QuotaParser)
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(jobs, "_vk_quota_resume_at", lambda: resume)
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT INTO sources (id, folder_id, type, value, name) VALUES (?, 1, 'vk', ?, ?)",
                     [(5, "club42", "club42"), (6, "club43", "club43"), (7, "club44", "club44")])
    conn.commit()
    with caplog.at_level(logging.WARNING):
        run(jobs.parse_vk_and_save())
    active = [r[0] for r in conn.execute("SELECT is_active FROM sources ORDER BY id")]
    conn.close()
    assert len(asked) == 1                                   # the other two are not requested
    assert active == [1, 1, 1]                               # quota is not the source's fault
    state = db.get_circuit_breaker_state("vk")
    assert state["state"] == "open" and state["resume_at"].startswith("2030-01-02 03:05")
    assert "суточная квота исчерпана" in caplog.text and "не опрошено источников: 2" in caplog.text
    assert jobs.cb.is_open("vk")
