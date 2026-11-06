"""After an action - the screen the admin came from, the result on top
(07.11). Nothing disappears by itself; an input prompt and its error have
"Отмена". The crawler (test_no_dead_ends.py) checks every screen has a way
on; here - that the way is the right one."""
import sys
import types
from datetime import datetime, timedelta

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import db  # noqa: E402
from fakes import ADMIN, Admin, FakeBot, labels, payloads, set_msk_now  # noqa: E402
from state import get_state, user_main_msg_id  # noqa: E402
from utils import clock  # noqa: E402

NOW = datetime(2026, 10, 7, 9, 0)


def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def screen(a):
    text, buttons = a.bot.last_screen()
    return str(text), buttons


def _slot(monkeypatch):
    set_msk_now(monkeypatch, NOW)
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Новость", url="u", author="a", folder_id=1)
    return db.add_scheduled_post(post_id=db.get_post_by_source_id("vk_-1_1")["id"], channel_ids=["-501"],
                                 text="Новость", folder_id=1, scheduled_at=clock.msk_to_utc(NOW + timedelta(hours=2)))


def test_a_new_time_shows_the_citys_list_with_the_result(monkeypatch):
    sid = _slot(monkeypatch)
    a = admin()
    a.press(f"view_scheduled|{sid}")
    a.press(f"edit_sched_time|{sid}")
    a.say("завтра")                                                        # a wrong answer: "Отмена" is there
    text, buttons = screen(a)
    assert text.startswith("❌ Неверный формат") and payloads(buttons) == ["cancel_edit_sched_time"]
    a.say("2026-10-07 15:00")
    text, buttons = screen(a)
    assert text.startswith("✅ Время изменено на 2026-10-07 15:00 (МСК)") and "Город — запланировано (1)" in text
    assert "close_scheduled_list" in payloads(buttons) and user_main_msg_id[ADMIN] == a.bot.calls[-1][4]


def test_cancelling_the_time_goes_back_to_the_list(monkeypatch):
    sid = _slot(monkeypatch)
    a = admin()
    a.press(f"view_scheduled|{sid}")
    a.press(f"edit_sched_time|{sid}")
    a.press("cancel_edit_sched_time")
    text, _ = screen(a)
    assert text.startswith("❌ Время не изменено.") and "Город — запланировано (1)" in text and get_state(ADMIN) is None


def test_close_in_scheduled_is_the_main_menu(monkeypatch):
    _slot(monkeypatch)
    a = admin()
    a.press("close_scheduled_list")
    assert "menu_posts" in payloads(screen(a)[1])
    assert not [c for c in a.bot.calls if c[0] == "delete"]


def test_a_new_city_and_a_new_name_show_the_cities():
    a = admin()
    a.press("add_city")
    a.say("Казань")
    text, buttons = screen(a)
    assert text.startswith("✅ Город «Казань» добавлен!") and "Казань" in labels(buttons)
    kazan = [f for f in db.get_folders() if f["name"] == "Казань"][0]["id"]
    a.press(f"edit_city_{kazan}")
    a.say("Казань 16")
    assert screen(a)[0].startswith("✅ Город переименован в «Казань 16»!")


def test_a_new_source_shows_the_citys_sources():
    a = admin()
    a.press("addsrc_city_1")
    a.press("src_type_vk")
    a.say("vk.com/club42")
    text, buttons = screen(a)
    assert text.startswith("✅ Источник добавлен: 📘 VK vk.com/club42") and "Источники «Город»" in text
    assert "back_to_cities_sources" in payloads(buttons)


def test_a_broken_rss_link_waits_for_another(monkeypatch):
    import handlers.sources as sources

    async def broken(url):
        return False, "404"
    monkeypatch.setattr(sources, "_validate_rss_url", broken)
    a = admin()
    a.press("addsrc_city_1")
    a.press("src_type_rss")
    a.say("https://example.com/feed")
    text, buttons = screen(a)
    assert text.startswith("❌ Не удалось подключиться к RSS ленте") and payloads(buttons) == ["cancel_add_source"]
    sent = [c for c in a.bot.calls if c[0] == "send"]
    assert sent[-1][2] == "⏳ Проверяю RSS ленту..." and a.bot.calls[-1][1] == sent[-1][4]   # it became the result
    assert get_state(ADMIN) == "SourceStates:waiting_value"


def test_a_channel_and_its_signature_come_back_to_their_screens():
    a = admin()
    a.press("addch_city_1")
    a.say("канал")
    assert payloads(screen(a)[1]) == ["cancel_add_channel"]
    a.say("-100777")
    text, buttons = screen(a)
    assert text.startswith("✅ Канал добавлен: -100777 (ID -100777).") and "Каналы для публикации" in text
    channel = [c for c in db.get_publish_channels_by_folder(1) if c["channel_id"] == "-100777"][0]["id"]
    a.press(f"ch_sig_{channel}")
    a.say("Наш канал")
    text, _ = screen(a)
    assert text.startswith("✅ Подпись сохранена.") and "Наш канал" in text
    a.press(f"clear_signature_{channel}")
    assert screen(a)[0].startswith("✅ Подпись очищена.")
    a.press(f"confirm_del_ch_{channel}")
    text, buttons = screen(a)
    assert text.startswith("✅ Канал удалён.") and "addch_city_1" in payloads(buttons)


def test_new_stop_words_show_the_list():
    a = admin()
    a.press("sw_add")
    a.say("казино, ставки")
    text, buttons = screen(a)
    assert text.startswith("Добавлено: казино, ставки") and "• ставки" in text and "sw_close" in payloads(buttons)


