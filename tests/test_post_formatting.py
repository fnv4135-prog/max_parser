"""The admin's formatting goes from every place a post's text is typed to the
channel, and a parsed post's text arrives exactly as written (#91, #92).

07.10: an admin made a word bold in the MAX editor while editing a plan post;
the channel got plain text - the four places where an admin types a post's
text read only the plain text. And "Рекл<b>ама" came out as "Рекл" + bold
"ама": post text went to MAX as HTML without escaping.

Text is stored plain with MAX's markup next to it (text_markup); HTML is built
when a message is sent or shown (utils/message_text.py). The whole bot
dispatcher and the real scheduler jobs run here; MAX is faked.
"""
import asyncio
import json
import sqlite3
import sys
import types
from datetime import datetime

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
import scheduler.jobs as jobs  # noqa: E402
from database import db  # noqa: E402
from fakes import ADMIN, Admin, FakeBot, set_msk_now  # noqa: E402
from utils import post_sender  # noqa: E402

TEXT = "Перекрыли мост на Ленина"
BOLD = [{"type": "strong", "from": 0, "length": 9}]                     # "Перекрыли"
FORMATTED = "<b>Перекрыли</b> мост на Ленина"
# Пост для плана и "Заменить": короче MIN_POST_CHARS туда не берётся (15.10)
LONG_TEXT = TEXT + " с утра и до вечера, объезд по соседним улицам"


@pytest.fixture
def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def _post(text="Новость", folder_id=1, key="vk_-1_1"):
    db.add_post(post_id=key, source="vk", title="t", text=text, url="u", author="a", folder_id=folder_id)
    return db.get_post_by_source_id(key)


def _slot(post, when=datetime(2026, 10, 7, 9, 0), signature="Подпись А"):
    return db.add_scheduled_post(post_id=post["id"], channel_ids=["-501"], scheduled_at=when,
                                 text=post["text"], signature=signature, folder_id=1)


def _run_due(monkeypatch, bot, msk=datetime(2026, 10, 7, 12, 1)):
    set_msk_now(monkeypatch, msk)
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    asyncio.run(jobs.check_scheduled_posts())


# --- #91: a parsed post is sent exactly as written ---------------------------------------

def test_parsed_post_with_angle_brackets_and_ampersand_is_escaped():
    bot = FakeBot()
    post = {"id": 1, "text": "Температура <0, дети & взрослые, a<b>c"}
    assert asyncio.run(post_sender.send_post(bot, -501, post, signature='<a href="https://max.ru/join/a">Подпись</a>'))
    [sent] = bot.sends_to(-501)
    assert sent[2] == ('Температура &lt;0, дети &amp; взрослые, a&lt;b&gt;c'
                       '\n\n<a href="https://max.ru/join/a">Подпись</a>')


def test_post_with_emoji_near_the_limit_is_cut_to_what_max_accepts():
    """The old check counted Python characters: 3999 emoji passed it and MAX
    (UTF-16) refused the post with 400."""
    bot = FakeBot()
    assert asyncio.run(post_sender.send_post(bot, -501, {"id": 1, "text": "🟢" * 3999}, signature="Подпись"))
    [sent] = bot.sends_to(-501)
    assert len(sent[2].encode("utf-16-le")) // 2 <= 4000
    assert sent[2].endswith("…\n\nПодпись")


def test_signature_that_does_not_fit_fails_the_send_with_a_log_line(caplog):
    import logging
    bot = FakeBot()
    with caplog.at_level(logging.ERROR):
        assert not asyncio.run(post_sender.send_post(bot, -501, {"id": 7, "text": "x"}, signature="я" * 4001))
    assert bot.sends_to(-501) == []
    assert "[SEND] post_id=7, channel=-501" in caplog.text


@pytest.mark.parametrize("start", ["channel", "post"])
def test_too_long_signature_is_refused_and_can_be_sent_again(admin, start):
    from state import user_custom_signature, set_state
    from handlers.post_edit import PostEditStates
    if start == "channel":
        channel = db.add_publish_channel(1, "-100500", "Канал")
        admin.press(f"ch_sig_{channel}")
    else:
        set_state(ADMIN, PostEditStates.waiting_signature)
    long_link = [{"type": "link", "url": "https://max.ru/join/" + "x" * 1000, "from": 0, "length": 5}]
    admin.say("Длинн", markup=long_link)
    assert "Подпись слишком длинная" in admin.bot.calls[-1][2]
    admin.say("Короткая")                                          # still waiting for a signature
    if start == "channel":
        assert db.get_publish_channel(channel)["signature"] == "Короткая"
    else:
        assert user_custom_signature[ADMIN] == "Короткая"


