"""Every list of cities looks the same everywhere: 2 columns, one order (06.10).

Each screen used to lay the cities out its own way, so the same list opened
through "Назад" could switch from two columns to one; "План на сегодня" kept
its own order. Now every city screen builds its buttons with handlers/_kb
(city_button, city_kb): two per row, the order of db.get_folders()
(folders.position, cities without one at the bottom in the order they were
added), a short name ("Сыктывкар…"), a count where the screen has one.

The position only orders the buttons. A button carries the folder id, so a
button always opens the city written on it: here positions are shuffled
against ids on purpose, and every button is checked against its own name.

The whole bot dispatcher, as in production; MAX is faked.
"""
import re
import sqlite3
import sys
import types
from datetime import datetime

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
import state  # noqa: E402
from database import db  # noqa: E402
from fakes import ADMIN, Admin, FakeBot  # noqa: E402
from handlers._kb import short_city_name  # noqa: E402

# id: (name, position) - positions shuffled against ids, two cities without one
CITIES = {
    8: ("Казань", 1),
    9: ("Сыктывкар - йозъяс Республики", 2),
    1: ("Великий Новгород", 3),
    4: ("Челябинск", 4),
    5: ("Кемерово | Кузбасс", 5),
    28: ("Калининград", None),
    27: ("Москва 77", None),
}
ORDER = [8, 9, 1, 4, 5, 27, 28]          # by position, then the ones without it by id


@pytest.fixture
def admin():
    conn = sqlite3.connect(db.db_path)
    conn.execute("DELETE FROM folders")
    conn.executemany("INSERT INTO folders (id, name, position) VALUES (?, ?, ?)",
                     [(fid, name, pos) for fid, (name, pos) in CITIES.items()])
    for fid in CITIES:                                   # every city has a channel (for /ad)
        conn.execute("INSERT INTO publish_channels (folder_id, channel_id, channel_name) VALUES (?, ?, ?)",
                     (fid, f"-{fid}00", f"Канал {fid}"))
    conn.commit()
    conn.close()
    for fid in CITIES:
        db.save_autopilot_settings(fid, is_enabled=1, posts_per_day=1, slots=["10:00"])
        db.add_scheduled_post(post_id=None, channel_ids=[f"-{fid}00"], scheduled_at=datetime(2030, 1, 1),
                              text="t", folder_id=fid)
    return Admin(FakeBot(), build=main._build_dispatcher)


def open_post(admin):
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Новость", url="u", author="a", folder_id=1)
    post = db.get_post_by_source_id("vk_-1_1")
    state.user_current_post[ADMIN] = post
    admin.press(f"choose_publish_city|{post['id']}")


def start_ad(admin):
    admin.say("/ad")
    admin.say("Реклама")
    admin.press("ad_media_skip")


# screen: (how to open it, payload of a city button with the folder id in group 1)
SCREENS = {
    "/cities":                    (lambda a: a.say("/cities"), r"city_(\d+)$"),
    "cities: back":               (lambda a: a.press("back_to_cities_main"), r"city_(\d+)$"),
    "/sources":                   (lambda a: a.say("/sources"), r"src_list_(\d+)$"),
    "sources: back":              (lambda a: a.press("back_to_cities_sources"), r"src_list_(\d+)$"),
    "sources: from the menu":     (lambda a: a.press("menu_sources"), r"src_list_(\d+)$"),
    "/add_source":                (lambda a: a.say("/add_source"), r"addsrc_city_(\d+)$"),
    "/channels":                  (lambda a: a.say("/channels"), r"ch_list_(\d+)$"),
    "channels: back":             (lambda a: a.press("back_to_cities_channels"), r"ch_list_(\d+)$"),
    "channels: add":              (lambda a: a.press("menu_add_channel"), r"addch_city_(\d+)$"),
    "/posts":                     (lambda a: a.say("/posts"), r"posts_city\|(\d+)$"),
    "posts: from the menu":       (lambda a: a.press("menu_posts"), r"posts_city\|(\d+)$"),
    "posts: restart":             (lambda a: a.press("restart_posts"), r"posts_city\|(\d+)$"),
    "post: publish to a city":    (open_post, r"pub_city\|(\d+)\|\d+$"),
    "/autopilot":                 (lambda a: a.say("/autopilot"), r"ap_city\|(\d+)$"),
    "autopilot: from the menu":   (lambda a: a.press("menu_autopilot"), r"ap_city\|(\d+)$"),
    "/today":                     (lambda a: a.say("/today"), r"today_plan\|(\d+)$"),
    "today: from the menu":       (lambda a: a.press("menu_today"), r"today_plan\|(\d+)$"),
    "/scheduled":                 (lambda a: a.say("/scheduled"), r"sched_city\|(\d+)$"),
    "scheduled: from the menu":   (lambda a: a.press("menu_scheduled"), r"sched_city\|(\d+)$"),
    "scheduled: back":            (lambda a: a.press("sched_back_to_cities"), r"sched_city\|(\d+)$"),
    "/ad: cities":                (start_ad, r"ad_city\|(\d+)$"),
}


def city_rows(admin, pattern):
    _, buttons = admin.bot.last_screen()
    rows = []
    for row in buttons:
        cities = [(int(m.group(1)), b["text"]) for b in row if (m := re.search(pattern, b["payload"]))]
        if cities:
            assert len(cities) == len(row), f"a city shares a row with another button: {row}"
            rows.append(cities)
    return rows


@pytest.mark.parametrize("screen", SCREENS, ids=list(SCREENS))
def test_city_screen(admin, screen, caplog):
    open_screen, pattern = SCREENS[screen]
    open_screen(admin)
    rows = city_rows(admin, pattern)
    cities = [city for row in rows for city in row]

    assert [fid for fid, _ in cities] == ORDER                         # one order everywhere
    assert [len(row) for row in rows] == [2, 2, 2, 1]                  # two columns, the odd one last
    for fid, label in cities:                                          # the button opens its own city
        assert short_city_name(CITIES[fid][0]) in label, (fid, label)
    assert "Исключение в хэндлере" not in caplog.text


def test_short_names():
    assert short_city_name("Сыктывкар - йозъяс Республики") == "Сыктывкар…"
    assert short_city_name("Кемерово | Кузбасс") == "Кемерово…"
    assert short_city_name("ХМАО — Югра") == "ХМАО…"
    assert short_city_name("Великий Новгород") == "Великий Новгород"           # 16, the longest plain one
    assert short_city_name("Санкт-Петербург и область") == "Санкт-Петербург…"
    assert short_city_name("Москва 77") == "Москва 77"


def test_counts_where_the_screen_has_them(admin):
    admin.say("/today")
    _, buttons = admin.bot.last_screen()
    assert buttons[0][0]["text"] == "Казань (1)"                       # no "постов"
    admin.say("/scheduled")
    _, buttons = admin.bot.last_screen()
    assert buttons[0][1]["text"] == "Сыктывкар… (1)"


def test_new_city_goes_to_the_bottom(admin):
    admin.say("/cities")
    admin.press("add_city")
    admin.say("Омск")
    admin.say("/cities")
    rows = city_rows(admin, r"city_(\d+)$")
    assert rows[-1][-1][1] == "Омск"
