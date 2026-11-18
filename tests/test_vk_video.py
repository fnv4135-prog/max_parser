"""VK video through yt-dlp (#24).

The real yt-dlp and VK are not called here (no network in CI). The download
command is replaced by small Python one-liners, so the subprocess, timeout and
file handling are the real code.
"""
import asyncio
import os
import sys

import pytest


from bots_core.prints import Match  # noqa: E402
from database import Original, RepeatCheck  # noqa: E402
from parsers.vk_parser import VKParser, VKPost  # noqa: E402
from utils import video_rule, vk_video  # noqa: E402

VIDEO = {"owner_id": -80040324, "id": 456324085, "access_key": "k3y", "duration": 53}


def ref(**changes):
    return vk_video.video_ref({**VIDEO, **changes})


def fake_command(script):
    """yt-dlp stand-in: runs a Python snippet; OUT is the output template."""
    def command(url, output):
        return [sys.executable, "-c", script.replace("OUT", repr(output)).replace("URL", repr(url))]
    return command


WRITE_MP4 = "open(OUT.replace('%(ext)s', 'mp4'), 'wb').write(b'x' * 1000)"


def run(coro):
    return asyncio.run(coro)


# --- switch -------------------------------------------------------------------

@pytest.mark.parametrize("value,folder,expected", [
    ("", 1, False), (None, 1, False), ("1", 1, True), ("1", 3, False),
    (" 1, 3 ", 3, True), ("*", 25, True), ("abc", 1, False),
])
def test_switch(monkeypatch, value, folder, expected):
    if value is None:
        monkeypatch.delenv("VIDEO_FOLDERS", raising=False)
    else:
        monkeypatch.setenv("VIDEO_FOLDERS", value)
    assert vk_video.enabled_for(folder) is expected


# --- link for yt-dlp ------------------------------------------------------------

def test_video_link_carries_access_key():
    assert vk_video.page_url(ref()) == "https://vk.com/video-80040324_456324085?list=k3y"


def test_clip_link_and_no_key():
    assert vk_video.page_url(ref(type="short_video", access_key="")) == "https://vk.com/clip-80040324_456324085"


def test_attachment_without_ids_is_ignored():
    assert vk_video.video_ref({"duration": 10}) is None


# --- download --------------------------------------------------------------------

def test_download_ok_then_cached(tmp_path):
    path, reason = run(vk_video.download(ref(), "vk_-1_2", str(tmp_path), command=fake_command(WRITE_MP4)))
    assert reason == "ok" and path.endswith(".mp4") and os.path.getsize(path) == 1000
    boom = fake_command("raise SystemExit(1)")
    again, reason = run(vk_video.download(ref(), "vk_-1_2", str(tmp_path), command=boom))
    assert (again, reason) == (path, "cached")        # no second download


def test_hanging_ytdlp_is_killed_and_leaves_nothing(tmp_path):
    hang = fake_command("open(OUT.replace('%(ext)s', 'mp4.part'), 'w').write('x'); import time; time.sleep(30)")
    path, reason = run(vk_video.download(ref(), "vk_-1_3", str(tmp_path), command=hang, timeout=1))
    assert (path, reason) == (None, "timeout")
    assert os.listdir(tmp_path) == []


def test_error_text_is_reported(tmp_path):
    fail = fake_command("import sys; sys.stderr.write('ERROR: [vk] Access restricted\\n'); raise SystemExit(1)")
    path, reason = run(vk_video.download(ref(), "vk_-1_4", str(tmp_path), command=fail))
    assert path is None and reason == "error: ERROR: [vk] Access restricted"


def test_file_over_the_limit_is_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(vk_video, "MAX_MB", 0)
    path, reason = run(vk_video.download(ref(), "vk_-1_5", str(tmp_path), command=fake_command(WRITE_MP4)))
    assert (path, reason) == (None, "too_big")
    assert os.listdir(tmp_path) == []


def test_file_yt_dlp_skipped_as_too_big_is_too_big(tmp_path):
    """yt-dlp skips a file over --max-filesize without an error and without a
    file; only its stdout says why (#88: then the post is rejected for good)."""
    skip = fake_command("print('[download] File is larger than max-filesize (60000000 bytes > 52428800 bytes). Aborting.')")
    assert run(vk_video.download(ref(), "vk_-1_6", str(tmp_path), command=skip)) == (None, "too_big")


