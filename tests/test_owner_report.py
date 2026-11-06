"""Мониторинг для владельца в MAX (#16, решение 07.11).

One message in the owner's dialog: the day's summary at 09:00 Vladivostok
(a new message, the old one goes, the counters start again), during the day
(09-21 Vladivostok) the same message is edited when signals were added, at
most every 5 minutes; at night it is left alone. Signals are log lines; a
collection cycle that has not finished for 2 hours and an empty plan for
tomorrow are found by the watcher. "Подробно" pages the full daily check in
the same message.
"""
import asyncio
import logging
import sys
import types
from datetime import datetime, timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import db  # noqa: E402
from fakes import ADMIN, Admin, FakeBot, labels, payloads, set_msk_now  # noqa: E402
from scheduler import owner_report  # noqa: E402
from utils import clock  # noqa: E402

DAY = datetime(2026, 11, 7, 8, 0)          # МСК; 15:00 во Владивостоке
NIGHT = datetime(2026, 11, 7, 16, 0)       # 23:00 во Владивостоке


@pytest.fixture
def owner(monkeypatch):
    """ADMIN is the owner; the bot is a FakeBot; the log handler is on."""
    import handlers._kb as kb
    monkeypatch.setattr(owner_report, "OWNER_IDS", [ADMIN])
    monkeypatch.setattr(kb, "OWNER_IDS", [ADMIN])
    monkeypatch.delenv("OWNER_ALERTS", raising=False)
    bot = FakeBot()
    monkeypatch.setattr(owner_report, "get_bot", lambda: bot)
    handler = owner_report.AlertHandler(level=logging.INFO)
    root = logging.getLogger()
    root.addHandler(handler)
    level = root.level
    root.setLevel(logging.INFO)
    yield bot
    root.removeHandler(handler)
    root.setLevel(level)


def sent(bot):
    return [c for c in bot.calls if c[0] == "send_user"]


def edits(bot):
    return [c for c in bot.calls if c[0] == "edit"]


def tick():
    asyncio.run(owner_report.tick())


def record(message, level=logging.INFO, name="scheduler.delivery", exc=False):
    rec = logging.LogRecord(name, level, __file__, 1, message, None, None)
    if exc:
        try:
            raise ValueError("x")
        except ValueError:
            rec.exc_info = sys.exc_info()
    return rec


# --- what is a signal -------------------------------------------------------------

@pytest.mark.parametrize("message, level, exc, kind", [
    ("[SCHED] пост id=5 НЕ ДОСТАВЛЕН ни в один из 2 каналов (попыток 3, итог failed): 503", logging.ERROR, False,
     "delivery"),
    ("[SCHED] слот id=5 доставлен частично: 1/2 каналов, попыток 3: 503", logging.ERROR, False, "delivery"),
    ("[SCHED_MISSED] слот id=5 город=1 на 2026-11-07 05:00 опоздал", logging.WARNING, False, "delivery"),
    ("VK [15] club1 (folder=1) — деактивируем", logging.WARNING, False, "source_off"),
    ("[RSS] Источник https://x деактивирован после 5 ошибок", logging.WARNING, False, "source_off"),
    ("[AI-фильтр] план [Город]: модели не ответили, 3 поста", logging.WARNING, False, "ai_down"),
    ("Планировщик запущен", logging.INFO, False, "start"),
    ("[POSTS] Ошибка в cmd_posts: boom", logging.ERROR, True, "error"),
    ("[CIRCUIT BREAKER] vk OPEN", logging.CRITICAL, False, "error"),
    ("VK API error: server closed the connection", logging.ERROR, False, None),       # chronic noise, no trace
    ("[SCHED] слот id=5 уже не ждёт отправки - пропускаем", logging.INFO, False, None),
])
def test_signals_are_the_log_lines_that_need_a_person(message, level, exc, kind):
    found = owner_report.classify(record(message, level, exc=exc))
    assert (found[0] if found else None) == kind


def test_the_end_of_a_collection_cycle_is_remembered_not_reported():
    assert owner_report.classify(record("VK готово. Добавлено: 5")) == ("cycle", "VK")
    assert owner_report.classify(record("Telegram готово. Добавлено: 1")) == ("cycle", "Telegram")
    assert owner_report.classify(record("[OWNER_REPORT] x", logging.CRITICAL, name=owner_report.__name__)) is None


