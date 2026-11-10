"""One rule for videos from VK and Telegram (#96, utils/video_rule.py).

07.10: admins saw Telegram posts published without the video their text was
about. Telegram dropped a video longer than 90 s or bigger than 50 MB and kept
the post (202 videos of 91-180 s on 06.10 alone), re-downloaded a broken video
every hour, and the media cleanup deleted the video of a post still in the plan.
VK since 03.10: up to 180 s, a post whose video did not attach is not taken.
Owner's decision 07.10: the same for both; if any video of a post fails, the
post is not taken; one switch VIDEO_FOLDERS.
"""
import asyncio
import json
import logging
import os
import time
import types

import pytest


from telethon.tl.types import DocumentAttributeVideo  # noqa: E402

from database import db  # noqa: E402
from parsers import tg_parser  # noqa: E402
from test_tg_cycle import FakeMax, FakeTelegram, Msg, _run_cycle, identity  # noqa: E402,F401  (identity: fixture)
from utils import video_rule  # noqa: E402

MB = 1024 * 1024


class VideoMsg(Msg):
    """A Telegram message with a video of `seconds` and `size` bytes; the
    download writes `written` bytes (by default the whole video; less = broken)."""

    def __init__(self, mid, seconds=60, size=200_000, written=None, photo=False, grouped_id=None, text=None):
        super().__init__(mid, photo=photo, grouped_id=grouped_id, text=text)
        self.video = types.SimpleNamespace(attributes=[DocumentAttributeVideo(duration=seconds, w=1, h=1)], size=size)
        self.media = self
        self.written = size if written is None else written


class VideoTelegram(FakeTelegram):
    def __init__(self, messages):
        super().__init__(messages)
        self.downloads = []

    async def download_media(self, media, file):
        if file.endswith(".jpg"):                 # a photo (the parser's temp .jpg): not a video download
            return await super().download_media(media, file)
        self.downloads.append(file)
        path = file + ".mp4"
        with open(path, "wb") as f:
            f.truncate(getattr(media, "written", 200_000))      # sparse: a 100 MB "video" costs no disk
        return path


def parser_with(messages, videos_on=True, tmp_path=None):
    parser = tg_parser.TelegramParser(1, "hash", "phone", bot=FakeMax(), video_path=str(tmp_path))
    parser.client = VideoTelegram(messages)
    parser.videos_on = videos_on
    return parser


def collect(parser):
    return asyncio.run(parser._collect_posts(object(), "Канал", "chan", 10))


def videos_of(post):
    return [m for m in post.media_urls if isinstance(m, dict) and m.get("type") == "video"]


# --- the switch ---------------------------------------------------------------------------

@pytest.mark.parametrize("value,folder,expected", [("*", 5, True), ("1,3", 3, True), ("1", 3, False), ("", 1, False)])
def test_one_switch_for_both_sources(monkeypatch, value, folder, expected):
    monkeypatch.setenv("VIDEO_FOLDERS", value)
    assert video_rule.enabled_for(folder) is expected


def test_old_switch_name_is_read_until_renamed(monkeypatch, caplog):
    monkeypatch.delenv("VIDEO_FOLDERS", raising=False)
    monkeypatch.setenv("VK_VIDEO_FOLDERS", "*")
    monkeypatch.setattr(video_rule, "_old_switch_warned", False)
    with caplog.at_level(logging.WARNING):
        assert video_rule.enabled_for(1) and video_rule.enabled_for(2)
    assert caplog.text.count("VK_VIDEO_FOLDERS is read because VIDEO_FOLDERS is not set") == 1   # once
    monkeypatch.setenv("VIDEO_FOLDERS", "")                     # the new name wins, even empty
    assert not video_rule.enabled_for(1)


# --- Telegram follows the rule ------------------------------------------------------------

def test_video_up_to_180_s_is_attached(tmp_path):
    """Up to 90 s before #96; 202 videos of 91-180 s were dropped on 06.10."""
    [post] = collect(parser_with([VideoMsg(1, seconds=170)], tmp_path=tmp_path))
    [video] = videos_of(post)
    assert os.path.getsize(video["path"]) == 200_000


