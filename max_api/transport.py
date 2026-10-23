"""HTTP to MAX: one session, the rate limit, answers turned into results or errors.

- Every request goes through the limiter: MAX allows 30 requests a second.
- 429 (too many requests): wait as MAX says and try again, a few times.
- /messages: an uploaded video is processed by MAX after the upload; a message
  that uses it too early is refused with "attachment.not.ready". Waiting and
  resending the same message is what works (#95; the community SDK
  love-apples/maxapi does the same).
"""
import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional

import aiohttp

from max_api.errors import MaxAPIError, MaxNetworkError

log = logging.getLogger("max_api")

BASE_URL = "https://platform-api2.max.ru"
RATE_LIMIT_RETRIES = 3
NOT_READY_WAITS = (2, 4, 8, 16)          # seconds between tries: 5 tries, up to 30 s
UPLOAD_TIMEOUT = 300                     # a video of 100 MB on a slow day


class RateLimiter:
    """At most `rps` requests in any second."""

    def __init__(self, rps: int = 28):   # a little under MAX's 30
        self._rps = rps
        self._lock = asyncio.Lock()
        self._calls: List[float] = []

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            self._calls = [t for t in self._calls if now - t < 1.0]
            if len(self._calls) >= self._rps:
                await asyncio.sleep(1.0 - (now - self._calls[0]) + 0.01)
            self._calls.append(time.monotonic())


def _result(status: int, raw: str) -> Dict:
    try:
        result = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        raise MaxAPIError("json_decode", raw, status) from None
    if status not in (200, 201):
        raise MaxAPIError(result.get("code", "unknown"), result.get("message", raw), status)
    return result


class Transport:
    def __init__(self, token: str, rps: int = 28, base_url: str = BASE_URL):
        if not token:
            raise ValueError("MAX_TOKEN не задан")
        self._token = token
        self._base_url = base_url
        self._session: Optional[aiohttp.ClientSession] = None
        self._limiter = RateLimiter(rps)

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"Authorization": self._token, "Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=60),
            )

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def request(self, method: str, path: str, params: Optional[Dict] = None,
                      json_body: Optional[Dict] = None, timeout: Optional[float] = None) -> Dict:
        """A call to the MAX API; the parsed answer or MaxAPIError/MaxNetworkError.
        timeout - this request's own limit in seconds instead of the session's 60."""
        # Only a request with its own limit passes `timeout`: aiohttp takes an
        # explicit None as "no limit at all", not as "the session's" (review 23.10).
        own_limit = {"timeout": aiohttp.ClientTimeout(total=timeout)} if timeout else {}
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            await self._limiter.acquire()
            try:
                async with self._session.request(method, self._base_url + path, params=params,
                                                 json=json_body, **own_limit) as resp:
                    raw = await resp.text()
                    if resp.status == 429 and attempt < RATE_LIMIT_RETRIES:
                        retry_after = float(resp.headers.get("Retry-After", "1"))
                        log.warning(f"[MAX] Rate limit, ждём {retry_after}s")
                        await asyncio.sleep(retry_after)
                        continue
                    return _result(resp.status, raw)
            except aiohttp.ClientError as e:
                raise MaxNetworkError(str(e)) from e
        raise AssertionError("unreachable")

    async def message_request(self, method: str, params: Dict, body: Dict,
                              timeout: Optional[float] = None) -> Dict:
        """POST/PUT /messages, waiting while MAX processes the attachments."""
        waited = 0
        for attempt, pause in enumerate((*NOT_READY_WAITS, None), start=1):
            try:
                result = await self.request(method, "/messages", params=params, json_body=body, timeout=timeout)
            except MaxAPIError as e:
                if e.code != "attachment.not.ready":
                    raise
                if pause is None:
                    log.error(f"[MAX_NOT_READY] gave up: tries={attempt} waited={waited}s {method} {params}")
                    raise
                await asyncio.sleep(pause)
                waited += pause
                continue
            if attempt > 1:
                log.warning(f"[MAX_NOT_READY] sent after tries={attempt} waited={waited}s {method} {params}")
            return result
        raise AssertionError("unreachable")

    async def upload(self, url: str, data: bytes, filename: str, content_type: str) -> str:
        """A file to MAX's upload server (a URL from POST /uploads); the raw
        answer. That server is not the API: no Authorization, a field named
        `data`, and what it answers depends on the file type (the caller reads it)."""
        form = aiohttp.FormData()
        form.add_field("data", data, filename=filename, content_type=content_type)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=UPLOAD_TIMEOUT)) as session:
                async with session.post(url, data=form) as resp:
                    raw = await resp.text()
                    if resp.status not in (200, 201):
                        raise MaxAPIError("upload_error", raw[:300], resp.status)
                    return raw
        except aiohttp.ClientError as e:
            raise MaxNetworkError(str(e)) from e


def query(**params: Any) -> Dict:
    """Query parameters without the ones that are None."""
    return {k: v for k, v in params.items() if v is not None}
