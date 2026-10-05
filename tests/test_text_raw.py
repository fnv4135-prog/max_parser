"""The raw text of a post is kept next to the cleaned one (#53).

To change the cleaner safely, the old and the new cleaner must run on the same
real posts. The database held only the cleaned text, so on 05.10 the check
of #76 had to compare cleaners on already cleaned text, and a second pass
showed damage that never happened. posts.text_raw keeps the text as the
source sent it; it lives as long as the post. news_parser does the same.
Telegram is checked in tests/test_tg_cycle.py; here VK and the database.
"""
import asyncio
import sys
import types

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import test_vk_video  # noqa: E402
from database import db  # noqa: E402
from parsers.vk_parser import VKParser, VKPost  # noqa: E402
from test_vk_video import _vk_source, parse_job  # noqa: E402,F401  (fixture, taken by name below)

RAW = "Открыли новый сквер на Ленина.\n\nПодпишитесь на наш канал"
CLEAN = "Открыли новый сквер на Ленина."


def test_vk_parser_keeps_the_raw_text(tmp_path):
    parser = VKParser("token", media_path=str(tmp_path))
    item = {"owner_id": -1, "id": 9, "date": 0, "text": RAW, "attachments": []}
    post = asyncio.run(parser._item_to_post(item, "Группа", "group"))
    assert (post.text, post.text_raw) == (CLEAN, RAW)


def test_vk_cycle_saves_the_raw_text(request, monkeypatch):
    async def wall(self, value, count=20):
        return [VKPost(post_id="vk_-1_9", title="t", text=CLEAN, url="u", author="a", author_url="au",
                       published_at=None, image_url=None, media_urls=[], text_raw=RAW)], None

    monkeypatch.setattr(test_vk_video.FakeParser, "get_wall_posts", wall)
    parse_job_module, _ = request.getfixturevalue("parse_job")
    monkeypatch.setenv("VK_VIDEO_FOLDERS", "")
    _vk_source(1)
    asyncio.run(parse_job_module.parse_vk_and_save())
    [post] = [p for p in db.get_posts(folder_id=1) if p["text"] == CLEAN]
    assert post["text_raw"] == RAW


def test_raw_text_is_optional():
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Новость", url="u", author="a", folder_id=1)
    assert db.get_post_by_source_id("vk_-1_1")["text_raw"] is None
