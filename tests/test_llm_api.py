"""The external model client (utils/llm_api.py, #53) against a real HTTP server.

A small http.server in a thread plays the provider, so the real urllib code
runs: the request the provider sees, the answer it sends back, HTTP errors and
a timeout. Only the provider is fake.
"""
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from utils import ai_filter as af
from utils import llm_api

SCHEMA = af.RESPONSE_SCHEMA_CITY
VERDICT = {"ad_reason": "news", "is_ad": False, "region_reason": "own city", "is_wrong_region": False}


class Provider:
    """What the fake provider answers next and what it received."""

    def __init__(self):
        self.status = 200
        self.body = None            # dict or raw bytes
        self.delay = 0.0
        self.requests = []

    def ok(self, content, usage=None):
        self.status = 200
        self.body = {"choices": [{"message": {"role": "assistant", "content": content}}],
                     "usage": usage or {}}


@pytest.fixture
def provider():
    state = Provider()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            state.requests.append({"path": self.path, "headers": dict(self.headers),
                                   "json": json.loads(self.rfile.read(length))})
            time.sleep(state.delay)
            raw = state.body if isinstance(state.body, bytes) else json.dumps(state.body).encode()
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    state.base_url = f"http://127.0.0.1:{server.server_port}/api/v1"
    yield state
    server.shutdown()
    server.server_close()


def call(provider, timeout=5):
    return llm_api.complete_json("the prompt", SCHEMA, model="google/gemini-2.5-flash",
                                 api_key="sk-test-123", base_url=provider.base_url, timeout=timeout)


def test_request_is_chat_completions_with_the_schema_and_no_reasoning(provider):
    provider.ok(json.dumps(VERDICT))
    call(provider)
    req = provider.requests[0]
    assert req["path"] == "/api/v1/chat/completions"
    assert req["headers"]["Authorization"] == "Bearer sk-test-123"
    body = req["json"]
    assert body["model"] == "google/gemini-2.5-flash"
    assert body["messages"] == [{"role": "user", "content": "the prompt"}]
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == SCHEMA
    assert body["temperature"] == 0
    assert body["reasoning"] == {"enabled": False}


def test_answer_and_usage_are_read(provider):
    provider.ok(json.dumps(VERDICT), usage={
        "prompt_tokens": 1200, "completion_tokens": 90, "cost_rub": 0.0431,
        "completion_tokens_details": {"reasoning_tokens": 7}})
    reply = call(provider)
    assert reply.data == VERDICT
    assert reply.cost_rub == pytest.approx(0.0431)
    assert (reply.prompt_tokens, reply.completion_tokens, reply.reasoning_tokens) == (1200, 90, 7)


def test_usage_may_be_missing(provider):
    provider.ok(json.dumps(VERDICT), usage=None)
    reply = call(provider)
    assert reply.cost_rub is None and reply.prompt_tokens == 0


def test_answer_that_is_not_json_is_an_error(provider):
    provider.ok("Это новость, не реклама.")
    with pytest.raises(llm_api.LlmApiError, match="not JSON"):
        call(provider)


@pytest.mark.parametrize("broken", [
    {k: v for k, v in VERDICT.items() if k != "is_ad"},      # field missing
    {**VERDICT, "is_ad": "false"},                            # a string, not a boolean
    {**VERDICT, "ad_reason": True},                           # a boolean, not a string
])
def test_answer_not_matching_the_schema_is_an_error(provider, broken):
    provider.ok(json.dumps(broken))
    with pytest.raises(llm_api.LlmApiError):
        call(provider)


def test_answer_that_is_a_list_is_an_error(provider):
    provider.ok(json.dumps([VERDICT]))
    with pytest.raises(llm_api.LlmApiError, match="not a JSON object"):
        call(provider)


def test_http_error_shows_status_and_the_provider_text(provider):
    provider.status, provider.body = 402, {"error": {"message": "Insufficient balance"}}
    with pytest.raises(llm_api.LlmApiError, match="HTTP 402.*Insufficient balance"):
        call(provider)


