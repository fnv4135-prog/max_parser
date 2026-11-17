"""Source health (17.11.2026, #23 parts 2 and 3).

The audit of 727 sources found: in every city only the first 20 VK and the
first 20 Telegram sources were ever read; a single VK refusal switched a group
off for good (09.11, three open groups within 18 minutes); switched-off sources
were invisible to admins; and every VK source cost two requests a cycle.

Now: a queue in the database (who waited longest goes first, 20 per type and
city), a VK refusal switches a source off only on its third day, with the
reason; admins see the switched-off ones and can enable or delete them; the
VK group number comes from the core's shared book."""
import asyncio
import logging
import sqlite3
from datetime import datetime

import pytest

import main  # noqa: E402
from bots_core import vk_identity
from database import db
from fakes import Admin, FakeBot
from parsers.vk_parser import VKParser
from utils import clock

DAY = datetime(2026, 11, 17, 10, 0)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def today(monkeypatch):
    """clock.utc_now() for the database: today(day=...) moves it."""
    moment = {"now": DAY}
    monkeypatch.setattr(clock, "utc_now", lambda: moment["now"])

    def move(**kwargs):
        moment["now"] = moment["now"].replace(**kwargs)
    return move


def row(source_id):
    return db.get_source(source_id)


# --- the queue ---------------------------------------------------------------------------------

def add(folder, kind, n, start=0):
    return [db.add_source(folder, kind, f"chan{folder}_{i}", f"chan{folder}_{i}") for i in range(start, start + n)]


def test_a_city_with_more_than_20_gets_the_rest_next_cycle(today):
    ids = add(1, "telegram", 25)
    first = [s["id"] for s in db.sources_to_read("telegram", 20)]
    assert first == ids[:20]                                     # never read: by the order added
    for source_id in first:
        db.mark_source_read(source_id)
    today(minute=30)
    second = [s["id"] for s in db.sources_to_read("telegram", 20)]
    assert second[:5] == ids[20:]                                # the five never read come first
    assert second[5:] == ids[:15]                                # then those read longest ago


def test_a_source_not_reached_stays_first(today):
    ids = add(1, "vk", 22)
    for source_id in ids[:19]:                                   # the cycle ran out before the 20th
        db.mark_source_read(source_id)
    assert [s["id"] for s in db.sources_to_read("vk", 20)][:3] == [ids[19], ids[20], ids[21]]


def test_cities_take_turns_and_types_and_switched_off_ones_are_apart():
    other = db.add_folder("Другой")
    a = add(1, "telegram", 2)
    b = add(other, "telegram", 2)
    vk = db.add_source(1, "vk", "club1", "club1")
    off = db.add_source(1, "telegram", "gone", "gone")
    db.source_refused(off, "x", days=1)
    picked = [s["id"] for s in db.sources_to_read("telegram", 20)]
    assert picked == [a[0], b[0], a[1], b[1]]
    assert vk not in picked and off not in picked


def test_a_new_source_jumps_the_queue(today):
    ids = add(1, "vk", 21)
    for source_id in ids:
        db.mark_source_read(source_id)
    new = db.add_source(1, "vk", "fresh", "fresh")
    assert db.sources_to_read("vk", 20)[0]["id"] == new


# --- a refusal counts days, not refusals ---------------------------------------------------

def test_vk_refusal_switches_off_only_on_the_third_day(today):
    sid = db.add_source(1, "vk", "club5", "club5")
    assert db.source_refused(sid, "VK 15: доступ к стене закрыт", 3) == (1, False)
    today(hour=11)
    assert db.source_refused(sid, "VK 15: доступ к стене закрыт", 3) == (1, False)     # same day: once
    today(day=18)
    assert db.source_refused(sid, "VK 15: доступ к стене закрыт", 3) == (2, False)
    today(day=19)
    assert db.source_refused(sid, "VK 15: доступ к стене закрыт", 3) == (3, True)
    source = row(sid)
    assert source["is_active"] == 0 and source["disabled_reason"] == "VK 15: доступ к стене закрыт"
    assert source["disabled_at"] == "2026-11-19 11:00:00"
    today(day=20)
    assert db.source_refused(sid, "other", 3) == (4, False)      # already off: switched off once, reason kept
    assert row(sid)["disabled_reason"] == "VK 15: доступ к стене закрыт"