def test_a_lost_slot_is_shown_with_its_city_and_time(owner, monkeypatch):
    set_msk_now(monkeypatch, DAY)
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Новость", url="u", author="a", folder_id=1)
    sid = db.add_scheduled_post(post_id=db.get_post_by_source_id("vk_-1_1")["id"], channel_ids=["-501"], text="t",
                                folder_id=1, scheduled_at=clock.msk_to_utc(datetime(2026, 11, 7, 7, 0)))
    assert db.claim_slot(sid, clock.utc_now())
    db.finish_slot(sid, "failed", "503 service.unavailable")
    logging.getLogger("scheduler.delivery").error(f"[SCHED] пост id={sid} НЕ ДОСТАВЛЕН ни в один из 1 каналов")
    logging.getLogger("scheduler.delivery").error(f"[SCHED] пост id={sid} НЕ ДОСТАВЛЕН ни в один из 1 каналов")
    assert owner_report.flush() == 2
    alert = db.owner_alerts()["delivery"]
    assert alert["count"] == 2 and alert["detail"].startswith("Город, слот 07:00 МСК: failed - 503")


# --- the message ------------------------------------------------------------------

def test_the_first_tick_of_the_day_shows_the_message_then_edits_it_every_5_minutes(owner, monkeypatch):
    set_msk_now(monkeypatch, DAY)
    tick()
    [first] = sent(owner)
    assert first[1] == ADMIN and first[5] is True and "✅ Сигналов нет" in first[2]
    assert labels(first[3][0]["payload"]["buttons"]) == ["Подробно"]
    logging.getLogger("parsers").warning("VK [15] club1 (folder=1) — деактивируем")
    set_msk_now(monkeypatch, DAY + timedelta(minutes=2))
    tick()
    assert edits(owner) == []                                              # not 5 minutes yet
    set_msk_now(monkeypatch, DAY + timedelta(minutes=5))
    tick()
    [edit] = edits(owner)
    assert edit[1] == first[4] and "🔌 Отключился источник: 1 - последний 15:00" in edit[2]
    set_msk_now(monkeypatch, DAY + timedelta(minutes=20))
    tick()
    assert len(edits(owner)) == 1 and len(sent(owner)) == 1               # nothing new - no edit


def test_at_night_the_message_is_left_alone(owner, monkeypatch):
    set_msk_now(monkeypatch, DAY)
    tick()
    set_msk_now(monkeypatch, NIGHT)
    logging.getLogger("scheduler.delivery").error("[SCHED] пост id=999 НЕ ДОСТАВЛЕН ни в один из 1 каналов")
    tick()
    assert edits(owner) == [] and len(sent(owner)) == 1
    assert db.owner_alerts()["delivery"]["count"] == 1                    # counted, shown in the morning


def test_the_morning_summary_replaces_the_message_and_starts_the_counts_again(owner, monkeypatch):
    set_msk_now(monkeypatch, DAY)
    tick()
    old = sent(owner)[0][4]
    logging.getLogger("x").critical("[CIRCUIT BREAKER] vk OPEN")
    owner_report.flush()
    set_msk_now(monkeypatch, datetime(2026, 11, 8, 2, 0))                  # 09:00 во Владивостоке
    asyncio.run(owner_report.daily())
    summary = sent(owner)[-1]
    assert summary[5] is True and ("delete", old) in owner.calls
    assert summary[2].startswith("📊 Сводка за сутки до 08.11 09:00 (Владивосток)")
    assert "Доставка: ушло 0" in summary[2] and "Сбор: VK 0, Telegram 0 циклов из 24" in summary[2]
    assert "Сигналы за сутки:\n❗ Ошибка с трассировкой или CRITICAL: 1 - последний 07.11 15:00, " \
           "[CIRCUIT BREAKER] vk OPEN" in summary[2]                     # the night's signals are not lost
    assert "Сейчас (с 08.11 09:00):" in summary[2] and "✅ Сигналов нет" in summary[2]
    assert db.owner_alerts() == {} and db.get_bot_message(owner_report.key(ADMIN))["message_id"] == summary[4]


def test_a_night_start_sends_quietly(owner, monkeypatch):
    """No message yet (a new install) at night: it comes without a push."""
    set_msk_now(monkeypatch, NIGHT)
    asyncio.run(owner_report.daily())                                     # e.g. sent by hand at night
    assert sent(owner)[-1][5] is False


def test_switched_off_with_owner_alerts_0(owner, monkeypatch):
    monkeypatch.setenv("OWNER_ALERTS", "0")
    set_msk_now(monkeypatch, DAY)
    tick()
    asyncio.run(owner_report.daily())
    assert sent(owner) == []