SIGNATURE = '<a href="https://max.ru/join/a"><u>ВН. Подписаться!</u></a>'


def test_a_stored_signature_is_shown_formatted_on_its_screens(admin):
    """Signatures are stored as HTML (#28). Their screens used to go out with
    format="html" for any text; now HTML is a type (#21), and these screens
    once built it as a plain f-string, which would show the tags as is."""
    from markupsafe import Markup
    from state import user_current_post, user_custom_signature
    channel = db.add_publish_channel(1, "-100500", "Канал <1>")
    db.update_publish_channel_signature(channel, SIGNATURE)
    admin.press(f"ch_action_{channel}")
    text, _ = admin.bot.last_screen()
    assert isinstance(text, Markup) and SIGNATURE in text and "Канал &lt;1&gt;" in text

    post = _post()
    user_current_post[ADMIN] = post
    user_custom_signature[ADMIN] = SIGNATURE
    admin.press(f"edit_post_signature|{post['id']}")
    text, _ = admin.bot.last_screen()
    assert isinstance(text, Markup) and SIGNATURE in text

    admin.press(f"cancel_edit_sig|{post['id']}")
    text, _ = admin.bot.last_screen()
    assert "📝 Подпись: ВН. Подписаться!" in text                 # a one-line menu shows its text


# --- #92: the four places where an admin types a post's text -----------------------------

def test_plan_edit_keeps_formatting_to_the_channel(admin, monkeypatch):
    post = _post()
    sid = _slot(post)
    admin.press(f"ap_edit|{sid}|1|0|2026-10-07")
    admin.say(TEXT, markup=BOLD)

    slot = db.get_scheduled_by_id(sid)
    assert (slot["text"], json.loads(slot["text_markup"])) == (TEXT, BOLD)
    review = [c for c in admin.bot.calls if c[0] == "send" and FORMATTED in c[2]]
    assert review, "the plan screen shows the formatting"

    _run_due(monkeypatch, admin.bot)
    [sent] = admin.bot.sends_to(-501)
    assert sent[2] == FORMATTED + "\n\nПодпись А"


def test_plan_edit_without_formatting_drops_the_old_one(admin):
    post = _post()
    sid = _slot(post)
    db.update_scheduled_text(sid, TEXT, json.dumps(BOLD))
    admin.press(f"ap_edit|{sid}|1|0|2026-10-07")
    admin.say("Новый текст")
    slot = db.get_scheduled_by_id(sid)
    assert (slot["text"], slot["text_markup"]) == ("Новый текст", None)


def _on_urgent_screen(post_id):
    """The post is on the urgent screen of its city (#81)."""
    db.set_urgent_mode([1], "manual")
    assert db.queue_urgent(post_id, "пожар")
    db.set_urgent_approved(post_id, needs_media=False, at=db.get_urgent(post_id)["news_at"])


def test_urgent_edit_keeps_formatting_to_the_channel(admin):
    post = _post()
    _on_urgent_screen(post["id"])
    admin.press(f"urg_edit|{post['id']}")
    admin.say("  " + TEXT, markup=[{"type": "strong", "from": 2, "length": 9}])    # leading spaces are stripped
    stored = db.get_urgent(post["id"])                     # the edit is the urgent post's, not the post's (1.1)
    assert (stored["urgent_text"], json.loads(stored["urgent_text_markup"])) == (TEXT, BOLD)
    assert db.get_post_by_id(post["id"])["text"] == post["text"]

    admin.press(f"urg_pub_confirm|{post['id']}")
    assert admin.bot.sends_to(-501)[0][2] == FORMATTED + "\n\nПодпись А"
    assert admin.bot.sends_to(-502)[0][2] == FORMATTED


