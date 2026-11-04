"""Media uploaded to MAX in advance (#48).

Photos of VK posts went to MAX as links, and MAX downloaded them while the
admin waited (3.5 s for a VK post with 5-9 photos). Now a background pass
uploads the media of plan and replacement-pool posts ahead of time and keeps
the tokens next to their sources; tokens older than 24 hours are not used,
and a send that MAX refuses is repeated once from the sources.

No network here: photo downloads go through a fake HTTP session and uploads
through FakeBot. How a real download behaves (body in pieces, broken
connection) is checked against a real aiohttp server in
tests/test_photo_download.py.
"""
import asyncio
import json
import logging
import sqlite3
import sys
import time
import types
from datetime import datetime

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import db  # noqa: E402
from fakes import ADMIN, BOT_MESSAGE, CHAT, FakeBot  # noqa: E402
from max_api import MaxAPIError  # noqa: E402
from utils import media_items, media_preload, post_sender  # noqa: E402

DAY = media_items.TOKEN_TTL
URL1, URL2 = "https://sun9-1.userapi.com/a.jpg", "https://sun9-1.userapi.com/b.jpg"


def run(coro):
    return asyncio.run(coro)


# --- fakes --------------------------------------------------------------------

class UploadBot(FakeBot):
    """Uploads succeed and are counted; the token says what was uploaded."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.photo_uploads = []
        self.video_uploads = []
        self.on_upload = None

    async def upload_image_file(self, path):
        with open(path, "rb") as f:
            body = f.read().decode()
        self.photo_uploads.append(body)
        if self.on_upload:
            self.on_upload()
        return {"photos": {"x1": {"token": f"tok-{body}"}}}

    async def upload_video(self, path):
        self.video_uploads.append(path)
        return f"vtok-{len(self.video_uploads)}"


class Response:
    """Answers whole, as aiohttp's ClientResponse.read() does."""

    def __init__(self, status, kind, body):
        self.status, self.headers = status, {"Content-Type": kind}
        self.content_length = len(body)
        self._body = body

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class Web:
    """aiohttp.ClientSession stand-in. A photo's body is its file name, so the
    upload token shows which photo it came from."""

    def __init__(self, broken=()):
        self.broken = set(broken)
        self.requests = []

    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, timeout=None):
        self.requests.append(url)
        if url in self.broken:
            return Response(404, "text/html", b"")
        if url.endswith(".html"):
            return Response(200, "text/html", b"<html>")
        return Response(200, "image/jpeg; charset=binary", url.rsplit("/", 1)[-1].encode())


# --- database helpers -----------------------------------------------------------

def _sql(query, args=()):
    conn = sqlite3.connect(db.db_path)
    conn.execute(query, args)
    conn.commit()
    conn.close()


@pytest.fixture(autouse=True)
def photo_tokens_on(monkeypatch):
    """These tests check the preload machinery with photo tokens switched on
    for every folder. The switch itself: tests/test_photo_switch.py."""
    monkeypatch.setenv(media_items.PHOTO_SWITCH, "*")


def _autopilot(folder_id=1):
    _sql("INSERT INTO autopilot_settings (folder_id, is_enabled) VALUES (?, 1)", (folder_id,))


def _post(source_id, media, approved=True, rejected=False, posted=False, folder_id=1):
    db.add_post(post_id=source_id, source="vk", title="t", text=f"Новость {source_id} — подробности о том, что произошло сегодня в городе", url="u",
                author="a", folder_id=folder_id, media_urls=media)
    post = db.get_post_by_source_id(source_id)
    _sql("UPDATE posts SET ai_model = ?, ai_reject_reason = ?, is_posted = ? WHERE id = ?",
         ("model" if approved else None, "реклама" if rejected else None, int(posted), post["id"]))
    return post["id"]


def _slot(post_id, media, is_ad=0, hour=9):
    return db.add_scheduled_post(post_id=post_id, channel_ids=["-501"], scheduled_at=datetime(2026, 10, 5, hour),
                                 text="Пост", image_url=URL1, folder_id=1, is_ad=is_ad,
                                 media_list=json.dumps(media))


def _media(post_id):
    return json.loads(db.get_post_by_id(post_id)["media_urls"])


def _slot_media(slot_id):
    return json.loads(db.get_scheduled_by_id(slot_id)["media_list"])


def _pass(bot, web=None):
    return run(media_preload.run_pass(bot, db, session_factory=web or Web()))


@pytest.fixture
def video(tmp_path):
    path = tmp_path / "v.mp4"
    path.write_bytes(b"x")
    return str(path)


# --- the token rule -------------------------------------------------------------

