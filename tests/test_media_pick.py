"""«Ред. медиа» (#81, срочные 1.1, decisions of 05-06.11): the admin picks
which of a post's media go to the channel - for an urgent post, a plan slot
(/today and the autopilot) and a post from /posts. One screen
(handlers/media_pick.py): numbers in the post's order, a check mark saved at
once, "Выбрать все", "Снять все", "К посту" shows the post with what was
picked. The pick is the numbers of the full media list (None - all), so
"Выбрать все" always gives back the original; the post itself is not changed.
None picked - the post goes as text only.
"""
import asyncio
import json
import sqlite3
import sys
import types
from datetime import datetime, timedelta

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
import scheduler.jobs as jobs  # noqa: E402
from database import ORIGIN_ADMIN, db  # noqa: E402
from fakes import ADMIN, Admin, FakeBot, labels, payloads, set_msk_now  # noqa: E402
from scheduler import delivery  # noqa: E402
from utils import clock, media_items  # noqa: E402

TOKENS = ["tok1", "tok2", "tok3"]          # photos already in MAX: sent as they are
LONG = "Перекрыли мост на Ленина с утра и до вечера, объезд по соседним улицам"


def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def last(bot):
    text, buttons = bot.last_screen()
    return str(text), buttons


def tokens_of(call):
    """Photo tokens among a send's attachments, in order."""
    return [a["payload"].get("token") for a in call[3] or [] if a["type"] == "image"]


def _post(key="vk_-1_1", media=TOKENS, text=LONG, minutes_ago=5):
    db.add_post(post_id=key, source="vk", title="t", text=f"{text} {key}", url="u", author="a", folder_id=1,
                published_at=clock.utc_now() - timedelta(minutes=minutes_ago), media_urls=media)
    return db.get_post_by_source_id(key)["id"]


def _urgent(key="vk_-1_1", media=TOKENS):
    pid = _post(key, media)
    db.set_urgent_mode([1], "manual")
    assert db.queue_urgent(pid, "пожар")
    db.set_urgent_approved(pid, needs_media=False, at=clock.utc_now())
    return pid


# --- the rule ---------------------------------------------------------------------

def test_toggling_keeps_the_order_and_all_means_none():
    assert media_items.toggle_pick(None, 3, 1) == [0, 2]
    assert media_items.toggle_pick([0, 2], 3, 1) is None                  # all picked again - as untouched
    assert media_items.toggle_pick([0], 3, "all") is None
    assert media_items.toggle_pick(None, 3, "none") == []
    assert media_items.toggle_pick([], 3, 7) == []                        # a number past the end: ignored
    assert media_items.apply_pick(["a", "b", "c"], [2, 0]) == ["a", "c"]
    assert media_items.apply_pick(["a", "b"], json.dumps([1, 5])) == ["b"]  # fewer media now: skipped
    assert media_items.apply_pick(["a"], None) == ["a"]
    assert media_items.load_pick("garbage") is None and media_items.load_pick([True, -1, 2]) == [2]


def test_a_slot_with_nothing_picked_goes_as_text_even_with_an_image_url():
    """A post with only image_url: without the rule the empty pick would fall
    back to it."""
    publish = delivery._slot_post({"text": "Т", "image_url": "https://x/1.jpg", "media_pick": "[]"},
                                  {"id": 1, "text": "Т", "image_url": "https://x/1.jpg"})
    assert publish["media_urls"] == [] and publish["image_url"] is None
    publish = delivery._slot_post({"text": "Т", "media_pick": "[0]"},
                                  {"id": 1, "text": "Т", "image_url": "https://x/1.jpg"})
    assert publish["media_urls"] == ["https://x/1.jpg"]


# --- an urgent post ----------------------------------------------------------------

def test_urgent_media_screen_picks_and_saves_at_once():
    pid = _urgent()
    a = admin()
    a.press(f"urg_media|{pid}")
    text, buttons = last(a.bot)
    assert text == "Медиа поста: отмечено 3 из 3. Номер - порядок в посте"
    assert labels(buttons) == ["✓ 1", "✓ 2", "✓ 3", "Выбрать все", "Снять все", "К посту", "Главное меню"]
    assert payloads(buttons)[-2:] == [f"urg_show|{pid}", "back_to_main_menu"]
    a.press(f"urg_mp|{pid}|1")
    assert db.get_urgent(pid)["urgent_media_pick"] == "[0, 2]"
    assert labels(last(a.bot)[1])[:3] == ["✓ 1", "2", "✓ 3"] and "отмечено 2 из 3" in last(a.bot)[0]
    a.press(f"urg_show|{pid}")
    text, _ = last(a.bot)
    assert "Медиа: 2 из 3" in text
    shown = [c for c in a.bot.calls if c[0] == "edit"][-1]
    assert tokens_of(shown) == ["tok1", "tok3"]
    assert db.get_post_by_id(pid)["media_urls"] == json.dumps(TOKENS)       # the post is not changed