def _edit_from_the_list(admin):
    from state import user_current_post, user_selected_channels, user_selected_folder_for_publish
    post = _post()
    user_current_post[ADMIN] = dict(post)
    admin.press(f"edit_post_text|{post['id']}")
    admin.say(TEXT, markup=BOLD)
    assert FORMATTED in admin.bot.calls[-1][2]                     # "Текст обновлён!" shows it
    user_selected_channels[ADMIN] = {"-501"}
    user_selected_folder_for_publish[ADMIN] = 1
    return post


def test_post_list_edit_prompt_is_the_text_only(admin):
    """/posts -> "Редактировать текст": only the text, as in the plan, so the
    admin copies it whole; long texts are not cut at 2000 (14.10)."""
    from state import user_current_post
    text = "Абзац новости. " * 200                                 # 3000 characters
    post = _post(text.strip())
    user_current_post[ADMIN] = dict(db.get_post_by_id(post["id"]))
    admin.press(f"edit_post_text|{post['id']}")

    shown, buttons = admin.bot.last_screen()
    assert str(shown) == text.strip()
    assert [b["text"] for row in buttons for b in row] == ["❌ Отмена"]


def test_post_list_edit_prompt_shows_the_admins_formatting(admin):
    from state import user_current_post
    post = _post(TEXT)
    user_current_post[ADMIN] = {**post, "text_markup": json.dumps(BOLD)}
    admin.press(f"edit_post_text|{post['id']}")
    shown, _ = admin.bot.last_screen()
    assert str(shown) == FORMATTED


def test_post_list_edit_publish_now_keeps_formatting(admin):
    post = _edit_from_the_list(admin)
    admin.press(f"publish_now|{post['id']}")
    assert admin.bot.sends_to(-501)[0][2] == FORMATTED + "\n\nПодпись А"


def test_post_list_edit_scheduled_keeps_formatting(admin, monkeypatch):
    post = _edit_from_the_list(admin)
    set_msk_now(monkeypatch, datetime(2026, 10, 7, 10, 0))
    admin.press(f"schedule_post|{post['id']}")
    admin.say("2026-10-07 15:00")
    [slot] = db.get_scheduled_by_folder(1)
    assert (slot["text"], json.loads(slot["text_markup"])) == (TEXT, BOLD)
    _run_due(monkeypatch, admin.bot, msk=datetime(2026, 10, 7, 15, 1))
    assert admin.bot.sends_to(-501)[0][2] == FORMATTED + "\n\nПодпись А"


def test_ad_keeps_formatting_scheduled_and_sent(admin, monkeypatch):
    set_msk_now(monkeypatch, datetime(2026, 9, 1, 12, 0))
    admin.say("/ad")
    admin.say(TEXT, markup=BOLD)
    admin.press("ad_media_skip")
    admin.press("ad_city|1")
    admin.press("ad_cities_done")
    admin.press("ad_toggle|-501")
    admin.press("ad_channels_done")
    admin.press("ad_sig|1")
    admin.press("ad_preview")
    admin.press("ad_schedule")
    admin.press("ad_date|2026-09-01")
    admin.press("ad_hour|15")
    admin.press("ad_min|30")
    admin.press("ad_confirm")
    conn = sqlite3.connect(db.db_path)
    row = conn.execute("SELECT text, text_markup, signature FROM scheduled_posts").fetchone()
    conn.close()
    assert (row[0], json.loads(row[1]), row[2]) == (TEXT, BOLD, "Подпись А")

    _run_due(monkeypatch, admin.bot, msk=datetime(2026, 9, 1, 15, 31))
    assert admin.bot.sends_to(-501)[-1][2] == FORMATTED + "\n\nПодпись А"


# --- the formatting follows the text when the plan copies or replaces it -----------------

def test_plan_copies_the_formatting_with_the_text(monkeypatch):
    from scheduler import autopilot_jobs as aj
    db.save_autopilot_settings(1, is_enabled=1, posts_per_day=1, slots=["12:00"], plan_time="10:00")
    post = _post(LONG_TEXT)
    db.update_post_text(post["id"], LONG_TEXT, json.dumps(BOLD))
    db.set_ai_model(post["id"], "m")
    monkeypatch.setattr(aj, "get_bot", lambda: FakeBot())
    set_msk_now(monkeypatch, datetime(2026, 10, 7, 10, 30))
    asyncio.run(aj.run_autopilot_planner())
    slots = db.get_scheduled_by_folder(1)
    assert slots and all(json.loads(s["text_markup"]) == BOLD for s in slots)