def test_token_rule():
    now = time.time()
    fresh = {"type": "photo", "url": URL1, "token": "t", "token_at": now - DAY + 60}
    stale = {**fresh, "token_at": now - DAY - 60}
    assert media_items.usable_token(URL1, now) is None and media_items.needs_upload(URL1, now)
    assert media_items.usable_token(fresh, now) == "t" and not media_items.needs_upload(fresh, now)
    assert media_items.usable_token(stale, now) is None and media_items.needs_upload(stale, now)
    assert media_items.usable_token({"type": "photo", "url": URL1, "token": "t"}, now) is None  # no time
    # tokens without a source cannot be replaced, so they never expire
    assert media_items.usable_token("tg-photo-token", now) == "tg-photo-token"
    assert media_items.usable_token({"type": "video", "token": "v"}, now) == "v"
    assert media_items.usable_token({"type": "video", "id": "v"}, now) == "v"    # editor, before #48
    assert not media_items.needs_upload("tg-photo-token", now)


def test_new_token_keeps_the_source(video):
    photo = media_items.with_token(URL1, "t", 100.0)
    assert photo == {"type": "photo", "url": URL1, "token": "t", "token_at": 100.0}
    assert media_items.with_token(photo, "t2", 200.0)["url"] == URL1
    assert media_items.with_token({"type": "video", "path": video}, "v", 100.0) == \
        {"type": "video", "path": video, "token": "v", "token_at": 100.0}


# --- background pass ---------------------------------------------------------------

def test_plan_post_media_get_tokens_in_post_and_slot(video):
    media = [URL1, URL2, {"type": "video", "path": video}]
    post_id = _post("vk_-1_1", media)
    slot_id = _slot(post_id, media)
    bot = UploadBot()

    stats = _pass(bot)

    expected = [{"type": "photo", "url": URL1, "token": "tok-a.jpg"},
                {"type": "photo", "url": URL2, "token": "tok-b.jpg"},
                {"type": "video", "path": video, "token": "vtok-1"}]
    for stored in (_media(post_id), _slot_media(slot_id)):
        assert [{k: v for k, v in m.items() if k != "token_at"} for m in stored] == expected
        assert all(time.time() - m["token_at"] < 60 for m in stored)
    assert db.get_post_by_id(post_id)["image_url"] == URL1     # cleanup and plan protection rely on it
    assert (stats["posts"], stats["photo_ok"], stats["video_ok"]) == (1, 2, 1)


def test_preloaded_post_is_left_alone_until_the_tokens_age(video):
    post_id = _post("vk_-1_1", [URL1, {"type": "video", "path": video}])
    _slot(post_id, [URL1])
    bot = UploadBot()
    _pass(bot)
    _pass(bot)
    assert (len(bot.photo_uploads), len(bot.video_uploads)) == (1, 1)

    aged = [{**m, "token_at": m["token_at"] - DAY - 1} for m in _media(post_id)]
    _sql("UPDATE posts SET media_urls = ? WHERE id = ?", (json.dumps(aged), post_id))
    _pass(bot)
    assert (len(bot.photo_uploads), len(bot.video_uploads)) == (2, 2)
    assert all(m["url" if m["type"] == "photo" else "path"] for m in _media(post_id))


def test_failed_photo_keeps_its_link_and_waits_an_hour():
    post_id = _post("vk_-1_1", [URL1, URL2])
    _slot(post_id, [URL1, URL2])
    bot, web = UploadBot(), Web(broken={URL2})

    stats = _pass(bot, web)
    assert _media(post_id)[1] == URL2 and _media(post_id)[0]["token"] == "tok-a.jpg"
    assert (stats["photo_ok"], stats["photo_failed"]) == (1, 1)

    _pass(bot, web)
    assert web.requests.count(URL2) == 1            # not retried every pass

    media_preload._failed_at[post_id] -= media_preload.RETRY_AFTER_SECONDS + 1
    _pass(bot, web)
    assert web.requests.count(URL2) == 2


def test_page_instead_of_a_photo_is_not_uploaded(caplog):
    page = "https://vk.com/away.html"
    post_id = _post("vk_-1_1", [page])
    _slot(post_id, [page])
    bot = UploadBot()
    caplog.set_level(logging.WARNING)
    stats = _pass(bot)
    assert bot.photo_uploads == [] and stats["photo_failed"] == 1 and _media(post_id) == [page]
    assert any(r.getMessage().endswith(": not an image: text/html") for r in caplog.records)


