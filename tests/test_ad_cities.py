"""/ad: several cities at once, picked with checkmarks (issue #40).

Cities and channels are picked the same way: nothing is checked at first,
the admin checks what is needed and presses "Далее". "Выбрать все" checks
everything on the screen, pressed again it clears.
"""
import sqlite3
from datetime import datetime

import pytest

import handlers.ad as ad
from fakes import Admin, FakeBot, labels, payloads, set_msk_now


@pytest.fixture(autouse=True)
def three_cities():
    """Город (id 1) from conftest with two channels, Второй город with one,
    Пустой город without channels."""
    conn = sqlite3.connect(ad.db.db_path)
    conn.execute("INSERT INTO folders (id, name) VALUES (2, 'Второй город'), (3, 'Пустой город')")
    conn.execute(
        "INSERT INTO publish_channels (folder_id, channel_id, channel_name, signature) "
        "VALUES (2, '-601', 'Канал В', NULL)"
    )
    conn.commit()
    conn.close()


@pytest.fixture
def admin():
    admin = Admin(FakeBot())
    admin.say("/ad")
    admin.say("Реклама")
    admin.press("ad_media_skip")
    return admin


def test_cities_start_unchecked_and_skip_cities_without_channels(admin):
    text, buttons = admin.bot.last_screen()
    assert text == ad.CITIES_PROMPT
    assert labels(buttons) == ["Город", "Второй город", "Выбрать все", "Далее", "Отмена"]
    assert "ad_city|3" not in payloads(buttons)


def test_two_cities_then_channels_of_both(admin):
    admin.press("ad_city|2")                       # clicked in the reverse of screen order
    admin.press("ad_city|1")
    _, buttons = admin.bot.last_screen()
    assert labels(buttons)[:2] == ["✓ Город", "✓ Второй город"]
    admin.press("ad_cities_done")

    text, buttons = admin.bot.last_screen()
    assert text == ad.CHANNELS_PROMPT
    # grouped by city in screen order (Город, then Второй город), not by click order
    assert labels(buttons) == ["Канал А", "Канал Б", "Канал В", "Выбрать все", "Далее", "Назад", "Отмена"]

    admin.press("ad_toggle|-501")
    admin.press("ad_toggle|-601")
    admin.press("ad_channels_done")
    admin.press("ad_preview")
    admin.press("ad_publish_now")
    assert len(admin.bot.sends_to(-501)) == 1
    assert len(admin.bot.sends_to(-601)) == 1
    assert not admin.bot.sends_to(-502)


def test_select_all_and_clear_all(admin):
    admin.press("ad_city|all")
    _, buttons = admin.bot.last_screen()
    assert labels(buttons)[:3] == ["✓ Город", "✓ Второй город", "Снять все"]
    admin.press("ad_cities_done")
    admin.press("ad_toggle|all")
    _, buttons = admin.bot.last_screen()
    assert labels(buttons)[:4] == ["✓ Канал А", "✓ Канал Б", "✓ Канал В", "Снять все"]
    admin.press("ad_toggle|all")
    _, buttons = admin.bot.last_screen()
    assert labels(buttons)[:4] == ["Канал А", "Канал Б", "Канал В", "Выбрать все"]


def test_unchecking_a_city_drops_its_channels(admin):
    admin.press("ad_city|1")
    admin.press("ad_city|2")
    admin.press("ad_cities_done")
    admin.press("ad_toggle|-501")
    admin.press("ad_toggle|-601")
    admin.press("ad_back|cities")        # back from channels to cities
    admin.press("ad_city|2")             # uncheck Второй город
    admin.press("ad_cities_done")
    _, buttons = admin.bot.last_screen()
    assert labels(buttons)[:2] == ["✓ Канал А", "Канал Б"]
    assert "ad_toggle|-601" not in payloads(buttons)
    admin.press("ad_channels_done")
    admin.press("ad_preview")
    admin.press("ad_publish_now")
    assert len(admin.bot.sends_to(-501)) == 1
    assert not admin.bot.sends_to(-601)     # hidden from the screen and not sent either


def test_next_needs_a_choice(admin):
    admin.press("ad_cities_done")
    assert "Отметьте хотя бы один город." in admin.bot.answers()
    admin.press("ad_city|1")
    admin.press("ad_cities_done")
    admin.press("ad_channels_done")
    assert "Выберите хотя бы один канал." in admin.bot.answers()


def test_scheduled_rows_keep_each_channel_city(admin, monkeypatch):
    set_msk_now(monkeypatch, datetime(2026, 9, 30, 12, 0))
    admin.press("ad_city|all")
    admin.press("ad_cities_done")
    admin.press("ad_toggle|-501")
    admin.press("ad_toggle|-601")
    admin.press("ad_channels_done")
    admin.press("ad_preview")
    admin.press("ad_schedule")
    admin.press("ad_date|2026-10-05")
    admin.press("ad_hour|15")
    admin.press("ad_min|30")
    admin.press("ad_confirm")
    conn = sqlite3.connect(ad.db.db_path)
    rows = conn.execute("SELECT channel_ids, folder_id FROM scheduled_posts ORDER BY id").fetchall()
    conn.close()
    assert sorted(rows) == [('["-501"]', 1), ('["-601"]', 2)]


@pytest.mark.parametrize("count", [1, 21, 26, 27, 60, 182])
def test_pick_screen_fits_max_keyboard_limits(count):
    """MAX: at most 30 rows, 7 buttons per row, 210 buttons."""
    items = [(i, f"Город {i}") for i in range(count)]
    rows = ad._pick_kb(items, set(), "ad_city", "ad_cities_done", "ad_back|cities")
    assert len(rows) <= 30
    assert all(len(r) <= 7 for r in rows)
    assert sum(len(r) for r in rows) <= 210
    assert [b["payload"] for r in rows for b in r][:count] == [f"ad_city|{i}" for i in range(count)]