def test_parse_now_ends_on_a_screen(monkeypatch):
    import handlers.parse_now as parse_now

    async def nothing():
        return None
    monkeypatch.setattr(parse_now, "parse_vk_and_save", nothing)
    monkeypatch.setattr(parse_now, "parse_rss_and_save", nothing)
    a = admin()
    a.say("/parse_now")
    text, buttons = screen(a)
    assert text.startswith("✅ VK и RSS готово.") and payloads(buttons) == ["menu_posts", "back_to_main_menu"]
    assert a.bot.calls[-1][0] == "edit"                                    # "Запускаю…" became the result


def test_a_message_the_bot_does_not_expect_shows_the_main_menu():
    a = admin()
    a.say("привет")
    text, buttons = screen(a)
    assert text.startswith("Не понял сообщение") and "menu_posts" in payloads(buttons)


def test_main_menu_posts_with_one_city_opens_the_sources():
    """It called db.get_posts_by_folder, which does not exist: the button
    failed whenever there was one city (found by the crawler, 07.11)."""
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Новость", url="u", author="a", folder_id=1)
    a = admin()
    a.press("menu_posts")
    assert "filter_source|all" in payloads(screen(a)[1])


def test_a_long_stop_word_list_stays_within_the_keyboard_limit():
    from handlers._kb import KB_MAX_ROWS
    for i in range(70):
        db.add_stop_word(f"слово{i}")
    a = admin()
    a.say("/stopwords")
    buttons = screen(a)[1]
    assert len(buttons) <= KB_MAX_ROWS and len([p for p in payloads(buttons) if p.startswith("sw_del|")]) == 70


def test_parse_now_leaves_a_screen_used_while_it_ran(monkeypatch):
    """The collection takes minutes; the admin kept working on their screen
    meanwhile (presses edit it in place, the screen stays the same message):
    the result does not delete it."""
    import handlers.parse_now as parse_now
    from max_api import dispatcher

    async def admin_works_meanwhile():
        dispatcher._activity[ADMIN] += 1                                  # a press came meanwhile
    monkeypatch.setattr(parse_now, "parse_vk_and_save", admin_works_meanwhile)

    async def nothing():
        return None
    monkeypatch.setattr(parse_now, "parse_rss_and_save", nothing)
    a = admin()
    a.say("/start")
    menu = user_main_msg_id[ADMIN]
    a.say("/parse_now")
    assert ("delete", menu) not in a.bot.calls and user_main_msg_id[ADMIN] == menu
    assert screen(a)[0].startswith("✅ VK и RSS готово.")


def test_a_failed_rss_check_does_not_take_over_a_newer_input(monkeypatch):
    import handlers.sources as sources
    from state import FolderStates, set_state

    from max_api import dispatcher

    async def broken_while_admin_adds_a_city(url):
        set_state(ADMIN, FolderStates.waiting_name)
        user_main_msg_id[ADMIN] = "city-prompt"
        dispatcher._activity[ADMIN] += 1
        return False, "404"
    monkeypatch.setattr(sources, "_validate_rss_url", broken_while_admin_adds_a_city)
    a = admin()
    a.press("addsrc_city_1")
    a.press("src_type_rss")
    a.say("https://example.com/feed")
    assert get_state(ADMIN) == FolderStates.waiting_name and ("delete", "city-prompt") not in a.bot.calls


def test_many_scheduled_posts_stay_within_the_keyboard_limit(monkeypatch):
    from handlers._kb import KB_MAX_ROWS
    set_msk_now(monkeypatch, NOW)
    for i in range(40):
        db.add_post(post_id=f"vk_-1_{i}", source="vk", title="t", text=f"Новость {i}", url="u", author="a",
                    folder_id=1)
        db.add_scheduled_post(post_id=db.get_post_by_source_id(f"vk_-1_{i}")["id"], channel_ids=["-501"],
                              text=f"Новость {i}", folder_id=1, scheduled_at=clock.msk_to_utc(NOW + timedelta(minutes=10 + i)))
    a = admin()
    a.press("sched_city|1")
    buttons = screen(a)[1]
    assert len(buttons) <= KB_MAX_ROWS and len([p for p in payloads(buttons) if p.startswith("view_scheduled|")]) == 40


def test_text_sent_while_waiting_for_media_has_the_buttons():
    from state import PostEditStates, set_state, user_current_post
    user_current_post[ADMIN] = {"id": 5, "text": "Новость"}
    set_state(ADMIN, PostEditStates.waiting_image)
    a = admin()
    a.say("а где фото?")
    assert payloads(screen(a)[1]) == ["done_replace_media|5", "cancel_replace_photo|5"]


def test_parse_now_with_nothing_done_meanwhile_takes_the_screens_place(monkeypatch):
    import handlers.parse_now as parse_now

    async def nothing():
        return None
    monkeypatch.setattr(parse_now, "parse_vk_and_save", nothing)
    monkeypatch.setattr(parse_now, "parse_rss_and_save", nothing)
    a = admin()
    a.say("/start")
    menu = user_main_msg_id[ADMIN]
    a.say("/parse_now")
    assert ("delete", menu) in a.bot.calls and screen(a)[0].startswith("✅ VK и RSS готово.")


def test_a_failed_rss_check_after_the_admin_left_does_not_wait_for_a_link(monkeypatch):
    """The admin pressed «Главное меню» during the check (no input state now):
    their next message is not taken as an RSS link."""
    import handlers.sources as sources
    from max_api import dispatcher

    async def broken_after_admin_left(url):
        dispatcher._activity[ADMIN] += 1
        return False, "404"
    monkeypatch.setattr(sources, "_validate_rss_url", broken_after_admin_left)
    a = admin()
    a.press("addsrc_city_1")
    a.press("src_type_rss")
    a.say("https://example.com/feed")
    assert get_state(ADMIN) is None