def test_admin_edit_during_upload_wins():
    post_id = _post("vk_-1_1", [URL1])
    slot_id = _slot(post_id, [URL1])
    bot = UploadBot()
    bot.on_upload = lambda: _sql("UPDATE posts SET media_urls = ? WHERE id = ?",
                                 (json.dumps(["admin-photo-token"]), post_id))
    stats = _pass(bot)
    assert _media(post_id) == ["admin-photo-token"]
    assert _slot_media(slot_id) == [URL1]
    assert stats["conflicts"] == 1 and stats["posts"] == 0


def test_slot_with_its_own_media_is_not_touched():
    post_id = _post("vk_-1_1", [URL1])
    _slot(post_id, [URL1])
    edited = _slot(post_id, ["edited-in-plan"], hour=10)
    _pass(UploadBot())
    assert _media(post_id)[0]["token"] == "tok-a.jpg"
    assert _slot_media(edited) == ["edited-in-plan"]


def test_which_posts_are_preloaded():
    _autopilot(1)
    _sql("INSERT INTO folders (id, name) VALUES (2, 'Без автопилота')")
    pool = _post("vk_-1_1", [URL1])
    late = _post("vk_-1_2", [URL1])
    early = _post("vk_-1_3", [URL1], approved=False)        # in the plan: AI verdict does not matter
    _slot(late, [URL1], hour=12)
    _slot(early, [URL1], hour=8)
    _post("vk_-1_4", [URL1], rejected=True)
    _post("vk_-1_5", [URL1], posted=True)
    _post("vk_-1_6", [URL1], approved=False)                 # not checked by AI yet
    _post("vk_-1_7", [URL1], folder_id=2)                    # city without autopilot
    _post("vk_-1_8", [])                                     # nothing to upload
    ad = _post("vk_-1_9", [URL1], approved=False)
    _slot(ad, [URL1], is_ad=1)

    assert [p["id"] for p in db.get_posts_for_preload()] == [early, late, pool]


def test_pass_takes_a_limited_number_of_posts(monkeypatch):
    monkeypatch.setattr(media_preload, "POSTS_PER_PASS", 2)
    for i in range(3):
        _slot(_post(f"vk_-1_{i}", [f"https://x/{i}.jpg"]), [f"https://x/{i}.jpg"], hour=9 + i)
    bot = UploadBot()
    _pass(bot)
    assert bot.photo_uploads == ["0.jpg", "1.jpg"]             # plan order
    _pass(bot)
    assert bot.photo_uploads == ["0.jpg", "1.jpg", "2.jpg"]


def test_one_log_line_per_pass(caplog):
    _slot(_post("vk_-1_1", [URL1]), [URL1])
    caplog.set_level(logging.INFO)
    _pass(UploadBot())
    _pass(UploadBot())                                         # nothing left to do: silent
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[MEDIA_PRELOAD] posts")]
    assert lines == [lines[0]] and "posts=1 photo_ok=1 photo_failed=0" in lines[0]


# --- sending ------------------------------------------------------------------------

class RefusingBot(UploadBot):
    """MAX refusing messages that carry the given tokens."""

    def __init__(self, refused):
        super().__init__()
        self.refused = set(refused)
        self.attempts = 0

    async def send_message(self, chat_id, text, attachments=None, **kwargs):
        self.attempts += 1
        tokens = {a["payload"].get("token") for a in attachments or [] if "payload" in a}
        if tokens & self.refused:
            raise MaxAPIError("attachment.invalid", "token expired", 400)
        return await super().send_message(chat_id, text, attachments, **kwargs)

    async def edit_message(self, message_id, text, attachments=None):
        self.attempts += 1
        tokens = {a["payload"].get("token") for a in attachments or [] if "payload" in a}
        if tokens & self.refused:
            raise MaxAPIError("attachment.invalid", "token expired", 400)
        return await super().edit_message(message_id, text, attachments)


def _sent_payloads(bot):
    [call] = bot.sends_to(-501)
    return [a["payload"] for a in call[3]]


def test_fresh_tokens_are_sent_without_uploading(video):
    now = time.time()
    media = [{"type": "photo", "url": URL1, "token": "p", "token_at": now},
             {"type": "video", "path": video, "token": "v", "token_at": now}]
    bot = UploadBot()
    assert run(post_sender.send_post(bot, -501, {"text": "Пост", "media_urls": media}))
    assert _sent_payloads(bot) == [{"token": "p"}, {"token": "v"}]
    assert bot.video_uploads == []


