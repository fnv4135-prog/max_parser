"""Номера источников (08.11, владелец): сквозные по городу, по времени
добавления; при фильтре VK / TG / RSS номер остаётся тот же; на кнопке -
имя без адреса сайта; на экране источника - «Источник k из N · город»."""
import sys
import types

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import db  # noqa: E402
from fakes import Admin, FakeBot, labels, payloads  # noqa: E402
from handlers.sources import short_name  # noqa: E402


def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def screen(a):
    text, buttons = a.bot.last_screen()
    return str(text), buttons


def city_with_sources():
    """10 источников города 1: VK и TG вперемешку, 1 RSS."""
    for i in range(1, 11):
        if i == 5:
            db.add_source(1, "rss", "https://news.example.ru/rss/all.xml", "https://news.example.ru/rss/all.xml")
        elif i % 2:
            db.add_source(1, "vk", f"https://vk.com/group_{i}", f"https://vk.com/group_{i}")
        else:
            db.add_source(1, "telegram", f"https://t.me/chan_{i}", f"https://t.me/chan_{i}")
    return [s["id"] for s in db.get_sources_by_folder(1)]


def source_buttons(buttons):
    return [b["text"] for row in buttons for b in row if b.get("payload", "").startswith("src_action_")]


def test_numbers_go_through_the_pages():
    city_with_sources()
    a = admin()
    a.press("src_list_1")
    text, buttons = screen(a)
    assert source_buttons(buttons) == ["1. 📘 group_1", "2. ✈️ chan_2", "3. 📘 group_3", "4. ✈️ chan_4",
                                       "5. 📰 news.example.ru", "6. ✈️ chan_6", "7. 📘 group_7"]
    a.press("src_page_1_1_all")
    assert source_buttons(screen(a)[1]) == ["8. ✈️ chan_8", "9. 📘 group_9", "10. ✈️ chan_10"]


def test_a_filter_keeps_the_numbers_and_marks_itself():
    city_with_sources()
    a = admin()
    a.press("src_filter_1_vk")
    buttons = screen(a)[1]
    assert source_buttons(buttons) == ["1. 📘 group_1", "3. 📘 group_3", "7. 📘 group_7", "9. 📘 group_9"]
    assert "✓ VK" in labels(buttons) and "📋 Все" in labels(buttons)


def test_the_source_screen_says_which_one_it_is():
    ids = city_with_sources()
    a = admin()
    a.press(f"src_action_{ids[2]}")
    text, buttons = screen(a)
    assert text.startswith("<b>Источник 3 из 10 · Город</b>") and "📘 VK group_3" in text and "https://vk.com/group_3" in text
    assert "del_source_" + str(ids[2]) in payloads(buttons)


def test_after_a_delete_the_numbers_close_up():
    ids = city_with_sources()
    a = admin()
    a.press(f"confirm_del_source_{ids[0]}")
    a.press("src_list_1")
    assert source_buttons(screen(a)[1])[0] == "1. ✈️ chan_2"


def test_short_names():
    assert short_name({"type": "vk", "name": "https://vk.com/mdk_chelyabinsk"}) == "mdk_chelyabinsk"
    assert short_name({"type": "vk", "name": "https://vk.ru/typical_chelyabinsk/"}) == "typical_chelyabinsk"
    assert short_name({"type": "vk", "name": "https://m.vk.com/club123"}) == "club123"
    assert short_name({"type": "telegram", "name": "@chelyabinsk_news"}) == "chelyabinsk_news"
    assert short_name({"type": "telegram", "name": "https://t.me/s/chel"}) == "chel"
    assert short_name({"type": "vk", "name": "https://vk.com/club1?w=wall-1_2"}) == "club1"
    assert short_name({"type": "rss", "name": "https://news.yandex.ru/search.rss?text=%D0%BF%D0%BE%D0%B6%D0%B0%D1%80"}) \
        == "пожар"
    assert short_name({"type": "rss", "name": "https://user:pw@chel.ru:8080/rss"}) == "chel.ru"
    assert short_name({"type": "rss", "name": "https://www.chel.ru/rss/news.xml"}) == "chel.ru"
    assert short_name({"type": "vk", "name": "https://vk.com/" + "x" * 40}) == "x" * 23 + "…"
    assert short_name({"type": "vk", "name": "", "value": "club7"}) == "club7"
    assert short_name({"type": "vk", "name": "http://www.vk.com/club8"}) == "club8"
    assert short_name({"type": "vk", "name": "https://vk.com/", "value": "https://vk.com/"}) == "https://vk.com/"