def test_replacing_a_slot_takes_the_new_posts_formatting():
    old = _post("Старая новость", key="vk_-1_1")
    new = _post(TEXT, key="vk_-1_2")
    db.update_post_text(new["id"], TEXT, json.dumps(BOLD))
    sid = _slot(old)
    db.update_scheduled_text(sid, "Правка старой", json.dumps([{"type": "underline", "from": 0, "length": 6}]))
    db.update_scheduled_post(sid, post_id=new["id"], text=TEXT, image_url=None, media_list=None,
                             text_markup=db.get_post_by_id(new["id"])["text_markup"])
    slot = db.get_scheduled_by_id(sid)
    assert (slot["text"], json.loads(slot["text_markup"])) == (TEXT, BOLD)


def test_replace_button_takes_the_new_posts_formatting(admin, monkeypatch):
    """"Заменить" in the plan: the slot gets the other post's text and its formatting."""
    db.set_ai_city(1, by=1, mode="off")                                   # no model in this test
    old = _post("Старая новость", key="vk_-1_1")
    sid = _slot(old)
    db.update_scheduled_text(sid, "Правка старой", json.dumps([{"type": "underline", "from": 0, "length": 6}]))
    new = _post(LONG_TEXT, key="vk_-1_2")
    db.update_post_text(new["id"], LONG_TEXT, json.dumps(BOLD))
    admin.press(f"ap_replace|1|{sid}|0|2026-10-07")
    slot = db.get_scheduled_by_id(sid)
    assert slot["post_id"] == new["id"]
    assert (slot["text"], json.loads(slot["text_markup"])) == (LONG_TEXT, BOLD)


def test_published_post_freed_slot_gets_the_replacements_formatting():
    taken = _post("Опубликованная", key="vk_-1_1")
    spare = _post(LONG_TEXT, key="vk_-1_2")
    db.set_ai_model(spare["id"], "m")                     # a city with the AI filter takes only approved posts
    db.update_post_text(spare["id"], LONG_TEXT, json.dumps(BOLD))
    sid = _slot(taken, when=datetime(2030, 1, 1))
    db.replace_scheduled_by_post(taken["id"])
    slot = db.get_scheduled_by_id(sid)
    assert slot["post_id"] == spare["id"]
    assert json.loads(slot["text_markup"]) == BOLD


def test_text_update_without_markup_clears_it():
    post = _post()
    db.update_post_text(post["id"], TEXT, json.dumps(BOLD))
    db.update_post_text(post["id"], "Другой текст")
    assert db.get_post_by_id(post["id"])["text_markup"] is None


# --- every screen that shows a post's text escapes it ------------------------------------

RAW = "Рекл<b>ама & скидки"
SHOWN = "Рекл&lt;b&gt;ама &amp; скидки"


def _screens_text(bot):
    return [c[2] for c in bot.calls if c[0] in ("send", "edit") and isinstance(c[2], str)]


def test_no_screen_shows_a_posts_text_unescaped(admin):
    post = _post(RAW)
    sid = _slot(post, when=datetime(2030, 1, 1))
    _on_urgent_screen(post["id"])

    admin.press("urg_all")                                 # urgent screen
    admin.press(f"urg_edit|{post['id']}")                  # urgent edit prompt
    admin.press(f"urg_edit_cancel|{post['id']}")
    admin.press(f"ap_edit|{sid}|1|0|2030-01-01")          # plan edit prompt
    admin.press(f"ap_edit_cancel|{sid}|1|0|2030-01-01")   # back to the plan screen
    admin.press(f"view_scheduled|{sid}")                   # scheduled post screen
    admin.press(f"post|{post['id']}")                      # post preview from the list
    admin.press(f"edit_post_text|{post['id']}")            # list edit prompt

    screens = [t for t in _screens_text(admin.bot) if "ама" in t]
    for marker in ("Срочная 1/1 · Город", "Город</b> — пост", "Отложенный пост", "Предпросмотр поста"):
        assert any(marker in t for t in screens), (marker, screens)       # each kind of screen was shown
    assert sum(t.startswith(SHOWN) for t in screens) >= 3                 # the three edit prompts (plan, urgent, list)
    assert all(SHOWN in t and RAW not in t for t in screens), screens