def test_refused_token_is_replaced_from_the_source(video, caplog):
    now = time.time()
    media = [{"type": "photo", "url": URL1, "token": "dead", "token_at": now - 3600},
             {"type": "video", "path": video, "token": "v", "token_at": now}]
    bot = RefusingBot({"dead"})
    caplog.set_level(logging.WARNING)
    assert run(post_sender.send_post(bot, -501, {"text": "Пост", "media_urls": media}))
    assert _sent_payloads(bot) == [{"url": URL1}, {"token": "vtok-1"}]
    assert bot.attempts == 2
    [line] = [r.getMessage() for r in caplog.records if "[MEDIA_TOKEN_EXPIRED]" in r.getMessage()]
    assert "tokens=2 oldest=1.0h" in line


def test_refusal_without_expiring_tokens_is_not_repeated(caplog):
    bot = RefusingBot({"tg-token"})
    caplog.set_level(logging.WARNING)
    assert not run(post_sender.send_post(bot, -501, {"text": "Пост", "media_urls": ["tg-token"]}))
    assert bot.attempts == 1
    errors = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[SEND] Ошибка")]
    assert errors == ["[SEND] Ошибка отправки в -501: [400] attachment.invalid: token expired"]     # MAX's own error


def test_video_cache_follows_the_same_day_rule(video):
    bot = UploadBot()
    run(post_sender.upload_all_timed(bot, [{"type": "video", "path": video}]))
    run(post_sender.upload_all_timed(bot, [{"type": "video", "path": video}]))
    assert len(bot.video_uploads) == 1
    token, at = post_sender._video_token_cache[video]
    post_sender._video_token_cache[video] = (token, at - DAY - 1)
    run(post_sender.upload_all_timed(bot, [{"type": "video", "path": video}]))
    assert len(bot.video_uploads) == 2


def test_review_shows_preloaded_media_and_logs_it(video, caplog):
    import handlers.autopilot as autopilot
    now = time.time()
    media = [{"type": "photo", "url": URL1, "token": "p", "token_at": now}, URL2]
    post_id = _post("vk_-1_1", media)
    db.add_scheduled_post(post_id=post_id, channel_ids=["-501"], scheduled_at=datetime(2026, 10, 5, 9),
                          text="Пост плана", folder_id=1)
    caplog.set_level(logging.INFO)
    bot = UploadBot()
    run(autopilot._show_review(bot, 1, 0, BOT_MESSAGE, "2026-10-05"))
    edit = bot.calls[-1]
    assert [a["payload"] for a in edit[3][:2]] == [{"token": "p"}, {"url": URL2}]
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[REVIEW_TIMING]")]
    assert "preloaded=1 retried=no" in line


def _stale_photo_post():
    media = [{"type": "photo", "url": URL1, "token": "dead", "token_at": time.time() - 3600}]
    return db.get_post_by_id(_post("vk_-1_1", media))


def _media_payloads(call):
    return [a["payload"] for a in call[3] if a["type"] != "inline_keyboard"]


def test_urgent_screen_repeats_a_refused_token_from_the_source():
    from handlers.urgent import ALL, _render_card
    bot = RefusingBot({"dead"})
    post = _stale_photo_post()
    db.set_urgent_mode([1], "manual")
    assert db.queue_urgent(post["id"], "пожар")
    run(_render_card(bot, CHAT, ADMIN, db.get_urgent(post["id"]), ALL, msg_mid=BOT_MESSAGE))
    assert bot.attempts == 2 and _media_payloads(bot.calls[-1]) == [{"url": URL1}]


def test_post_preview_repeats_a_refused_token_from_the_source():
    from handlers import posts
    from max_api import MaxDispatcher
    post = _stale_photo_post()
    bot = RefusingBot({"dead"})
    dp = MaxDispatcher(bot)
    posts.register(dp)
    run(dp._dispatch({
        "update_type": "message_callback",
        "callback": {"callback_id": "cb", "payload": f"post|{post['id']}", "user": {"user_id": ADMIN}},
        "message": {"recipient": {"chat_id": CHAT}, "body": {"mid": BOT_MESSAGE}},
    }))
    [shown] = bot.sends_to(CHAT)
    assert bot.attempts == 2 and _media_payloads(shown) == [{"url": URL1}]


@pytest.mark.parametrize("new_message", [False, True])
def test_review_repeats_a_refused_token_from_the_source(caplog, new_message):
    import handlers.autopilot as autopilot
    post = _stale_photo_post()
    db.add_scheduled_post(post_id=post["id"], channel_ids=["-501"], scheduled_at=datetime(2026, 10, 5, 9),
                          text="Пост плана", folder_id=1)
    bot = RefusingBot({"dead"})
    caplog.set_level(logging.INFO)
    if new_message:
        run(autopilot._show_review(bot, 1, 0, None, "2026-10-05", chat_id=CHAT))
    else:
        run(autopilot._show_review(bot, 1, 0, BOT_MESSAGE, "2026-10-05"))
    assert bot.attempts == 2 and _media_payloads(bot.calls[-1]) == [{"url": URL1}]
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[REVIEW_TIMING]")]
    assert "retried=yes" in line and "fallback=no" in line


