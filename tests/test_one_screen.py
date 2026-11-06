"""One working screen per admin (#81, срочные 1.1, decision of 06.11).

Where the admin's working screen is (the main menu and whatever it became),
the bot keeps in the database (bot_messages, screen:<admin>), not in memory:
a restart does not leave a second, old menu. A screen the bot sends as a new
message (/start, the urgent notice opened, a card after a text edit) takes
the place of the old one - the old one is deleted; when it cannot be deleted
(older than 48 hours, MAX refused) it is just forgotten, with a WARNING.
"""
import logging
import sys
import types
from datetime import timedelta

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import db  # noqa: E402
from fakes import ADMIN, CHAT, Admin, FakeBot  # noqa: E402
from scheduler import urgent as urgent_jobs  # noqa: E402
from state import user_main_msg_id  # noqa: E402
from utils import clock  # noqa: E402


def menus(bot):
    return [c[4] for c in bot.calls if c[0] == "send" and c[1] == CHAT]


def test_start_twice_leaves_one_menu():
    a = Admin(FakeBot(), build=main._build_dispatcher)
    a.say("/start")
    a.say("/start")
    first, second = menus(a.bot)
    assert ("delete", first) in a.bot.calls and user_main_msg_id[ADMIN] == second
    assert db.get_bot_message(f"screen:{ADMIN}")["message_id"] == second


def test_after_a_restart_the_old_menu_is_still_removed():
    """A new process: a new dispatcher, the memory is empty, the base is the same."""
    bot = FakeBot()
    Admin(bot, build=main._build_dispatcher).say("/start")
    [old] = menus(bot)
    import state
    for name, value in vars(state).items():
        if name.startswith("user_") and isinstance(value, dict):
            value.clear()
    Admin(bot, build=main._build_dispatcher).say("/start")
    assert ("delete", old) in bot.calls


def test_opening_the_urgent_notice_makes_it_the_screen_and_removes_the_old_one(monkeypatch):
    db.set_urgent_mode([1], "manual")
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Пожар на складе", url="u", author="a",
                folder_id=1, published_at=clock.utc_now() - timedelta(minutes=5))
    pid = db.get_post_by_source_id("vk_-1_1")["id"]
    assert db.queue_urgent(pid, "пожар")
    db.set_urgent_approved(pid, needs_media=False, at=clock.utc_now() - timedelta(minutes=1))
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)
    a.say("/start")
    [menu] = menus(bot)
    import asyncio
    monkeypatch.setattr(urgent_jobs, "get_bot", lambda: bot)
    monkeypatch.setattr(urgent_jobs, "ADMIN_IDS", [ADMIN])
    asyncio.run(urgent_jobs.send_urgent_notices())
    notice = [c for c in bot.calls if c[0] == "send_user"][0][4]
    a.run({"update_type": "message_callback",
           "callback": {"callback_id": "cb", "payload": "urg_open", "user": {"user_id": ADMIN}},
           "message": {"recipient": {"chat_id": CHAT}, "body": {"mid": notice}}})
    assert ("delete", menu) in bot.calls and user_main_msg_id[ADMIN] == notice
    a.say("/start")                                                       # and the notice-screen goes in turn
    assert ("delete", notice) in bot.calls


def test_a_screen_that_cannot_be_deleted_is_forgotten(caplog):
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)
    a.say("/start")
    [old] = menus(bot)
    bot.own.discard(old)                                                  # MAX refuses: older than 48 hours
    with caplog.at_level(logging.WARNING):
        a.say("/start")
    bot.denied.clear()                                                    # the refusal is the point here
    [_, new] = menus(bot)
    assert user_main_msg_id[ADMIN] == new
    assert f"[SCREEN] прежний экран админа {ADMIN} не удалился (mid={old})" in caplog.text


def test_a_card_sent_after_a_text_edit_takes_the_screens_place():
    db.set_urgent_mode([1], "manual")
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Пожар на складе", url="u", author="a",
                folder_id=1, published_at=clock.utc_now() - timedelta(minutes=5))
    pid = db.get_post_by_source_id("vk_-1_1")["id"]
    assert db.queue_urgent(pid, "пожар")
    db.set_urgent_approved(pid, needs_media=False, at=clock.utc_now())
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)
    a.say("/start")
    [menu] = menus(bot)
    from state import user_editing_urgent_id
    a.press(f"urg_edit|{pid}")
    user_editing_urgent_id[ADMIN]["prompt_mid"] = None                     # the prompt could not be kept
    a.say("Пожар потушен")
    card = menus(bot)[-1]
    assert card != menu and ("delete", menu) in bot.calls and user_main_msg_id[ADMIN] == card


def test_command_screens_take_the_screens_place():
    """/stopwords, /today, /autopilot, /help ... - a new message at the bottom
    of the chat, the old screen goes."""
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)
    a.say("/start")
    for command in ("/stopwords", "/autopilot", "/help"):
        before = user_main_msg_id[ADMIN]
        a.say(command)
        assert ("delete", before) in bot.calls and user_main_msg_id[ADMIN] == menus(bot)[-1] != before


def test_a_command_after_a_restart_shows_at_the_bottom():
    """The screen pointer survives a restart: a typed command does not edit a
    message far up the chat, it sends a new one."""
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)
    a.say("/start")
    [old] = menus(bot)
    a.say("/stopwords")
    assert ("edit", old) not in [c[:2] for c in bot.calls] and len(menus(bot)) == 2


