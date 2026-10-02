"""Photos uploaded to MAX in advance are switched per folder (#60).

PHOTO_PRELOAD_FOLDERS in .env, the same format as VK_VIDEO_FOLDERS: "1,3",
"*" or empty. The background pass makes photo tokens only for posts of those
folders. Empty is the emergency stop: no photo token is used at all, even one
already stored, and photos go to MAX as links (as after the hotfix #59).
Video tokens do not depend on the switch.

History: on 01.10 preloaded photos showed grey in the channels. The download
cut big files short and MAX accepted them without an error (fixed in
media_preload._download, see tests/test_photo_download.py).
"""
import asyncio
import json
import sqlite3
import sys
import time
import types
from datetime import datetime

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import db  # noqa: E402
from fakes import FakeBot  # noqa: E402
from utils import media_items, media_preload, post_sender  # noqa: E402

URL = "https://sun9-11.vkuserphoto.ru/s/v1/ig2/a.jpg"


@pytest.fixture
def switch(monkeypatch):
    def set_to(value):
        if value is None:
            monkeypatch.delenv(media_items.PHOTO_SWITCH, raising=False)
        else:
            monkeypatch.setenv(media_items.PHOTO_SWITCH, value)
    return set_to


class CountingBot(FakeBot):
    def __init__(self):
        super().__init__()
        self.photos, self.videos = 0, 0

    async def upload_image_file(self, path):
        self.photos += 1
        return {"photos": {"x": {"token": f"pt{self.photos}"}}}

    async def upload_video(self, path):
        self.videos += 1
        return "vt"


class _Response:
    status, headers, content_length = 200, {"Content-Type": "image/jpeg"}, 3

    async def read(self):
        return b"jpg"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _Session:
    def __init__(self, photos_allowed=True):
        self.photos_allowed = photos_allowed

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, *args, **kwargs):
        assert self.photos_allowed, "photos must not be downloaded"
        return _Response()


def _planned_post(source_id, media, folder_id=1):
    db.add_post(post_id=source_id, source="vk", title="t", text="Новость", url="u", author="a",
                folder_id=folder_id, media_urls=media)
    post_id = db.get_post_by_source_id(source_id)["id"]
    db.add_scheduled_post(post_id=post_id, channel_ids=["-501"], scheduled_at=datetime(2026, 10, 5, 9),
                          text="Новость", folder_id=folder_id, media_list=json.dumps(media))
    return post_id


def _stored(post_id):
    conn = sqlite3.connect(db.db_path)
    raw = conn.execute("SELECT media_urls FROM posts WHERE id = ?", (post_id,)).fetchone()[0]
    conn.close()
    return json.loads(raw)


def _video(tmp_path, name="v.mp4"):
    path = tmp_path / name
    path.write_bytes(b"x")
    return str(path)


def _send(media):
    bot = FakeBot()
    assert asyncio.run(post_sender.send_post(bot, -501, {"text": "Пост", "media_urls": media}))
    [call] = bot.sends_to(-501)
    return [a["payload"] for a in call[3]]


# --- emergency stop: switch empty ---------------------------------------------

@pytest.mark.parametrize("value", [None, "", " "])
def test_empty_switch_sends_stored_photo_token_as_its_link(switch, tmp_path, value):
    switch(value)
    now = time.time()
    media = [{"type": "photo", "url": URL, "token": "grey", "token_at": now},
             {"type": "video", "path": _video(tmp_path), "token": "vt", "token_at": now},
             "tg-photo-token"]
    assert _send(media) == [{"url": URL}, {"token": "vt"}, {"token": "tg-photo-token"}]


def test_empty_switch_preloads_videos_only(switch, tmp_path):
    switch(None)
    post_id = _planned_post("vk_-1_1", [URL, {"type": "video", "path": _video(tmp_path)}])
    bot = CountingBot()
    asyncio.run(media_preload.run_pass(bot, db, session_factory=lambda: _Session(photos_allowed=False)))
    assert (bot.photos, bot.videos) == (0, 1)
    stored = _stored(post_id)
    assert stored[0] == URL and stored[1]["token"] == "vt"


def test_empty_switch_leaves_a_photo_only_post_alone(switch):
    switch(None)
    _planned_post("vk_-1_2", [URL])
    stats = asyncio.run(media_preload.run_pass(CountingBot(), db,
                                               session_factory=lambda: _Session(photos_allowed=False)))
    assert not stats                   # nothing to do, nothing logged


# --- switched on for some folders ---------------------------------------------

def test_photos_are_preloaded_only_in_listed_folders(switch, tmp_path):
    switch("1")
    novgorod = _planned_post("vk_-1_3", [URL], folder_id=1)
    other = _planned_post("vk_-1_4", [URL, {"type": "video", "path": _video(tmp_path)}], folder_id=2)
    bot = CountingBot()
    asyncio.run(media_preload.run_pass(bot, db, session_factory=lambda: _Session()))
    assert (bot.photos, bot.videos) == (1, 1)
    assert _stored(novgorod)[0]["token"] == "pt1"
    assert _stored(other)[0] == URL                      # photo of folder 2 stays a link
    assert _stored(other)[1]["token"] == "vt"            # its video is preloaded as before


def test_stored_photo_token_is_sent_while_the_switch_is_on(switch):
    switch("1")
    media = [{"type": "photo", "url": URL, "token": "pt", "token_at": time.time()}]
    assert _send(media) == [{"token": "pt"}]


def test_star_switches_on_every_folder(switch):
    switch("*")
    post_id = _planned_post("vk_-1_5", [URL], folder_id=42)
    asyncio.run(media_preload.run_pass(CountingBot(), db, session_factory=lambda: _Session()))
    assert _stored(post_id)[0]["token"] == "pt1"