def test_urgent_with_part_picked_goes_out_with_that_part():
    pid = _urgent()
    a = admin()
    a.press(f"urg_mp|{pid}|0")
    a.press(f"urg_pub_confirm|{pid}")
    assert [tokens_of(c) for c in a.bot.sends_to(-501)] == [["tok2", "tok3"]]


def test_urgent_with_none_picked_goes_as_text_and_select_all_gives_back_everything():
    pid = _urgent()
    second = _urgent("vk_-1_2")
    a = admin()
    a.press(f"urg_mp|{pid}|none")
    assert "отмечено 0 из 3" in last(a.bot)[0] and db.get_urgent(pid)["urgent_media_pick"] == "[]"
    a.press(f"urg_show|{pid}")
    assert "Медиа: только текст" in last(a.bot)[0]
    a.press(f"urg_pub_confirm|{pid}")
    [sent] = a.bot.sends_to(-501)
    assert tokens_of(sent) == []
    a.press(f"urg_mp|{second}|none")
    a.press(f"urg_mp|{second}|all")
    assert db.get_urgent(second)["urgent_media_pick"] is None
    a.press(f"urg_pub_confirm|{second}")
    assert tokens_of(a.bot.sends_to(-501)[1]) == TOKENS


def test_picking_on_a_post_another_admin_published_does_nothing():
    pid = _urgent()
    assert db.claim_urgent(pid)
    a = admin()
    a.press(f"urg_mp|{pid}|0")
    assert db.get_urgent(pid)["urgent_media_pick"] is None
    assert last(a.bot)[0].startswith("⚠️ Эту срочную уже публикуют")


def test_a_post_without_media_says_so():
    pid = _urgent(media=None)
    a = admin()
    a.press(f"urg_media|{pid}")
    text, buttons = last(a.bot)
    assert text == "У поста нет медиа." and labels(buttons) == ["К посту", "Главное меню"]


# --- a plan slot (/today and the autopilot) ----------------------------------------------

def _plan(n, monkeypatch, media=TOKENS):
    """n plan slots today, 10:00, 11:00, ... by Moscow time, each with its own post."""
    set_msk_now(monkeypatch, datetime(2026, 10, 7, 8, 0))
    ids = []
    for i in range(n):
        pid = _post(f"vk_-1_{i + 1}", media, minutes_ago=30)
        post = db.get_post_by_id(pid)
        ids.append(db.add_scheduled_post(post_id=pid, channel_ids=["-501"],
                                         scheduled_at=clock.msk_to_utc(datetime(2026, 10, 7, 10 + i)),
                                         text=post["text"], folder_id=1, media_list=post["media_urls"]))
    return ids


def test_today_card_has_the_new_layout_and_browses_round(monkeypatch):
    ids = _plan(7, monkeypatch)
    a = admin()
    a.press("today_review|1|2026-10-07|0")
    text, buttons = last(a.bot)
    assert "пост 1/7" in text
    assert labels(buttons) == ["Пред.", "След.", "Ред. медиа", "Ред. текст", "К городам", "Заменить", "Закрыть"]
    assert payloads(buttons)[:4] == ["today_review|1|2026-10-07|6", "today_review|1|2026-10-07|1",
                                     f"today_media|{ids[0]}|1|0|2026-10-07", f"today_edit|{ids[0]}|1|0|2026-10-07"]
    assert payloads(buttons)[4] == "menu_today" and payloads(buttons)[6] == "ap_close"
    a.press("today_review|1|2026-10-07|6")                                  # "Пред." from the first
    text, buttons = last(a.bot)
    assert "пост 7/7" in text and payloads(buttons)[1] == "today_review|1|2026-10-07|0"   # "След." - the first
    a.press("ap_review|1|2026-10-07|3")                                     # the autopilot keeps its prefix
    assert payloads(last(a.bot)[1])[:2] == ["ap_review|1|2026-10-07|2", "ap_review|1|2026-10-07|4"]
    assert payloads(last(a.bot)[1])[4] == "ap_city|1"


