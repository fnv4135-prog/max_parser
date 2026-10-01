"""Preloaded photo tokens are switched off (02.10.2026).

Post 1800545 went to a channel with two grey boxes instead of its photos: the
preloaded tokens were a few hours old and MAX accepted the message without an
error, so the retry from the source never ran. Until the cause is found,
photos go to MAX as links again (as before #54) and the background pass
uploads only videos. Video tokens stay: they were proven in #35.
"""
import asyncio
import json
import sqlite3
import sys
import time
import types
from datetime import datetime

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import db  # noqa: E402
from fakes import FakeBot  # noqa: E402
from utils import media_items, media_preload, post_sender  # noqa: E402

URL = "https://sun9-11.vkuserphoto.ru/s/v1/ig2/a.jpg"


def test_photo_tokens_are_off_by_default():
    assert media_items.PHOTO_TOKENS is False


def test_preloaded_photo_goes_as_its_link_and_video_keeps_its_token(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    now = time.time()
    media = [{"type": "photo", "url": URL, "token": "grey", "token_at": now},
             {"type": "video", "path": str(video), "token": "vt", "token_at": now},
             "tg-photo-token"]
    bot = FakeBot()
    assert asyncio.run(post_sender.send_post(bot, -501, {"text": "Пост", "media_urls": media}))
    [call] = bot.sends_to(-501)
    assert [a["payload"] for a in call[3]] == [{"url": URL}, {"token": "vt"}, {"token": "tg-photo-token"}]


class CountingBot(FakeBot):
    def __init__(self):
        super().__init__()
        self.photos, self.videos = 0, 0

    async def upload_image_file(self, path):
        self.photos += 1
        return {"photos": {"x": {"token": "t"}}}

    async def upload_video(self, path):
        self.videos += 1
        return "vt"


def test_background_pass_uploads_videos_only(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    media = [URL, {"type": "video", "path": str(video)}]
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Новость", url="u", author="a",
                folder_id=1, media_urls=media)
    post_id = db.get_post_by_source_id("vk_-1_1")["id"]
    db.add_scheduled_post(post_id=post_id, channel_ids=["-501"], scheduled_at=datetime(2026, 10, 5, 9),
                          text="Новость", folder_id=1, media_list=json.dumps(media))
    bot = CountingBot()
    asyncio.run(media_preload.run_pass(bot, db, session_factory=lambda: _Session()))
    assert (bot.photos, bot.videos) == (0, 1)
    conn = sqlite3.connect(db.db_path)
    stored = json.loads(conn.execute("SELECT media_urls FROM posts WHERE id = ?", (post_id,)).fetchone()[0])
    conn.close()
    assert stored[0] == URL and stored[1]["token"] == "vt"


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, *args, **kwargs):
        raise AssertionError("photos must not be downloaded")


def test_post_with_only_photos_is_not_picked_by_the_pass():
    db.add_post(post_id="vk_-1_2", source="vk", title="t", text="Новость", url="u", author="a",
                folder_id=1, media_urls=[URL])
    post_id = db.get_post_by_source_id("vk_-1_2")["id"]
    db.add_scheduled_post(post_id=post_id, channel_ids=["-501"], scheduled_at=datetime(2026, 10, 5, 9),
                          text="Новость", folder_id=1, media_list=json.dumps([URL]))
    stats = asyncio.run(media_preload.run_pass(CountingBot(), db, session_factory=lambda: _Session()))
    assert not stats                   # nothing to do, nothing logged