def test_response_without_choices_is_an_error(provider):
    provider.body = {"usage": {}}
    with pytest.raises(llm_api.LlmApiError, match="no choices"):
        call(provider)


def test_response_body_that_is_not_json_is_an_error(provider):
    provider.body = b"<html>Bad gateway</html>"
    with pytest.raises(llm_api.LlmApiError, match="response is not JSON"):
        call(provider)


def test_timeout_is_an_error(provider):
    provider.ok(json.dumps(VERDICT))
    provider.delay = 1.0
    with pytest.raises(llm_api.LlmApiError, match="no answer"):
        call(provider, timeout=0.2)


def test_unreachable_provider_is_an_error():
    with pytest.raises(llm_api.LlmApiError, match="no answer"):
        llm_api.complete_json("p", SCHEMA, model="m", api_key="k",
                              base_url="http://127.0.0.1:9/api/v1", timeout=2)


def test_empty_reason_breaks_min_length(provider):
    provider.ok(json.dumps({**VERDICT, "ad_reason": ""}))
    with pytest.raises(llm_api.LlmApiError, match="shorter than 1"):
        call(provider)


def test_cost_that_is_not_a_number_does_not_spoil_a_good_answer(provider):
    provider.ok(json.dumps(VERDICT), usage={"cost_rub": "n/a", "prompt_tokens": "?"})
    reply = call(provider)
    assert reply.data == VERDICT
    assert reply.cost_rub is None and reply.prompt_tokens == 0


@pytest.fixture
def raw_server():
    """A provider that breaks HTTP: `reply` is sent as is, then the socket closes."""
    state = {"reply": b""}
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                conn.recv(65536)
                conn.sendall(state["reply"])

    threading.Thread(target=serve, daemon=True).start()
    state["base_url"] = f"http://127.0.0.1:{listener.getsockname()[1]}/api/v1"
    yield state
    listener.close()


def raw_call(state):
    return llm_api.complete_json("p", SCHEMA, model="m", api_key="k", base_url=state["base_url"], timeout=5)


def test_connection_closed_without_an_answer_is_an_error(raw_server):
    raw_server["reply"] = b""
    with pytest.raises(llm_api.LlmApiError, match="no answer"):
        raw_call(raw_server)


def test_body_shorter_than_promised_is_an_error(raw_server):
    raw_server["reply"] = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                           b"Content-Length: 500\r\n\r\n{\"choices\": [")
    with pytest.raises(llm_api.LlmApiError, match="no answer"):
        raw_call(raw_server)


def test_error_body_that_cannot_be_read_is_still_an_http_error(raw_server):
    raw_server["reply"] = (b"HTTP/1.1 500 Internal Server Error\r\nContent-Type: text/plain\r\n"
                           b"Content-Length: 100\r\n\r\nshort")
    with pytest.raises(llm_api.LlmApiError, match=r"HTTP 500: \(no body\)"):
        raw_call(raw_server)


@pytest.mark.parametrize("status", [401, 403])
def test_access_denied_text_is_not_shown(provider, status):
    provider.status, provider.body = status, {"error": {"message": "invalid key sk-test-123"}}
    with pytest.raises(llm_api.LlmApiError) as err:
        call(provider)
    assert f"HTTP {status}" in str(err.value) and "sk-test-123" not in str(err.value)


@pytest.mark.parametrize("value", ["nan", "inf", float("inf")])
def test_token_count_that_is_not_finite_does_not_spoil_a_good_answer(provider, value):
    provider.ok(json.dumps(VERDICT), usage={"prompt_tokens": value, "cost_rub": value})
    reply = call(provider)
    assert reply.prompt_tokens == 0 and reply.cost_rub is None


def test_response_body_that_is_not_utf8_is_an_error(provider):
    provider.body = b"\xff\xfe\x00broken"
    with pytest.raises(llm_api.LlmApiError, match="response is not JSON"):
        call(provider)