@pytest.mark.parametrize("message,reason", [
    (dict(seconds=181), "long 181s"),
    (dict(size=101 * MB), "too_big 101MB"),
    (dict(written=1000), "incomplete 1000B"),
])
def test_post_whose_video_does_not_attach_is_not_taken(tmp_path, caplog, message, reason):
    parser = parser_with([VideoMsg(1, photo=True, **message)], tmp_path=tmp_path)
    with caplog.at_level(logging.INFO):
        assert collect(parser) == []
    assert f"[TG_VIDEO] tg_chan_1: {reason}, post dropped" in caplog.text
    assert parser.bot.uploads == 0                       # its photo was not uploaded to MAX for nothing
    assert parser.video_stats.dropped == 1
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".mp4")]   # no broken file left


def test_100_mb_video_is_attached(tmp_path):
    [post] = collect(parser_with([VideoMsg(1, size=100 * MB)], tmp_path=tmp_path))
    assert len(videos_of(post)) == 1


def test_dropped_post_is_downloaded_once_more_a_day_later_and_then_never(tmp_path):
    """tg_rstv01_32065: a broken download every hour on 07.10. Now: one more
    try a day later, then never (owner, 07.10; remembered in the database, #88)."""
    parser = parser_with([VideoMsg(1, written=1000)], tmp_path=tmp_path)
    assert collect(parser) == [] and len(parser.client.downloads) == 1
    assert collect(parser) == [] and len(parser.client.downloads) == 1     # next cycle: not again
    assert parser.intake.counts["rejected"] == 1 and parser.stats.known == 1
    _a_day_passed()
    collect(parser)
    assert len(parser.client.downloads) == 2                              # a day later: tried again
    _a_day_passed()
    collect(parser)
    assert len(parser.client.downloads) == 2                              # and never after that


def test_too_long_video_is_never_downloaded_again(tmp_path):
    parser = parser_with([VideoMsg(1, seconds=600)], tmp_path=tmp_path)
    collect(parser)
    _a_day_passed()
    assert collect(parser) == [] and parser.intake.counts["rejected"] == 1


def _a_day_passed():
    import sqlite3
    from database import Database
    conn = sqlite3.connect(Database().db_path)
    conn.execute("UPDATE rejected_posts SET rejected_at = datetime(rejected_at, '-25 hours')")
    conn.commit()
    conn.close()


def test_album_with_one_failed_video_is_not_taken(tmp_path):
    parser = parser_with([VideoMsg(1, grouped_id=7), VideoMsg(2, grouped_id=7, seconds=600)], tmp_path=tmp_path)
    assert collect(parser) == []


def test_album_keeps_all_its_videos_and_photos_fit_beside_them(tmp_path):
    messages = [VideoMsg(1, grouped_id=7), VideoMsg(2, grouped_id=7)] + [Msg(i, grouped_id=7) for i in range(3, 13)]
    parser = parser_with(messages, tmp_path=tmp_path)
    [post] = collect(parser)
    assert len(videos_of(post)) == 2                     # before #96: only the first video
    assert len(post.media_urls) == 10                    # 8 photos + 2 videos: MAX takes 10
    assert parser.bot.uploads == 8


def _cached(tmp_path, post_id, size):
    import hashlib
    path = tmp_path / (hashlib.md5(f"{post_id}_video_0".encode()).hexdigest()[:12] + ".mp4")
    path.write_bytes(b"\0" * size)
    return path


def test_complete_file_on_disk_is_reused(tmp_path):
    _cached(tmp_path, "tg_chan_1", 200_000)
    parser = parser_with([VideoMsg(1, size=200_000)], tmp_path=tmp_path)
    [post] = collect(parser)
    assert len(videos_of(post)) == 1 and parser.client.downloads == []


def test_partial_file_left_by_an_interrupted_download_is_downloaded_again(tmp_path):
    """Telethon writes to the final name; a crash leaves part of the video there.
    A day later it must not be taken as the finished video."""
    _cached(tmp_path, "tg_chan_1", 70_000)
    parser = parser_with([VideoMsg(1, size=200_000)], tmp_path=tmp_path)
    [post] = collect(parser)
    assert len(parser.client.downloads) == 1
    assert os.path.getsize(videos_of(post)[0]["path"]) == 200_000


def test_small_gif_is_a_whole_video_not_a_broken_one(tmp_path):
    """The size Telegram reports decides; the 50 KB floor is only for unknown sizes."""
    [post] = collect(parser_with([VideoMsg(1, size=20_000, written=20_000)], tmp_path=tmp_path))
    assert len(videos_of(post)) == 1