def test_an_answer_starts_the_count_again(today):
    sid = db.add_source(1, "vk", "club5", "club5")
    db.source_refused(sid, "r", 3)
    today(day=18)
    db.source_refused(sid, "r", 3)
    db.source_answered(sid)
    for day in (19, 20):
        today(day=day)
        assert db.source_refused(sid, "r", 3)[1] is False
    today(day=21)
    assert db.source_refused(sid, "r", 3) == (3, True)


def test_enable_clears_the_reason_and_puts_it_first(today):
    sid = db.add_source(1, "vk", "club5", "club5")
    db.mark_source_read(sid)
    db.source_refused(sid, "r", 1)
    assert db.enable_source(sid) is True
    assert db.enable_source(sid) is False                        # already on
    source = row(sid)
    assert (source["is_active"], source["error_count"], source["last_error_on"], source["disabled_at"],
            source["disabled_reason"], source["last_read_at"]) == (1, 0, None, None, None, None)


# --- the VK job ---------------------------------------------------------------------------------

class FakeParser:
    results = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get_wall_posts(self, value, count=20):
        return FakeParser.results.pop(0)


@pytest.fixture
def vk_cycle(monkeypatch, today):
    import scheduler.jobs as jobs

    async def no_sleep(*_):
        return None
    monkeypatch.setenv("VK_TOKEN", "token")
    monkeypatch.setattr(jobs, "VKParser", FakeParser)
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)

    def cycle(*results):
        FakeParser.results = list(results)
        run(jobs.parse_vk_and_save())
    return cycle


def test_the_job_switches_a_refusing_group_off_on_day_three(vk_cycle, today, caplog):
    caplog.set_level(logging.WARNING)
    sid = db.add_source(1, "vk", "club5", "club5")
    vk_cycle(([], 15))
    assert "VK [15] club5 (folder=1) — отказ, день 1 из 3" in caplog.text and row(sid)["is_active"] == 1
    assert row(sid)["last_read_at"] is not None                  # VK answered: the source goes to the back
    today(day=18)
    vk_cycle(([], 100))
    today(day=19)
    caplog.clear()
    vk_cycle(([], 15))
    assert "VK [15] club5 (folder=1) — деактивируем: отказ 3-й день" in caplog.text
    assert row(sid)["is_active"] == 0 and row(sid)["disabled_reason"] == "VK 15: доступ к стене закрыт"


@pytest.mark.parametrize("failure", ["network", 6, 9, 29])
def test_a_source_vk_did_not_answer_about_stays_first(vk_cycle, failure):
    sid = db.add_source(1, "vk", "club5", "club5")
    vk_cycle(([], failure))
    assert row(sid)["last_read_at"] is None and row(sid)["error_count"] == 0


def test_a_read_group_goes_to_the_back_and_its_refusals_reset(vk_cycle, today):
    sid = db.add_source(1, "vk", "club5", "club5")
    vk_cycle(([], 15))
    today(day=18)
    vk_cycle(([], None))
    assert row(sid)["error_count"] == 0 and row(sid)["last_read_at"] == "2026-11-18 10:00:00"


def test_the_job_reads_20_per_city_and_the_rest_next_time(vk_cycle, today):
    ids = add(1, "vk", 22)
    vk_cycle(*[([], None)] * 22)                                 # VK would answer for all 22
    assert [row(i)["last_read_at"] is not None for i in ids] == [True] * 20 + [False] * 2
    today(hour=11)
    vk_cycle(*[([], None)] * 22)
    assert row(ids[20])["last_read_at"] == row(ids[21])["last_read_at"] == "2026-11-17 11:00:00"


# --- the Telegram job ----------------------------------------------------------------------

def test_telegram_marks_only_what_telegram_answered_about(monkeypatch, today):
    import scheduler.jobs as jobs
    outcomes = {"chan1_0": "ok", "chan1_1": "dead", "chan1_2": "network", "chan1_3": "waiting"}
    ids = add(1, "telegram", 4)

    class Parser:
        def __init__(self, *args, **kwargs):
            from types import SimpleNamespace
            self.outcome = None
            self.built = []
            self.stats = SimpleNamespace(**{k: 0 for k in ("messages", "known", "photo_count", "photo_seconds",
                                                             "video_count", "video_seconds")})
            self.intake = SimpleNamespace(folder_id=None, note=lambda *_: None, line=lambda: "", stop_hits={})
            self.video_stats = SimpleNamespace(line=lambda: None)
            self.invite_outcomes = {}
            self.videos_on = True

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get_channel_posts(self, value, limit=20):
            self.outcome = outcomes[value]
            return [], False

    async def no_sleep(*_):
        return None
    for name in ("TG_API_ID", "TG_API_HASH", "TG_PHONE"):
        monkeypatch.setenv(name, "1")
    monkeypatch.setattr(jobs, "TelegramParser", Parser)
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(jobs, "get_bot", lambda: object())
    monkeypatch.setattr(jobs, "_tg_cycle_line", lambda *a: "[TG_CYCLE] test")
    run(jobs.parse_telegram_and_save())
    assert [row(i)["last_read_at"] is not None for i in ids] == [True, True, False, False]