def test_slot_media_pick_shows_on_the_card_and_goes_to_the_channel(monkeypatch):
    [sid] = _plan(1, monkeypatch)
    a = admin()
    a.press(f"today_media|{sid}|1|0|2026-10-07")
    assert last(a.bot)[0] == "Медиа поста: отмечено 3 из 3. Номер - порядок в посте"
    assert payloads(last(a.bot)[1])[-2] == "today_review|1|2026-10-07|0"
    a.press(f"today_mp|{sid}|1|0|2026-10-07|2")
    a.press(f"today_mp|{sid}|1|0|2026-10-07|0")
    assert db.get_scheduled_by_id(sid)["media_pick"] == "[1]"
    a.press("today_review|1|2026-10-07|0")
    assert "Медиа: 1 из 3" in last(a.bot)[0]
    assert tokens_of([c for c in a.bot.calls if c[0] == "edit"][-1]) == ["tok2"]
    assert db.get_scheduled_by_id(sid)["media_list"] == json.dumps(TOKENS)  # the slot's list is untouched
    bot = FakeBot()
    set_msk_now(monkeypatch, datetime(2026, 10, 7, 10, 1))
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    asyncio.run(jobs.check_scheduled_posts())
    assert [tokens_of(c) for c in bot.sends_to(-501)] == [["tok2"]]


def test_slot_with_nothing_picked_goes_as_text(monkeypatch):
    [sid] = _plan(1, monkeypatch)
    a = admin()
    a.press(f"today_mp|{sid}|1|0|2026-10-07|none")
    bot = FakeBot()
    set_msk_now(monkeypatch, datetime(2026, 10, 7, 10, 1))
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    asyncio.run(jobs.check_scheduled_posts())
    [sent] = bot.sends_to(-501)
    assert tokens_of(sent) == [] and LONG in sent[2]


def test_replace_drops_the_pick(monkeypatch):
    [sid] = _plan(1, monkeypatch)
    spare = _post("vk_-1_9", ["new1"], minutes_ago=10)
    db.set_ai_model(spare, "test")                                         # the city has the AI filter: approved
    a = admin()
    a.press(f"today_mp|{sid}|1|0|2026-10-07|none")
    old = db.get_scheduled_by_id(sid)["post_id"]
    a.press(f"today_replace|1|{sid}|0|2026-10-07|{old}")
    slot = db.get_scheduled_by_id(sid)
    assert slot["post_id"] == spare and slot["media_pick"] is None


def test_picking_on_a_slot_that_already_went_out_does_nothing(monkeypatch):
    [sid] = _plan(1, monkeypatch)
    assert db.claim_slot(sid, clock.utc_now())
    a = admin()
    a.press(f"today_mp|{sid}|1|0|2026-10-07|0")
    assert db.get_scheduled_by_id(sid)["media_pick"] is None
    assert "Этого поста уже нет в плане" in last(a.bot)[0]


def test_background_upload_still_refreshes_a_slot_with_a_pick(monkeypatch):
    """The pick is numbers, not copies: tokens the preload puts into the slot
    reach the picked media too."""
    [sid] = _plan(1, monkeypatch, media=["https://x/1.jpg", "https://x/2.jpg"])
    assert db.set_slot_media_pick(sid, [1])
    post = db.get_post_by_id(db.get_scheduled_by_id(sid)["post_id"])
    fresh = [media_items.with_token(u, f"t{i}") for i, u in enumerate(json.loads(post["media_urls"]))]
    assert db.replace_post_media(post["id"], post["media_urls"], fresh)
    publish = delivery._slot_post(db.get_scheduled_by_id(sid), db.get_post_by_id(post["id"]))
    assert [m["token"] for m in publish["media_urls"]] == ["t1"]


# --- a post from /posts --------------------------------------------------------------------

def _open(a, pid):
    from state import user_current_post, user_selected_channels, user_selected_folder_for_publish
    user_current_post[ADMIN] = db.get_post_by_id(pid)
    user_selected_channels[ADMIN] = {"-501"}
    user_selected_folder_for_publish[ADMIN] = 1


def test_posts_media_pick_publishes_the_picked_media():
    pid = _post()
    a = admin()
    _open(a, pid)
    a.press(f"post_media|{pid}")
    assert last(a.bot)[0] == "Медиа поста: отмечено 3 из 3. Номер - порядок в посте"
    a.press(f"post_mp|{pid}|0")
    a.press(f"post_show|{pid}")
    text, buttons = last(a.bot)
    assert "Медиа: 2 из 3" in text and "Ред. медиа" in labels(buttons)
    a.press(f"publish_now|{pid}")
    assert [tokens_of(c) for c in a.bot.sends_to(-501)] == [["tok2", "tok3"]]
    assert db.get_post_by_id(pid)["media_urls"] == json.dumps(TOKENS)