def test_download_shorter_than_telegrams_size_is_broken(tmp_path):
    parser = parser_with([VideoMsg(1, size=5 * MB, written=200_000)], tmp_path=tmp_path)
    assert collect(parser) == []


def test_video_sticker_is_not_the_posts_video(tmp_path):
    sticker = VideoMsg(1, seconds=600)
    sticker.sticker = object()
    parser = parser_with([sticker], tmp_path=tmp_path)
    [post] = collect(parser)
    assert videos_of(post) == [] and parser.client.downloads == []


def test_video_only_post_with_videos_off_is_not_an_empty_post(tmp_path):
    parser = parser_with([VideoMsg(1, text="")], videos_on=False, tmp_path=tmp_path)
    assert collect(parser) == []


def test_videos_off_for_the_folder_keeps_the_post_without_video(tmp_path):
    parser = parser_with([VideoMsg(1, seconds=600, photo=True)], videos_on=False, tmp_path=tmp_path)
    [post] = collect(parser)
    assert videos_of(post) == [] and parser.client.downloads == []
    assert parser.video_stats.reasons["disabled"] == 1


@pytest.mark.usefixtures("identity")
def test_cycle_switches_videos_per_folder_and_writes_a_line(monkeypatch, caplog):
    import test_tg_cycle
    monkeypatch.setattr(test_tg_cycle, "FakeTelegram", VideoTelegram)    # the cycle's Telegram can download videos
    long_video = VideoMsg(1, seconds=600, text="Пожар на складе, видео с места")
    monkeypatch.setenv("VIDEO_FOLDERS", "4")
    with caplog.at_level(logging.INFO):
        _run_cycle(monkeypatch, [long_video], folder_id=4)
    assert db.get_post_by_source_id("tg_chan_1") is None                  # videos on in folder 4: dropped
    assert "[TG_VIDEO] dropped=1 failed=0" in caplog.text and "long=1" in caplog.text


@pytest.mark.usefixtures("identity")
def test_cycle_with_videos_off_for_the_folder_takes_the_post(monkeypatch):
    import test_tg_cycle
    monkeypatch.setattr(test_tg_cycle, "FakeTelegram", VideoTelegram)
    monkeypatch.setenv("VIDEO_FOLDERS", "1")                              # on for folder 1 only
    _run_cycle(monkeypatch, [VideoMsg(1, seconds=600, text="Пожар на складе, видео с места")], folder_id=4)
    assert db.get_post_by_source_id("tg_chan_1") is not None              # taken without its video


# --- the cleanup keeps media that a post or a plan slot still uses ------------------------

def _old_file(folder, name):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    with open(path, "wb") as f:
        f.write(b"x")
    old = time.time() - 4 * 86400
    os.utime(path, (old, old))
    return path


def test_cleanup_keeps_media_in_use_and_removes_orphans(caplog):
    from datetime import datetime
    from config import MEDIA_PATH_TG, MEDIA_PATH_VK
    from scheduler import jobs
    planned = _old_file(MEDIA_PATH_TG, "6d84fc34f5d1.mp4")         # 07.10: deleted while in the plan
    pooled = _old_file(MEDIA_PATH_VK, "aa11.mp4")
    orphan = _old_file(MEDIA_PATH_TG, "orphan.mp4")
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="В пуле", url="u", author="a", folder_id=1,
                media_urls=[{"type": "video", "path": os.path.abspath(pooled)}])
    db.add_scheduled_post(post_id=None, channel_ids=["-501"], scheduled_at=datetime(2030, 1, 1), text="В плане",
                          folder_id=1, media_list=json.dumps([{"type": "video", "path": os.path.abspath(planned)}]))
    with caplog.at_level(logging.INFO):
        jobs.cleanup_old_posts()
    assert os.path.exists(planned) and os.path.exists(pooled)
    assert not os.path.exists(orphan)
    assert "Очистка медиа: удалено 1 файлов, оставлено нужных постам 2" in caplog.text


def test_referenced_files_read_every_media_form():
    db.add_post(post_id="tg_c_1", source="telegram", title="t", text="x", url="u", author="a", folder_id=1,
                media_urls=["https://vk.com/photo.jpg", "tok-123", {"type": "video", "path": "/m/v1.mp4"},
                            "/m/p1.jpg", {"type": "video", "id": "vk-id"}])
    names = db.referenced_media_files()
    assert {"v1.mp4", "p1.jpg"} <= names
    assert "photo.jpg" not in names                     # a URL is not a file of ours