# --- video replaced in the post editor -----------------------------------------------

def test_video_from_the_editor_reaches_the_channel():
    """Before #48 the editor stored {"type": "video", "id"} and sending looked
    only for a file path, so the video was dropped."""
    from handlers import post_edit
    from max_api import MaxDispatcher
    from state import user_current_post, user_pending_media

    bot = UploadBot()
    dp = MaxDispatcher(bot)
    post_edit.register(dp)
    user_current_post[ADMIN] = {"id": 7, "text": "Пост", "media_urls": "[]"}
    user_pending_media[ADMIN] = [{"type": "image", "token": "ph"}, {"type": "video", "token": "vd"}]
    run(dp._dispatch({
        "update_type": "message_callback",
        "callback": {"callback_id": "cb", "payload": "done_replace_media|7", "user": {"user_id": ADMIN}},
        "message": {"recipient": {"chat_id": CHAT}, "body": {"mid": BOT_MESSAGE}},
    }))

    post = user_current_post[ADMIN]
    assert run(post_sender.send_post(bot, -501, post))
    assert _sent_payloads(bot) == [{"token": "ph"}, {"token": "vd"}]
    assert [a["type"] for a in bot.sends_to(-501)[0][3]] == ["image", "video"]


def test_editor_video_saved_before_the_fix_is_sent_too():
    bot = UploadBot()
    assert run(post_sender.send_post(bot, -501, {"text": "Пост", "media_urls": [{"type": "video", "id": "old"}]}))
    assert bot.sends_to(-501)[0][3] == [{"type": "video", "payload": {"token": "old"}}]


# --- an urgent post's media: all of it in MAX before an admin sees it (#81) ------------------

def test_upload_all_puts_every_item_in_max_whatever_the_photo_switch(tmp_path):
    """The photo switch decides whether a token is sent, not whether MAX can
    take the photo: an urgent post is shown only with all its media in MAX."""
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"v")
    fresh = {"type": "photo", "url": URL2, "token": "kept", "token_at": time.time()}
    media = [URL1, fresh, "tg-token", {"type": "video", "path": str(clip)}]
    bot, web = UploadBot(), Web()
    new_media, failures = run(media_preload.upload_all(bot, media, session_factory=web))
    assert failures == [] and web.requests == [URL1]                 # the fresh token and the TG token stay
    assert [m.get("token") if isinstance(m, dict) else m for m in new_media] == [
        "tok-a.jpg", "kept", "tg-token", "vtok-1"]


def test_upload_all_names_what_did_not_get_in():
    media = [URL1, {"type": "video", "path": "/gone.mp4"}, {"type": "photo"}, URL2]
    new_media, failures = run(media_preload.upload_all(UploadBot(), media, session_factory=Web(broken={URL1})))
    assert failures == [f"photo {URL1}: http 404", "video /gone.mp4: file is gone", "no source"]
    assert new_media[0] == URL1 and new_media[3]["token"] == "tok-b.jpg"     # the rest is still uploaded


def test_upload_all_turns_a_refused_upload_into_a_reason():
    class Busy(UploadBot):
        async def upload_image_file(self, path):
            raise MaxAPIError("json_decode", "Server is busy", 500)
    _, failures = run(media_preload.upload_all(Busy(), [URL1], session_factory=Web()))
    assert failures == [f"photo {URL1}: MaxAPIError: [500] json_decode: Server is busy"]


def test_an_old_token_is_not_in_max():
    old = {"type": "photo", "url": URL1, "token": "t", "token_at": time.time() - DAY - 1}
    assert not media_items.in_max(old) and media_items.in_max({**old, "token_at": time.time()})
    assert media_items.in_max("tg-token") and not media_items.in_max(URL1)


def test_upload_all_outside_the_photo_switch_checks_photos_but_keeps_no_token(tmp_path):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"v")
    bot = UploadBot()
    new_media, failures = run(media_preload.upload_all(bot, [URL1, {"type": "video", "path": str(clip)}],
                                                       keep_photo_tokens=False, session_factory=Web()))
    assert failures == [] and bot.photo_uploads == ["a.jpg"]          # MAX took the photo
    assert new_media[0] == URL1 and new_media[1]["token"] == "vtok-1"  # only the video keeps its token
