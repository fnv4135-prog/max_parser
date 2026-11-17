"""The address of a source (bots_core.sources, 11.11.2026).

09.11 the customer: in some cities the source link would not open. Those
cities were set up with short entries («+hash», «club123», «name»), and the
screen printed the entry as typed. Now every place parses the address in one
way: the screen shows a full link, the button a short name, the collector the
same key as before; adding refuses another platform's link and a source the
city already has, in any form of writing."""
import main  # noqa: E402
import state
from database import db
from fakes import Admin, FakeBot

ADMIN = 1


def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def screen(a):
    text, buttons = a.bot.last_screen()
    return str(text), buttons


def open_source(a, value, source_type):
    db.add_source(1, source_type, value, value)
    source_id = db.get_sources_by_folder(1)[-1]["id"]
    a.press(f"src_action_{source_id}")
    return screen(a)[0]


def test_short_entries_show_a_full_link():
    a = admin()
    assert "🔗 https://t.me/+51mU9ASrA39jOTQy" in open_source(a, "+51mU9ASrA39jOTQy", "telegram")
    assert "🔗 https://vk.com/club215921691" in open_source(a, "club215921691", "vk")
    assert "🔗 https://t.me/chel_news" in open_source(a, "@chel_news", "telegram")
    assert "🔗 https://t.me/full" in open_source(a, "https://t.me/full", "telegram")


def type_in(a, source_type, value):
    state.user_target_folder[ADMIN] = 1
    state.user_source_type[ADMIN] = source_type
    state.set_state(ADMIN, state.SourceStates.waiting_value)
    a.say(value)
    return screen(a)[0]


def test_adding_confirms_with_the_full_link():
    a = admin()
    text = type_in(a, "vk", "club7")
    assert "✅ Источник добавлен: 📘 VK https://vk.com/club7" in text
    assert [s["value"] for s in db.get_sources_by_folder(1)] == ["club7"]      # stored as typed


def test_the_same_source_in_another_form_is_refused_and_input_waits():
    db.add_source(1, "telegram", "https://t.me/Chel_News", "https://t.me/Chel_News")
    a = admin()
    text = type_in(a, "telegram", "@chel_news")
    assert "уже есть в городе: 1. ✈️ TG Chel_News" in text and "https://t.me/Chel_News" in text
    assert len(db.get_sources_by_folder(1)) == 1
    assert state.get_state(ADMIN) == state.SourceStates.waiting_value      # the next address is awaited
    a.say("@other_news")                       # city and type come from the refused step, not from the test
    assert "Источник добавлен" in screen(a)[0]
    assert [(s["type"], s["value"]) for s in db.get_sources_by_folder(1)] == \
        [("telegram", "https://t.me/Chel_News"), ("telegram", "@other_news")]


def test_the_same_channel_in_another_city_is_fine_and_a_switched_off_one_too():
    folder = db.add_folder("Другой город")
    db.add_source(folder, "telegram", "chel_news", "chel_news")
    off = db.add_source(1, "telegram", "chel_news", "chel_news")
    db.source_refused(off, "VK 15: доступ к стене закрыт", days=1)
    a = admin()
    assert "Источник добавлен" in type_in(a, "telegram", "https://t.me/chel_news")


def test_another_platform_link_is_refused():
    """Source 834 on the server: a Telegram link added as VK."""
    a = admin()
    text = type_in(a, "vk", "https://t.me/rajonka46")
    assert "Это ссылка Telegram, а выбран тип VK" in text
    assert db.get_sources_by_folder(1) == []
    assert state.get_state(ADMIN) == state.SourceStates.waiting_value


def test_invites_differing_by_case_are_two_sources():
    db.add_source(1, "telegram", "+AbCdEfGh123", "+AbCdEfGh123")
    a = admin()
    assert "Источник добавлен" in type_in(a, "telegram", "+abcdefgh123")


def test_not_an_address_is_refused():
    a = admin()
    text = type_in(a, "telegram", "https://t.me/c/123/45")
    assert "Не похоже на адрес Telegram" in text and db.get_sources_by_folder(1) == []


def test_one_invite_in_two_forms_is_one_source():
    db.add_source(1, "telegram", "+AbCdEfGh12", "+AbCdEfGh12")
    a = admin()
    assert "уже есть в городе" in type_in(a, "telegram", "https://t.me/joinchat/AbCdEfGh12")


def test_a_feed_already_there_is_refused_before_it_is_fetched(monkeypatch):
    """The duplicate check comes first: no network check of a feed the city has."""
    from handlers import sources as handler

    async def must_not_fetch(url):
        raise AssertionError("the feed must not be checked over the network")
    monkeypatch.setattr(handler, "_validate_rss_url", must_not_fetch)
    db.add_source(1, "rss", "https://news.example.ru/rss/all.xml", "https://news.example.ru/rss/all.xml")
    a = admin()
    text = type_in(a, "rss", "https://www.news.example.ru/rss/all.xml/")
    assert "уже есть в городе" in text and len(db.get_sources_by_folder(1)) == 1


def test_feed_credentials_are_not_logged(caplog):
    import logging
    caplog.set_level(logging.INFO)
    db.add_source(1, "rss", "https://user:secret@news.example.ru/rss", "https://user:secret@news.example.ru/rss")
    a = admin()
    type_in(a, "rss", "https://user:secret@news.example.ru/rss")
    assert "secret" not in caplog.text and "[SRC]" in caplog.text


def test_a_broken_feed_address_keeps_the_input_waiting():
    """https://[x/rss crashed the add flow before the network check (review of v0.7.0)."""
    a = admin()
    for broken in ("https://[x/rss", "https://[x/feed", "https://[x"):    # /feed: through the RSS normaliser
        text = type_in(a, "rss", broken)
        assert "Не похоже на адрес" in text and db.get_sources_by_folder(1) == []
        assert state.get_state(ADMIN) == state.SourceStates.waiting_value


def test_service_links_are_not_sources():
    a = admin()
    assert "Не похоже на адрес Telegram" in type_in(a, "telegram", "https://t.me/addlist/AbCdEfGh123")
    assert "Не похоже на адрес VK" in type_in(a, "vk", "https://vk.com/id123")
    assert db.get_sources_by_folder(1) == []


def test_every_exit_of_the_add_flow_has_one_name():
    """07.11: a cancel that leads to the main menu is called «◀ Главное меню»."""
    a = admin()
    type_in(a, "telegram", "https://t.me/c/1/2")
    _, rows = screen(a)                                  # inline keyboard: rows of buttons
    assert [b["text"] for row in rows for b in row] == ["◀ Главное меню"]