def test_posts_scheduled_post_keeps_the_pick(monkeypatch):
    pid = _post()
    a = admin()
    _open(a, pid)
    a.press(f"post_mp|{pid}|none")
    set_msk_now(monkeypatch, datetime(2026, 10, 7, 8, 0))
    a.press(f"schedule_post|{pid}")
    a.say("2026-10-07 12:00")
    conn = sqlite3.connect(db.db_path)
    rows = conn.execute("SELECT media_pick, origin FROM scheduled_posts WHERE post_id = ?", (pid,)).fetchall()
    conn.close()
    assert rows == [("[]", ORIGIN_ADMIN)]


def test_posts_new_media_drop_the_pick():
    from state import user_current_post, user_pending_media
    pid = _post()
    a = admin()
    _open(a, pid)
    a.press(f"post_mp|{pid}|0")
    a.press(f"replace_photo|{pid}")
    user_pending_media[ADMIN] = [{"type": "image", "token": "fresh"}]
    a.press(f"done_replace_media|{pid}")
    assert "media_pick" not in user_current_post[ADMIN]


def test_posts_media_buttons_of_another_post_are_stale():
    pid = _post()
    other = _post("vk_-1_2")
    a = admin()
    _open(a, pid)
    a.press(f"post_mp|{other}|0")
    from state import user_current_post
    assert "media_pick" not in user_current_post[ADMIN]
    assert any("устарела" in t for t in a.bot.answers())


def test_a_slot_with_a_pick_keeps_its_post_when_a_photo_fails(monkeypatch):
    """#112 puts another post into a plan slot whose photo MAX could not take -
    not when the admin picked the media: that is the admin's choice, like an
    edited text."""
    [sid] = _plan(1, monkeypatch, media=["https://x/1.jpg", "https://x/2.jpg"])
    spare = _post("vk_-1_9", None, minutes_ago=10)
    db.set_ai_model(spare, "test")
    assert db.set_slot_media_pick(sid, [0])
    post_id = db.get_scheduled_by_id(sid)["post_id"]
    bot = FakeBot(broken_photos={"https://x/1.jpg": 99})
    set_msk_now(monkeypatch, datetime(2026, 10, 7, 10, 1))
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    asyncio.run(jobs.check_scheduled_posts())
    slot = db.get_scheduled_by_id(sid)
    assert slot["post_id"] == post_id and slot["media_pick"] == "[0]"
    assert db.get_post_by_id(spare)["is_posted"] == 0


def test_a_replacement_that_did_not_go_gives_the_slot_back_with_its_pick(monkeypatch):
    """delivery._restore: the slot is the admin's again, with what was picked."""
    [sid] = _plan(1, monkeypatch)
    assert db.set_slot_media_pick(sid, [2])
    sch = db.get_scheduled_by_id(sid)
    db.update_scheduled_post(sid, post_id=sch["post_id"], text="Т", image_url=None, media_list=None)
    assert db.get_scheduled_by_id(sid)["media_pick"] is None               # another post: all its media
    delivery._restore(sch)
    assert db.get_scheduled_by_id(sid)["media_pick"] == "[2]"


def test_an_ad_slot_has_no_media_button(monkeypatch):
    """The ad's delivery sends all the ad's media: a pick there would show one
    thing and send another."""
    [sid] = _plan(1, monkeypatch)
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE scheduled_posts SET is_ad = 1, origin = ? WHERE id = ?", (ORIGIN_ADMIN, sid))
    conn.commit()
    conn.close()
    a = admin()
    a.press("today_review|1|2026-10-07|0")
    assert "Ред. медиа" not in labels(last(a.bot)[1]) and "Ред. текст" in labels(last(a.bot)[1])
    a.press(f"today_media|{sid}|1|0|2026-10-07")                           # an old button
    a.press(f"today_mp|{sid}|1|0|2026-10-07|0")
    assert db.get_scheduled_by_id(sid)["media_pick"] is None


def test_broken_slot_media_buttons_are_ignored(monkeypatch, caplog):
    import logging
    _plan(1, monkeypatch)
    a = admin()
    with caplog.at_level(logging.ERROR):
        for payload in ("today_media|abc", "today_media|1", "ap_mp|x|1|0|2026-10-07|0",
                        "today_mp|1|1|z|2026-10-07|0"):
            a.press(payload)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
