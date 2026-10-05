"""Deleting a source ends on a screen with a way out, and is logged (#77).

05.10: after "Да, удалить" the bot changed only the text of the message; MAX
kept the old keyboard, so "Да, удалить" / "Нет" stayed on the screen, and an
error there was swallowed. The deletion itself was not logged anywhere. Now
the screen says which source is gone and offers "◀ К источникам" (the city's
list) and "🏠 Главное меню"; a second press while the screen is changing does
nothing; every deletion is one [SOURCE] line in the log.

The whole bot dispatcher, as in production; MAX is faked.
"""
import logging
import sqlite3
import sys
import types

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import db  # noqa: E402
from fakes import ADMIN, Admin, FakeBot, payloads  # noqa: E402
from handlers._kb import MAIN_MENU_TEXT  # noqa: E402

SOURCE = 620


@pytest.fixture
def admin():
    conn = sqlite3.connect(db.db_path)
    conn.execute("INSERT INTO sources (id, folder_id, type, value, name) "
                 "VALUES (?, 1, 'vk', 'https://vk.com/ryazan.town', 'Работа в Рязани')", (SOURCE,))
    conn.execute("INSERT INTO sources (id, folder_id, type, value, name) "
                 "VALUES (621, 1, 'vk', 'https://vk.com/real_ryazan', 'Настоящая Рязань')")
    conn.commit()
    conn.close()
    return Admin(FakeBot(), build=main._build_dispatcher)


def delete(admin):
    admin.press(f"del_source_{SOURCE}")
    admin.press(f"confirm_del_source_{SOURCE}")


def test_deleted_source_screen_has_a_way_out(admin, caplog):
    with caplog.at_level(logging.INFO):
        delete(admin)
    assert db.get_source(SOURCE) is None and db.get_source(621) is not None
    text, buttons = admin.bot.last_screen()
    assert text == "✅ Источник «Работа в Рязани» удалён."
    assert payloads(buttons) == ["src_list_1", "cancel_sources"]
    assert (f"[SOURCE] deleted id={SOURCE} vk https://vk.com/ryazan.town folder=1 by admin={ADMIN}"
            in caplog.text)


def test_second_press_does_nothing(admin, caplog):
    delete(admin)
    edits = len([c for c in admin.bot.calls if c[0] == "edit"])
    with caplog.at_level(logging.INFO):
        admin.press(f"confirm_del_source_{SOURCE}")
    assert len([c for c in admin.bot.calls if c[0] == "edit"]) == edits      # the screen stays
    assert admin.bot.calls[-1][0] == "answer"                                 # the button is answered
    assert f"[SOURCE] delete id={SOURCE}: already deleted" in caplog.text
    assert "Исключение в хэндлере" not in caplog.text


def test_back_to_the_city_sources(admin):
    delete(admin)
    admin.press("src_list_1")
    text, buttons = admin.bot.last_screen()
    assert text.startswith("📡 Источники «Город»") and "src_action_621" in payloads(buttons)
    assert f"src_action_{SOURCE}" not in payloads(buttons)


def test_to_the_main_menu(admin):
    delete(admin)
    admin.press("cancel_sources")
    assert admin.bot.last_screen()[0] == MAIN_MENU_TEXT


def test_failed_screen_edit_is_logged(admin, monkeypatch, caplog):
    admin.press(f"del_source_{SOURCE}")

    async def refuse(*args, **kwargs):
        raise RuntimeError("MAX is down")

    monkeypatch.setattr(admin.bot, "edit_message", refuse)
    with caplog.at_level(logging.INFO):
        admin.press(f"confirm_del_source_{SOURCE}")
        admin.press("src_list_1")
    assert db.get_source(SOURCE) is None                     # deleted anyway
    assert "[DEL_SRC] error: MAX is down" in caplog.text
    assert "[SRC_LIST] error: MAX is down" in caplog.text
