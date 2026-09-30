"""Timing of the autopilot plan review (#48).

Every time a plan post is shown, one [REVIEW_TIMING] line says how long the
media upload, the message itself and the database took. These tests check the
numbers are measured per media type and that a rejected edit with media is
reported instead of silently showing the post without its media.
"""
import asyncio
import logging
import sys
import types
from datetime import datetime

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import handlers.autopilot as autopilot  # noqa: E402
from fakes import BOT_MESSAGE, FakeBot  # noqa: E402
from utils.post_sender import upload_all_timed  # noqa: E402


class SlowVideoBot(FakeBot):
    async def upload_video(self, path):
        await asyncio.sleep(0.2)
        return "video-token"


class NoMediaEditBot(SlowVideoBot):
    """MAX refusing an edit that carries media."""

    async def edit_message(self, message_id, text, attachments=None, format="html"):
        if any(a.get("type") != "inline_keyboard" for a in attachments or []):
            raise RuntimeError("edit with media is not allowed")
        return await super().edit_message(message_id, text, attachments, format)


def test_upload_is_measured_per_media_type(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    media = ["https://vk.com/photo1.jpg", "https://vk.com/photo2.jpg", {"type": "video", "path": str(video)}]
    attachments, timing = asyncio.run(upload_all_timed(SlowVideoBot(), media))
    assert len(attachments) == 3
    assert (timing["photos"], timing["videos"], timing["failed"]) == (2, 1, 0)
    assert timing["video_s"] >= 0.2 > timing["photo_s"]
    assert timing["total_s"] >= timing["video_s"]


def _plan_post_with_media(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    db = autopilot.db
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Пост плана", url="u", author="a",
                folder_id=1, media_urls=["https://vk.com/photo1.jpg", {"type": "video", "path": str(video)}])
    post = db.get_post_by_source_id("vk_-1_1")
    db.add_scheduled_post(post_id=post["id"], channel_ids=["-501"], scheduled_at=datetime(2026, 10, 5, 9, 0),
                          text="Пост плана", folder_id=1)


def test_review_logs_one_timing_line(tmp_path, caplog):
    _plan_post_with_media(tmp_path)
    caplog.set_level(logging.INFO)
    asyncio.run(autopilot._show_review(SlowVideoBot(), 1, 0, BOT_MESSAGE, "2026-10-05"))
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[REVIEW_TIMING]")]
    assert "folder=1 " in line and "photos=1 videos=1 failed=0" in line and "fallback=no" in line


def test_rejected_edit_with_media_is_reported(tmp_path, caplog):
    _plan_post_with_media(tmp_path)
    caplog.set_level(logging.INFO)
    bot = NoMediaEditBot()
    asyncio.run(autopilot._show_review(bot, 1, 0, BOT_MESSAGE, "2026-10-05"))
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[REVIEW_TIMING]")]
    assert "fallback=yes" in line
    assert bot.calls[-1][0] == "edit"          # the post is still shown, without media


def test_failed_upload_is_counted(tmp_path):
    media = ["https://vk.com/photo1.jpg", {"type": "video", "path": str(tmp_path / "gone.mp4")}]
    attachments, timing = asyncio.run(upload_all_timed(SlowVideoBot(), media))
    assert len(attachments) == 1
    assert (timing["videos"], timing["failed"]) == (1, 1)