# --- the watcher ------------------------------------------------------------------

def test_a_cycle_that_does_not_finish_for_2_hours_is_a_signal_once_an_hour(owner, monkeypatch):
    set_msk_now(monkeypatch, DAY)
    db.add_source(1, "vk", "club1", "club1")
    db.add_source(1, "telegram", "chan", "chan")
    owner_report.install()                                                # the clock starts at the bot's start
    logging.getLogger("scheduler.jobs").info("Telegram готово. Добавлено: 1")
    set_msk_now(monkeypatch, DAY + timedelta(hours=1, minutes=59))
    tick()
    assert "collection" not in db.owner_alerts()
    set_msk_now(monkeypatch, DAY + timedelta(hours=2, minutes=1))
    tick()
    alert = db.owner_alerts()["collection"]
    assert alert["count"] == 2 and "последний цикл кончился 07.11 15:00" in alert["detail"]   # VK and Telegram
    set_msk_now(monkeypatch, DAY + timedelta(hours=2, minutes=30))
    tick()
    assert db.owner_alerts()["collection"]["count"] == 2
    logging.getLogger("scheduler.jobs").info("VK готово. Добавлено: 3")
    logging.getLogger("scheduler.jobs").info("Telegram готово. Добавлено: 3")
    set_msk_now(monkeypatch, DAY + timedelta(hours=4))
    tick()
    assert db.owner_alerts()["collection"]["count"] == 2                  # cycles are back
    logging.getLogger().removeHandler(owner_report._handler)
    owner_report._handler = None


def test_an_empty_plan_for_tomorrow_is_a_signal(owner, monkeypatch):
    set_msk_now(monkeypatch, datetime(2026, 11, 7, 20, 0))
    db.add_folder("Казань")
    db.add_folder("Без автопилота")                                       # no plan at all: not a signal
    kazan = [f for f in db.get_folders() if f["name"] == "Казань"][0]["id"]
    for folder_id in (1, kazan):
        db.save_autopilot_settings(folder_id, is_enabled=1)
    off = [f for f in db.get_folders() if f["name"] == "Без автопилота"][0]["id"]
    db.save_autopilot_settings(off, is_enabled=0)
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Новость", url="u", author="a", folder_id=1)
    db.add_scheduled_post(post_id=db.get_post_by_source_id("vk_-1_1")["id"], channel_ids=["-501"], text="t",
                          folder_id=1, scheduled_at=clock.msk_to_utc(datetime(2026, 11, 8, 10, 0)))
    asyncio.run(owner_report.check_tomorrow_plan())
    assert db.owner_alerts()["plan_empty"]["detail"] == "1: Казань"


# --- "Подробно" -------------------------------------------------------------------

def test_details_page_the_full_report_in_the_same_message(owner, monkeypatch):
    set_msk_now(monkeypatch, DAY)
    monkeypatch.setattr(owner_report, "report_pages", lambda now: ["стр. один", "стр. два"])
    a = Admin(owner, build=main._build_dispatcher)
    a.press("own_rep|1")
    text, buttons = owner.last_screen()
    assert text.startswith("Полный отчёт, стр. 1/2") and payloads(buttons) == ["own_rep|2", "own_rep|0"]
    a.press("own_rep|2")
    text, buttons = owner.last_screen()
    assert "стр. два" in text and payloads(buttons) == ["own_rep|1", "own_rep|0"]
    a.press("own_rep|0")
    assert "✅ Сигналов нет" in owner.last_screen()[0]


def test_only_the_owner_gets_the_report(owner, monkeypatch):
    import handlers._kb as kb
    monkeypatch.setattr(kb, "OWNER_IDS", [])
    a = Admin(owner, build=main._build_dispatcher)
    a.press("own_rep|1")
    assert edits(owner) == []


def test_the_full_report_is_cut_into_pages(monkeypatch):
    from scripts import daily_check
    monkeypatch.setattr(daily_check, "report", lambda *a: "\n".join(f"строка {i} " + "x" * 90 for i in range(100)))
    pages = owner_report.report_pages(clock.utc_now())
    assert len(pages) == 3 and all(len(p) <= owner_report.PAGE_CHARS for p in pages)
    assert "строка 0 " in pages[0] and "строка 99 " in pages[-1]