def test_no_file_for_an_unknown_reason_is_no_file(tmp_path):
    nothing = fake_command("print('[vk] something else')")
    assert run(vk_video.download(ref(), "vk_-1_7", str(tmp_path), command=nothing)) == (None, "no_file")


def test_real_yt_dlp_reports_the_size_skip(tmp_path):
    """The pinned yt-dlp, a real file over the limit on a local server: the
    line we look for is printed (it is not with --quiet)."""
    import threading
    from functools import partial
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
    site = tmp_path / "site"
    site.mkdir()
    (site / "clip.mp4").write_bytes(b"\0" * 3 * 1024 * 1024)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(site)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/clip.mp4"

    def command(_, output):
        cmd = vk_video.ytdlp_command(url, output)
        cmd[cmd.index("-f") + 1] = "best"                       # a plain file has no height
        cmd[cmd.index("--max-filesize") + 1] = "1M"
        return cmd
    try:
        result = run(vk_video.download(ref(), "vk_-1_8", str(tmp_path / "out"), command=command))
    finally:
        server.shutdown()
    assert result == (None, "too_big")


def test_command_passes_limits_and_link():
    cmd = vk_video.ytdlp_command("URL", "OUT")
    assert cmd[1:3] == ["-m", "yt_dlp"]
    assert cmd[cmd.index("-f") + 1] == vk_video.FORMAT
    assert cmd[cmd.index("--max-filesize") + 1] == "50M"
    assert cmd[-3:] == ["-o", "OUT", "URL"]


# --- attaching to a post -------------------------------------------------------

def post(video=None, text="Новость"):
    return VKPost(post_id="vk_-1_9", title="t", text=text, url="u", author="a", author_url="au",
                  published_at=None, image_url=None, media_urls=[], video=video)


class Downloader:
    def __init__(self, result=("/media/vk/x.mp4", "ok")):
        self.calls = 0
        self.result = result

    async def __call__(self, ref, post_id, dest_dir):
        self.calls += 1
        return self.result


def test_disabled_folder_downloads_nothing_and_keeps_the_post(monkeypatch):
    monkeypatch.setenv("VIDEO_FOLDERS", "1")
    p, dl, stats = post(ref()), Downloader(), video_rule.VideoStats()
    assert run(vk_video.attach(p, 3, "/media/vk", stats, downloader=dl)) is True
    assert dl.calls == 0 and p.media_urls == []
    assert stats.reasons["disabled"] == 1 and stats.dropped == 0


def test_enabled_folder_attaches_the_file(monkeypatch):
    monkeypatch.setenv("VIDEO_FOLDERS", "1")
    p, dl, stats = post(ref()), Downloader(), video_rule.VideoStats()
    assert run(vk_video.attach(p, 1, "/media/vk", stats, downloader=dl)) is True
    assert p.media_urls == [{"type": "video", "path": "/media/vk/x.mp4"}]
    assert p.image_url == "/media/vk/x.mp4"
    assert stats.line().startswith("[VK_VIDEO] dropped=0 failed=0 ")


def test_video_of_three_minutes_is_downloaded(monkeypatch):
    monkeypatch.setenv("VIDEO_FOLDERS", "*")
    p, dl = post(ref(duration=180)), Downloader()
    assert run(vk_video.attach(p, 1, "/media/vk", video_rule.VideoStats(), downloader=dl)) is True
    assert dl.calls == 1 and p.media_urls


def test_longer_video_drops_the_post_without_download(monkeypatch, caplog):
    monkeypatch.setenv("VIDEO_FOLDERS", "*")
    p, dl, stats = post(ref(duration=181)), Downloader(), video_rule.VideoStats()
    with caplog.at_level("INFO"):
        assert run(vk_video.attach(p, 1, "/media/vk", stats, downloader=dl)) is False
    assert dl.calls == 0 and stats.reasons["long"] == 1
    assert stats.line().startswith("[VK_VIDEO] dropped=1 failed=0 ")
    assert "vk_-1_9 https://vk.com/video-80040324_456324085: long 181s, post dropped" in caplog.text