def test_a_button_on_another_message_removes_the_old_screen():
    """The admin pressed a button on an older bot message: it becomes the
    screen, the current one goes."""
    from fakes import BOT_MESSAGE
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)
    a.say("/start")
    [menu] = menus(bot)
    a.press("back_to_main_menu")                                          # on BOT_MESSAGE
    assert ("delete", menu) in bot.calls and user_main_msg_id[ADMIN] == BOT_MESSAGE


def test_a_text_edit_does_not_warn_about_the_prompt_it_deleted(caplog):
    """The prompt was the screen and the bot deleted it itself: no [SCREEN]
    WARNING when the card comes as a new message."""
    db.set_urgent_mode([1], "manual")
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Пожар на складе", url="u", author="a",
                folder_id=1, published_at=clock.utc_now() - timedelta(minutes=5))
    pid = db.get_post_by_source_id("vk_-1_1")["id"]
    assert db.queue_urgent(pid, "пожар")
    db.set_urgent_approved(pid, needs_media=False, at=clock.utc_now())
    from fakes import BOT_MESSAGE
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)
    user_main_msg_id[ADMIN] = BOT_MESSAGE                                 # the card on BOT_MESSAGE is the screen
    a.press(f"urg_edit|{pid}")                                            # and becomes the prompt
    with caplog.at_level(logging.WARNING):
        a.say("Пожар потушен")
    assert bot.calls.count(("delete", BOT_MESSAGE)) == 1                  # MAX would refuse the second one
    assert "[SCREEN]" not in caplog.text and user_main_msg_id[ADMIN] == menus(bot)[-1]


def test_a_plan_text_edit_does_not_delete_the_prompt_twice(monkeypatch):
    from datetime import datetime

    from fakes import BOT_MESSAGE, set_msk_now
    set_msk_now(monkeypatch, datetime(2026, 10, 7, 8, 0))
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Ремонт моста на Ленина продлится неделю", url="u",
                author="a", folder_id=1, published_at=clock.utc_now())
    pid = db.get_post_by_source_id("vk_-1_1")["id"]
    sid = db.add_scheduled_post(post_id=pid, channel_ids=["-501"], text="Ремонт моста", folder_id=1,
                                scheduled_at=clock.msk_to_utc(datetime(2026, 10, 7, 10, 0)))
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)
    user_main_msg_id[ADMIN] = BOT_MESSAGE
    a.press(f"today_edit|{sid}|1|0|2026-10-07")
    a.say("Ремонт моста продлится две недели")
    assert bot.calls.count(("delete", BOT_MESSAGE)) == 1 and user_main_msg_id[ADMIN] == menus(bot)[-1]


def _post(key="vk_-1_1", text="Ремонт моста на Ленина продлится неделю"):
    db.add_post(post_id=key, source="vk", title="t", text=text, url="u", author="a", folder_id=1,
                published_at=clock.utc_now())
    return db.get_post_by_source_id(key)["id"]


def test_posts_and_scheduled_commands_show_at_the_bottom():
    """One city: /posts and /scheduled do not edit the old screen up the chat."""
    pid = _post()
    db.add_scheduled_post(post_id=pid, channel_ids=["-501"], text="t", folder_id=1,
                          scheduled_at=clock.utc_now() + timedelta(hours=1))
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)
    a.say("/start")
    for command in ("/posts", "/posts", "/scheduled"):
        before = user_main_msg_id[ADMIN]
        a.say(command)
        assert ("edit", before) not in [c[:2] for c in bot.calls]
        assert bot.calls.count(("delete", before)) == 1 and user_main_msg_id[ADMIN] == menus(bot)[-1]


def test_deleting_a_scheduled_post_keeps_the_screen(caplog):
    """"Удалить" in /scheduled (07.11, the customer's complaint): the screen is
    not deleted any more - it becomes the city's list with the result on top."""
    from fakes import BOT_MESSAGE
    pid = _post()
    sid = db.add_scheduled_post(post_id=pid, channel_ids=["-501"], text="t", folder_id=1,
                                scheduled_at=clock.utc_now() + timedelta(hours=1))
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)
    user_main_msg_id[ADMIN] = BOT_MESSAGE
    a.press(f"delete_scheduled|{sid}")
    text, buttons = bot.last_screen()
    assert text.startswith("✅ Пост удалён из расписания.") and "запланированных постов нет" in text
    assert ("delete", BOT_MESSAGE) not in bot.calls and user_main_msg_id[ADMIN] == BOT_MESSAGE
    assert ("answer", f"cb-delete_scheduled|{sid}", "✅ Пост удалён из расписания.") in bot.calls      # the pop-up


def test_main_menu_over_a_preview_is_not_cleaned_up_with_previews():
    """/posts preview - "Ред. медиа" - "Главное меню": the menu is in the
    preview's message; the next /posts must not delete it as a preview."""
    from fakes import BOT_MESSAGE
    from state import user_preview_msg_ids
    a = Admin(FakeBot(), build=main._build_dispatcher)
    user_preview_msg_ids[ADMIN] = [BOT_MESSAGE, "other"]
    a.press("back_to_main_menu")
    assert user_preview_msg_ids[ADMIN] == ["other"] and user_main_msg_id[ADMIN] == BOT_MESSAGE


def test_posts_with_several_cities_takes_the_screens_place():
    db.add_folder("Казань")
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)
    a.say("/start")
    [menu] = menus(bot)
    a.say("/posts")
    assert ("delete", menu) in bot.calls and user_main_msg_id[ADMIN] == menus(bot)[-1] != menu