def test_a_refused_message_is_retried_after_a_pause(owner, monkeypatch, caplog):
    """The owner blocked the bot: not a try (and an ERROR line) every minute."""
    calls = []

    async def refuse(*a, **k):
        calls.append(1)
        raise RuntimeError("dialog.not.found")
    monkeypatch.setattr(owner, "send_message_to_user", refuse)
    set_msk_now(monkeypatch, DAY)
    with caplog.at_level(logging.WARNING):
        tick()
    for minutes in (1, 10, 29):
        set_msk_now(monkeypatch, DAY + timedelta(minutes=minutes))
        tick()
    assert len(calls) == 1 and "следующая попытка через 30 мин" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    set_msk_now(monkeypatch, DAY + timedelta(minutes=30))
    tick()
    set_msk_now(monkeypatch, DAY + timedelta(minutes=80))
    tick()                                                                # the second pause is 60 min
    assert len(calls) == 2
    set_msk_now(monkeypatch, DAY + timedelta(minutes=90))
    tick()
    assert len(calls) == 3


def test_no_message_id_does_not_send_every_minute(owner, monkeypatch):
    async def no_mid(user_id, text, attachments=None, notify=True):
        owner.calls.append(("send_user", user_id, text, attachments, None, notify))
        return {}
    monkeypatch.setattr(owner, "send_message_to_user", no_mid)
    set_msk_now(monkeypatch, DAY)
    tick()
    set_msk_now(monkeypatch, DAY + timedelta(minutes=1))
    tick()
    assert len(sent(owner)) == 1


def test_a_signal_while_the_summary_is_built_counts_for_the_new_day(owner, monkeypatch):
    def slow_summary(now):
        logging.getLogger("x").critical("[CIRCUIT BREAKER] vk OPEN")       # arrives during the build
        owner_report.flush()
        return "📊 Сводка"
    monkeypatch.setattr(owner_report, "_summary_text", slow_summary)
    set_msk_now(monkeypatch, datetime(2026, 11, 8, 2, 0))
    asyncio.run(owner_report.daily())
    assert db.owner_alerts()["error"]["count"] == 1


def test_no_telegram_sources_no_telegram_signal(owner, monkeypatch):
    set_msk_now(monkeypatch, DAY)
    owner_report.install()
    db.add_source(1, "vk", "club1", "club1")
    set_msk_now(monkeypatch, DAY + timedelta(hours=3))
    tick()
    assert db.owner_alerts()["collection"]["count"] == 1 and "VK:" in db.owner_alerts()["collection"]["detail"]
    logging.getLogger().removeHandler(owner_report._handler)
    owner_report._handler = None


def test_a_failed_write_keeps_the_signals(owner, monkeypatch):
    logging.getLogger("x").critical("[CIRCUIT BREAKER] vk OPEN")
    real = db.note_owner_alerts
    monkeypatch.setattr(db, "note_owner_alerts", lambda items: (_ for _ in ()).throw(RuntimeError("locked")))
    with pytest.raises(RuntimeError):
        owner_report.flush()
    monkeypatch.setattr(db, "note_owner_alerts", real)
    assert owner_report.flush() == 1


def test_a_failed_morning_summary_comes_after_the_pause(owner, monkeypatch):
    set_msk_now(monkeypatch, DAY)
    tick()                                                                # yesterday's message is there
    real = owner.send_message_to_user

    async def down(*a, **k):
        raise RuntimeError("network")
    monkeypatch.setattr(owner, "send_message_to_user", down)
    set_msk_now(monkeypatch, datetime(2026, 11, 8, 2, 0))
    asyncio.run(owner_report.daily())
    monkeypatch.setattr(owner, "send_message_to_user", real)
    set_msk_now(monkeypatch, datetime(2026, 11, 8, 2, 31))
    tick()
    assert sent(owner)[-1][2].startswith("📊 Сводка за сутки до 08.11 09:00")
    set_msk_now(monkeypatch, datetime(2026, 11, 8, 2, 32))
    tick()
    assert len(sent(owner)) == 2                                          # once


def test_the_first_source_of_a_type_starts_its_clock(owner, monkeypatch):
    set_msk_now(monkeypatch, DAY)
    owner_report.install()
    set_msk_now(monkeypatch, DAY + timedelta(hours=5))
    tick()                                                                # no Telegram sources: nothing to wait for
    db.add_source(1, "telegram", "chan", "chan")
    set_msk_now(monkeypatch, DAY + timedelta(hours=5, minutes=1))
    tick()
    assert "collection" not in db.owner_alerts()
    logging.getLogger().removeHandler(owner_report._handler)
    owner_report._handler = None