def test_failed_download_drops_the_post(monkeypatch, caplog):
    monkeypatch.setenv("VIDEO_FOLDERS", "*")
    p, stats = post(ref()), video_rule.VideoStats()
    with caplog.at_level("WARNING"):
        assert run(vk_video.attach(p, 1, "/media/vk", stats, downloader=Downloader((None, "timeout")))) is False
    assert p.media_urls == []
    assert stats.line().startswith("[VK_VIDEO] dropped=1 failed=1 ") and "timeout=1" in stats.line()
    assert "vk_-1_9 https://vk.com/video-80040324_456324085: timeout, post dropped" in caplog.text


@pytest.mark.parametrize("duration,result,final", [(53, (None, "timeout"), 0), (181, None, 1)])
def test_dropped_post_is_remembered_in_the_database(monkeypatch, duration, result, final):
    """#88: a too long video - for good; a failed download - one more try a day later."""
    monkeypatch.setenv("VIDEO_FOLDERS", "*")
    run(vk_video.attach(post(ref(duration=duration)), 1, "/m", video_rule.VideoStats(), downloader=Downloader(result)))
    assert _sql("SELECT folder_id, final, attempts FROM rejected_posts WHERE source_key = 'vk_-1_9'") == [(1, final, 1)]
    from database import db
    assert db.post_seen("vk_-1_9", 1) == "rejected"


# --- the parser makes no video API calls -------------------------------------------

def test_parser_keeps_video_description_without_calling_vk(tmp_path):
    parser = VKParser("token", media_path=str(tmp_path))     # no session: any API call would crash
    item = {"owner_id": -1, "id": 9, "date": 0, "text": "",
            "attachments": [{"type": "video", "video": {**VIDEO, "type": "short_video"}}]}
    result = run(parser._item_to_post(item, "Группа", "group"))
    assert result is not None                        # a video-only post is kept for now
    assert result.video["clip"] is True and result.media_urls == []


# --- the parse job downloads each video once ------------------------------------------

