"""VK parser contracts and what the VK job does with each error (#17).

These tests pin the current behaviour before the parsing rewrites (#22, #23).
Two of them pin behaviour that #22 is meant to change; they say so, and #22
updates them on purpose:
  - VK error 6 (too many requests per second) that does not go away after
    three tries is reported as "network";
  - wall.get is tried three times on any error, permanent ones included.

Only VK itself is replaced (a fake HTTP session answering per API method);
the parser, the job, the circuit breaker and the database are the real code.
"""
import asyncio
import sqlite3
import sys
import types

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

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


def test_too_many_requests_that_persists_is_reported_as_network(waits):
    """Current behaviour, #22 changes it: the real cause (error 6) is lost."""
    vk = FakeVK(groups_getById=[vk_error(6)])
    assert run(parser_with(vk)._api_call("groups.getById", {})) == (None, "network")
    assert waits == [1.5, 3.0, 4.5]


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


@pytest.mark.parametrize("code", [15, 100])
def test_unavailable_group_stops_before_reading_the_wall(code):
    vk = FakeVK(groups_getById=[vk_error(code)], wall_get=[ok(WALL)])
    assert run(parser_with(vk).get_wall_posts("club42")) == ([], code)
    assert vk.calls == ["groups.getById"]


def test_wall_error_is_tried_three_times_even_when_permanent(waits):
    """Current behaviour, #22 changes it: error 15 will not go away on retry."""
    vk = FakeVK(groups_getById=[ok([GROUP])], wall_get=[vk_error(15)])
    assert run(parser_with(vk).get_wall_posts("club42")) == ([], 15)
    assert vk.calls == ["groups.getById"] + ["wall.get"] * 3
    assert waits == [2.0, 2.0]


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
def test_job_switches_off_a_source_that_is_gone(vk_job, code):
    assert vk_job(([], code)) == (0, 0)


def test_job_counts_flood_control_against_vk(vk_job):
    assert vk_job(([], 9)) == (1, 1)


def test_job_counts_network_failure_against_vk(vk_job):
    assert vk_job(([], "network")) == (1, 1)


def test_job_ignores_other_codes(vk_job):
    """Current behaviour: e.g. error 29 (daily quota) is neither counted nor
    logged by the job; #22 adds it."""
    assert vk_job(([], 29)) == (1, 0)


def test_job_success_resets_the_vk_count(vk_job):
    vk_job(([], 9))
    assert vk_job(([], None)) == (1, 0)
