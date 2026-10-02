"""Downloading a photo before it is uploaded to MAX (#60).

On 01.10 preloaded photos showed grey in the channels. The download used
resp.content.read(n), which returns what has arrived so far, not the whole
body: small photos came whole, big ones were cut, and MAX accepted the cut
file without an error. The old fake server answered in one piece, so the
tests did not see it.

Here a real aiohttp server sends the photo the way the network does: in
pieces, with pauses, and sometimes breaks off. The client is the real aiohttp
client the bot uses.
"""
import asyncio
import logging
import sys
import types
from collections import Counter

import aiohttp
from aiohttp import web

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from fakes import FakeBot  # noqa: E402
from utils import media_preload  # noqa: E402

PHOTO = bytes(range(256)) * 3000          # 768 000 bytes, a typical VK photo size
PIECE = 16 * 1024


class UploadBot(FakeBot):
    """Keeps the bytes of every uploaded photo."""

    def __init__(self):
        super().__init__()
        self.uploaded = []

    async def upload_image_file(self, path):
        with open(path, "rb") as f:
            self.uploaded.append(f.read())
        return {"photos": {"x": {"token": "tok"}}}


async def _in_pieces(request):
    resp = web.StreamResponse(headers={"Content-Type": "image/jpeg", "Content-Length": str(len(PHOTO))})
    await resp.prepare(request)
    for start in range(0, len(PHOTO), PIECE):
        await resp.write(PHOTO[start:start + PIECE])
        await asyncio.sleep(0.005)
    return resp


async def _breaks_off(request):
    """Promises the whole photo, sends half and drops the connection."""
    resp = web.StreamResponse(headers={"Content-Type": "image/jpeg", "Content-Length": str(len(PHOTO))})
    await resp.prepare(request)
    await resp.write(PHOTO[:len(PHOTO) // 2])
    await asyncio.sleep(0.05)
    request.transport.close()
    return resp


async def _says_too_big(request):
    """Announces a size over the limit, then sends almost nothing and waits:
    a client that does not look at the size hangs here until its timeout."""
    resp = web.StreamResponse(headers={"Content-Type": "image/jpeg",
                                       "Content-Length": str(media_preload.PHOTO_MAX_BYTES + 1)})
    await resp.prepare(request)
    await resp.write(b"x")
    await asyncio.sleep(10)
    return resp


async def _too_big_without_size(request):
    """No Content-Length (chunked transfer): the size is known only at the end."""
    resp = web.StreamResponse(headers={"Content-Type": "image/jpeg"})
    resp.enable_chunked_encoding()
    await resp.prepare(request)
    await resp.write(b"x" * (media_preload.PHOTO_MAX_BYTES + 1))
    return resp


def _preload(path):
    """Runs the real preload of one photo from a local server. -> (bot, stats, media)"""
    async def go():
        app = web.Application()
        app.router.add_get("/in_pieces.jpg", _in_pieces)
        app.router.add_get("/breaks_off.jpg", _breaks_off)
        app.router.add_get("/says_too_big.jpg", _says_too_big)
        app.router.add_get("/too_big_without_size.jpg", _too_big_without_size)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}{path}"
        bot, stats = UploadBot(), Counter()
        try:
            async with aiohttp.ClientSession() as session:
                media = await media_preload.preload_media(bot, session, [url], stats)
        finally:
            await runner.cleanup()
        return bot, stats, media, url
    return asyncio.run(go())


def test_photo_sent_in_pieces_is_uploaded_whole(monkeypatch):
    monkeypatch.setenv("PHOTO_PRELOAD_FOLDERS", "*")
    bot, stats, media, url = _preload("/in_pieces.jpg")
    assert [len(b) for b in bot.uploaded] == [len(PHOTO)]
    assert bot.uploaded[0] == PHOTO
    assert stats["photo_ok"] == 1
    assert media[0]["url"] == url and media[0]["token"] == "tok"


def test_broken_off_photo_is_not_uploaded_and_stays_a_link(monkeypatch, caplog):
    monkeypatch.setenv("PHOTO_PRELOAD_FOLDERS", "*")
    with caplog.at_level(logging.WARNING):
        bot, stats, media, url = _preload("/breaks_off.jpg")
    assert bot.uploaded == []
    assert stats["photo_failed"] == 1
    assert media == [url]
    assert "ClientPayloadError" in caplog.text


def test_photo_over_the_limit_is_not_downloaded(monkeypatch, caplog):
    monkeypatch.setenv("PHOTO_PRELOAD_FOLDERS", "*")
    monkeypatch.setattr(media_preload, "DOWNLOAD_TIMEOUT", 3)
    with caplog.at_level(logging.WARNING):
        bot, stats, media, url = _preload("/says_too_big.jpg")
    assert bot.uploaded == [] and media == [url]
    assert "too big" in caplog.text            # refused by its size, not by the timeout


def test_photo_over_the_limit_without_a_size_is_refused(monkeypatch, caplog):
    monkeypatch.setenv("PHOTO_PRELOAD_FOLDERS", "*")
    monkeypatch.setattr(media_preload, "PHOTO_MAX_BYTES", 1000)
    with caplog.at_level(logging.WARNING):
        bot, stats, media, url = _preload("/too_big_without_size.jpg")
    assert bot.uploaded == [] and media == [url]
    assert "too big" in caplog.text