# --- the VK group number from the core's shared book --------------------------------------

class FakeVK:
    def __init__(self, groups, wall):
        self.groups, self.wall, self.calls = list(groups), list(wall), []

    def get(self, url, params=None, timeout=None):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, dict(params or {}).get("owner_id")))
        replies = self.groups if method == "groups.getById" else self.wall
        return _Reply(replies.pop(0))


class _Reply:
    def __init__(self, reply):
        self.reply = reply

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self.reply


WALL = {"response": {"count": 1, "items": [{"id": 7, "owner_id": -42, "date": 1759300000, "text": "Пожар"}]}}


def wall_posts(vk, value="club42"):
    parser = VKParser("token")
    parser.session = vk
    return run(parser.get_wall_posts(value))


def test_a_known_group_costs_one_request():
    vk_identity.save_resolved_group("club42", 42, "Новости города", "news_parser")
    vk = FakeVK([], [WALL])
    posts, err = wall_posts(vk)
    assert err is None and posts[0].author == "Новости города"
    assert vk.calls == [("wall.get", -42)]


def test_a_new_group_is_written_to_the_book():
    vk = FakeVK([{"response": [{"id": 42, "name": "Новости"}]}], [WALL])
    wall_posts(vk)
    assert vk_identity.get_cached_group("CLUB42") == vk_identity.CachedGroup(42, "Новости")


def test_a_refusal_with_a_known_number_asks_vk_about_the_name_again():
    """The short name may now belong to another group: a refusal counts only
    after VK confirms the name."""
    vk_identity.save_resolved_group("city_news", 41, "Старое", "news_parser")
    moved = {"response": {"count": 1, "items": [{"id": 3, "owner_id": -42, "date": 1759300000, "text": "Новость"}]}}
    vk = FakeVK([{"response": [{"id": 42, "name": "Новое"}]}], [{"error": {"error_code": 15}}, moved])
    posts, err = wall_posts(vk, "city_news")
    assert err is None and posts[0].post_id == "vk_-42_3"
    assert vk.calls == [("wall.get", -41), ("groups.getById", None), ("wall.get", -42)]
    assert vk_identity.get_cached_group("city_news").group_id == 42


def test_a_refusal_confirmed_by_vk_is_passed_up():
    vk_identity.save_resolved_group("closed", 42, "Закрытая", "news_parser")
    vk = FakeVK([{"response": [{"id": 42, "name": "Закрытая"}]}], [{"error": {"error_code": 15}}])
    assert wall_posts(vk, "closed") == ([], 15)
    vk = FakeVK([{"error": {"error_code": 100}}], [{"error": {"error_code": 100}}])
    vk_identity.save_resolved_group("gone", 43, "Ушла", "news_parser")
    assert wall_posts(vk, "gone") == ([], 100)


# --- admins see the switched-off ones ----------------------------------------------------------

def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def screen(a):
    text, rows = a.bot.last_screen()
    return str(text), [b["text"] for r in rows for b in r], rows


def test_switched_off_sources_have_their_own_list_and_numbers_stay(today):
    on = db.add_source(1, "vk", "club1", "club1")
    off = db.add_source(1, "vk", "https://vk.com/closed_one", "https://vk.com/closed_one")
    db.source_refused(off, "VK 15: доступ к стене закрыт", 1)
    later = db.add_source(1, "telegram", "chel_news", "chel_news")
    a = admin()
    a.press("src_list_1")
    text, buttons, _ = screen(a)
    assert "1. 📘 club1" in buttons and "2. ✈️ chel_news" in buttons      # numbers of the switched-on only
    assert "⛔ Выключенные (1)" in buttons
    a.press("src_off_1_0")
    text, buttons, _ = screen(a)
    assert "⛔ Выключенные источники" in text and "📘 closed_one" in buttons
    a.press(f"src_action_{off}")
    text, buttons, _ = screen(a)
    assert "⛔ Выключен" in text and "17.11.2026: VK 15: доступ к стене закрыт" in text
    assert "🔗 https://vk.com/closed_one" in text
    assert buttons[:2] == ["✅ Включить", "🗑 Удалить источник"]
    a.press(f"src_on_{off}")
    text, buttons, _ = screen(a)
    assert text.startswith("✅ Включён: closed_one") and "⛔ Выключенные" not in " ".join(buttons)
    assert "📡 Источники «" in text                              # none left: back to the city's list
    assert row(off)["is_active"] == 1 and row(on)["is_active"] == 1 and row(later)["is_active"] == 1