class FakeParser:
    """Returns the same wall every cycle, as the real VK wall does."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get_wall_posts(self, value, count=20):
        return [post(ref(), text="Пожар на улице Ленина"),
                post(ref(), text="")], None       # the second one has only a video


def _vk_source(folder_id):
    import sqlite3
    from database import Database
    conn = sqlite3.connect(Database().db_path)
    conn.execute("INSERT INTO sources (folder_id, type, value, name) VALUES (?, 'vk', 'club1', 'club1')",
                 (folder_id,))
    conn.commit()
    conn.close()


@pytest.fixture
def parse_job(monkeypatch):
    import scheduler.jobs as jobs

    async def no_sleep(*_):
        return None

    posts = iter(["vk_-1_10", "vk_-1_11"] * 10)
    monkeypatch.setenv("VK_TOKEN", "token")
    monkeypatch.setattr(jobs, "VKParser", FakeParser)
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(jobs.cb, "is_open", lambda name: False)
    monkeypatch.setattr(jobs.db, "find_repeat", lambda *a, **k: RepeatCheck(None, 0))
    original = FakeParser.get_wall_posts

    async def distinct_ids(self, value, count=20):
        items, err = await original(self, value, count)
        for item in items:
            item.post_id = next(posts)
        return items, err

    monkeypatch.setattr(FakeParser, "get_wall_posts", distinct_ids)
    dl = Downloader()
    monkeypatch.setattr(vk_video, "download", dl)
    return jobs, dl


def test_each_video_is_downloaded_once_across_cycles(parse_job, monkeypatch):
    jobs, dl = parse_job
    monkeypatch.setenv("VIDEO_FOLDERS", "1")
    _vk_source(1)
    run(jobs.parse_vk_and_save())
    run(jobs.parse_vk_and_save())       # the same wall again
    assert dl.calls == 2                # two new posts in the first cycle, none in the second
    stored = jobs.db.get_post_by_source_id("vk_-1_11")
    assert stored is not None           # the video-only post was saved with its video


def test_video_only_post_is_dropped_when_video_is_off(parse_job, monkeypatch):
    jobs, dl = parse_job
    monkeypatch.setenv("VIDEO_FOLDERS", "")
    _vk_source(1)
    run(jobs.parse_vk_and_save())
    assert dl.calls == 0
    assert jobs.db.get_post_by_source_id("vk_-1_10") is not None   # text post kept, without video
    assert jobs.db.get_post_by_source_id("vk_-1_11") is None       # nothing to show without the video


def test_posts_whose_video_failed_are_not_saved_nor_retried_every_cycle(parse_job, monkeypatch):
    jobs, dl = parse_job
    dl.result = (None, "error: ERROR: [vk] Video only available to followers")
    monkeypatch.setenv("VIDEO_FOLDERS", "1")
    _vk_source(1)
    run(jobs.parse_vk_and_save())
    run(jobs.parse_vk_and_save())
    assert dl.calls == 2                # one try per post, no retry in the next cycle
    assert jobs.db.get_post_by_source_id("vk_-1_10") is None       # had text, still dropped
    assert jobs.db.get_post_by_source_id("vk_-1_11") is None


def test_text_post_with_a_long_video_is_not_saved(parse_job, monkeypatch):
    jobs, dl = parse_job
    monkeypatch.setenv("VIDEO_FOLDERS", "*")
    monkeypatch.setattr(video_rule, "MAX_SECONDS", 10)   # the test videos last 53 s
    _vk_source(1)
    run(jobs.parse_vk_and_save())
    assert dl.calls == 0
    assert jobs.db.get_post_by_source_id("vk_-1_10") is None


def test_failed_video_is_tried_once_more_a_day_later_and_then_never(parse_job, monkeypatch):
    """Owner, 07.10: "не скачалось - ... больше не пробуем" after the one retry."""
    jobs, dl = parse_job
    dl.result = (None, "timeout")
    monkeypatch.setenv("VIDEO_FOLDERS", "1")
    _vk_source(1)
    run(jobs.parse_vk_and_save())
    assert dl.calls == 2
    _a_day_passed()
    run(jobs.parse_vk_and_save())
    assert dl.calls == 4                 # the one retry
    assert _sql("SELECT DISTINCT final, attempts FROM rejected_posts") == [(1, 2)]
    _a_day_passed()
    run(jobs.parse_vk_and_save())
    assert dl.calls == 4                 # never again


def _a_day_passed():
    _sql("UPDATE rejected_posts SET rejected_at = datetime(rejected_at, '-25 hours')")


def _sql(query):
    import sqlite3
    from database import Database
    conn = sqlite3.connect(Database().db_path)
    rows = conn.execute(query).fetchall()
    conn.commit()
    conn.close()
    return rows


def test_repeats_are_counted_not_logged_one_by_one(parse_job, monkeypatch, caplog):
    """#14: the VK cycle counts repeats in its summary line instead of one
    [DEDUP] INFO line per repeat (tests/test_tg_cycle.py, the same for Telegram)."""
    import logging
    jobs, _ = parse_job
    monkeypatch.setenv("VIDEO_FOLDERS", "")
    monkeypatch.setattr(jobs.db, "find_repeat",
                        lambda folder_id, text: RepeatCheck(Match(Original(7, "x"), 1.0) if text.startswith("Пожар") else None, 0))
    _vk_source(1)
    with caplog.at_level(logging.INFO):
        run(jobs.parse_vk_and_save())
    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert not [line for line in lines if "[DEDUP]" in line]
    [summary] = [line for line in lines if line.startswith("VK готово.")]
    assert summary == "VK готово. добавлено=0 повторы=1 пустые=1"   # the video-only post: nothing to show


def test_a_post_the_write_refused_as_a_repeat_is_counted_as_a_repeat(parse_job, monkeypatch, caplog):
    """The Telegram collection wrote a retelling while this post's video was
    downloading: the write refuses it as a repeat (post prints, 18.11) - a
    repeat in the summary, not a failed write."""
    import logging
    jobs, _ = parse_job
    monkeypatch.setenv("VIDEO_FOLDERS", "")

    def refused(post, folder_id, checked_to=None):
        jobs.db.reject_post(post.post_id, folder_id, "duplicate")     # what add_post does with a repeat
        return False

    monkeypatch.setattr(jobs, "_add_post", refused)
    _vk_source(1)
    with caplog.at_level(logging.INFO):
        run(jobs.parse_vk_and_save())
    [summary] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("VK готово.")]
    assert summary == "VK готово. добавлено=0 повторы=1 пустые=1"