def test_an_old_switched_off_source_says_its_reason_is_unknown():
    off = db.add_source(1, "telegram", "+AbCdEfGh123", "+AbCdEfGh123")
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE sources SET is_active = 0 WHERE id = ?", (off,))      # switched off before 17.11
    conn.commit()
    conn.close()
    a = admin()
    a.press(f"src_action_{off}")
    assert "причина не записана" in screen(a)[0]


def test_a_switched_off_source_can_be_deleted():
    off = db.add_source(1, "vk", "club9", "club9")
    db.source_refused(off, "r", 1)
    a = admin()
    a.press(f"del_source_{off}")
    assert "Удалить источник «club9»" in screen(a)[0]
    a.press(f"confirm_del_source_{off}")
    assert "удалён" in screen(a)[0] and row(off) is None


def test_the_switched_off_list_pages():
    for i in range(9):
        db.source_refused(db.add_source(1, "vk", f"club{i}", f"club{i}"), "r", 1)
    a = admin()
    a.press("src_off_1_0")
    text, buttons, _ = screen(a)
    assert "стр. 1/2" in text and "2 ▶" in buttons and len([b for b in buttons if b.startswith("📘")]) == 7
    a.press("src_off_1_1")
    text, buttons, _ = screen(a)
    assert len([b for b in buttons if b.startswith("📘")]) == 2
    assert "◀ 1" in buttons and not any(b.endswith("▶") for b in buttons)     # the last page


def test_deleting_a_switched_off_source_returns_to_their_list():
    first = db.add_source(1, "vk", "club8", "club8")
    second = db.add_source(1, "vk", "club9", "club9")
    for sid in (first, second):
        db.source_refused(sid, "r", 1)
    a = admin()
    a.press(f"confirm_del_source_{second}")
    text, buttons, _ = screen(a)
    assert text.startswith("✅ Источник «club9» удалён.") and "⛔ Выключенные источники" in text
    assert "📘 club8" in buttons


def test_the_date_is_moscow_time(today):
    sid = db.add_source(1, "vk", "club8", "club8")
    today(hour=22, minute=30)                                    # 01:30 on 18.11 in Moscow
    db.source_refused(sid, "VK 15: доступ к стене закрыт", 1)
    a = admin()
    a.press(f"src_action_{sid}")
    assert "18.11.2026: VK 15" in screen(a)[0]


def test_back_and_enable_keep_the_page():
    ids = [db.add_source(1, "vk", f"club{i}", f"club{i}") for i in range(9)]
    for sid in ids:
        db.source_refused(sid, "r", 1)
    a = admin()
    a.press("src_off_1_1")
    _, _, rows = screen(a)
    payload = next(b["payload"] for r in rows for b in r if b["text"] == "📘 club8")
    a.press(payload)
    _, _, rows = screen(a)
    payloads = [b["payload"] for r in rows for b in r]
    assert "src_off_1_1" in payloads and f"src_on_{ids[8]}_1" in payloads
    a.press(f"src_on_{ids[7]}_1")
    text, buttons, _ = screen(a)
    assert "стр. 2/2" in text and "📘 club8" in buttons


def test_a_cancelled_or_done_delete_keeps_the_page():
    ids = [db.add_source(1, "vk", f"club{i}", f"club{i}") for i in range(10)]
    for sid in ids:
        db.source_refused(sid, "r", 1)
    a = admin()
    a.press(f"del_source_{ids[8]}_1")
    _, _, rows = screen(a)
    assert [b["payload"] for r in rows for b in r] == [f"confirm_del_source_{ids[8]}_1", f"src_action_{ids[8]}_1"]
    a.press(f"confirm_del_source_{ids[8]}_1")
    text, buttons, _ = screen(a)
    assert text.startswith("✅ Источник «club8» удалён.") and "стр. 2/2" in text and "📘 club9" in buttons
