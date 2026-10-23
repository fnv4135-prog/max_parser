"""scripts/daily_check.py (#81): the owner's daily look at the bot in one run -
delivery outcomes that admins are not told about, errors, MAX delays,
collection, the AI filter and cleaner leftovers. Read-only."""
import sys
import types
from datetime import datetime
from pathlib import Path

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

from database import Database  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import daily_check  # noqa: E402

NOW = datetime(2026, 10, 22, 8, 0)
LOG = """2026-10-21 05:00:00,001 [INFO] scheduler.jobs: Планировщик запущен
2026-10-21 09:00:00,001 [INFO] scheduler.jobs: Планировщик запущен
2026-10-21 09:01:00,001 [ERROR] scheduler.delivery: [SCHED] пост id=7 НЕ ДОСТАВЛЕН ни в один из 1 каналов (попыток 3, итог failed): -501: MaxNetworkError: down
2026-10-21 09:02:00,001 [ERROR] scheduler.delivery: [SCHED] пост id=8 НЕ ДОСТАВЛЕН ни в один из 2 каналов (попыток 3, итог failed): -502: MaxNetworkError: down
Traceback (most recent call last):
  File "x.py", line 1
2026-10-21 09:03:00,001 [WARNING] scheduler.delivery: [SCHED_RETRY] слот id=9: попытка 1/3 не удалась
2026-10-21 09:04:00,001 [WARNING] max_api: [MAX_DELAY] message_callback пришло через 5.5 с после создания (user=7)
2026-10-21 09:05:00,001 [WARNING] max_api: [MAX_DELAY] message_callback пришло через 12.0 с после создания (user=7)
2026-10-21 09:06:00,001 [INFO] parsers.vk: VK готово. Добавлено: 3
2026-10-21 09:07:00,001 [INFO] parsers.tg_parser: Telegram готово. Добавлено: 1
2026-10-21 09:07:30,001 [WARNING] apscheduler.scheduler: Execution of job "parse_telegram_and_save (trigger: cron[minute='30'], next run at: 2026-10-21 10:30:00 UTC)" skipped: maximum number of running instances reached (1)
2026-10-21 09:07:40,001 [ERROR] max_api: [MAX] Исключение в хэндлере (message_callback): TimeoutError: 
Traceback (most recent call last):
  File "/root/bots/max_parser/max_api/dispatcher.py", line 86, in _dispatch
  File "/root/bots/max_parser/handlers/autopilot.py", line 712, in cb_review
  File "/root/bots/max_parser/venv/lib/python3.12/site-packages/aiohttp/client.py", line 1, in _request
TimeoutError
2026-10-21 09:08:00,001 [WARNING] utils.ai_filter: [AI_FALLBACK] gemini: timeout; проверяет qwen
"""


def test_report_shows_what_the_owner_needs(tmp_path):
    db_file = tmp_path / "news.db"
    db = Database(str(db_file))
    db.add_folder("Город")
    folder = db.get_folders()[0]["id"]
    sent = db.add_scheduled_post(1, ["-501"], datetime(2026, 10, 21, 9, 0), text="a", folder_id=folder)
    failed = db.add_scheduled_post(2, ["-501"], datetime(2026, 10, 21, 10, 0), text="b", folder_id=folder)
    missed = db.add_scheduled_post(3, ["-501"], datetime(2026, 10, 21, 11, 0), text="c", folder_id=folder)
    db.add_scheduled_post(4, ["-501"], datetime(2026, 10, 19, 11, 0), text="old", folder_id=folder)   # outside
    for sid in (sent, failed):
        db.claim_slot(sid, NOW)
    db.finish_slot(sent, "sent")
    db.finish_slot(failed, "failed", "-501: MaxNetworkError: down")
    db.miss_slot(missed, "late: due 2026-10-21 11:00")
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Новость\nПодписывайтесь на канал @gorod_news",
                url="u", author="a", folder_id=folder)
    for key, reason in (("vk_-1_2", "[фон] реклама: продаёт роллы"), ("vk_-1_3", "[план] чужой регион: Пермь")):
        db.add_post(post_id=key, source="vk", title="t", text="Пост", url="u", author="a", folder_id=folder)
        pid = db.get_post_by_source_id(key)["id"]
        db.set_ai_model(pid, "m")
        db.set_ai_reject_reason(pid, reason)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "bot.log").write_text(LOG, encoding="utf-8")

    text = daily_check.report(db_file, logs, 24, NOW)

    assert "старты бота: 1 (10-21 09:00)" in text                      # 05:00 is outside the 24 h
    assert "ERROR и CRITICAL: 3" in text
    assert "     2  [SCHED] пост id=N НЕ ДОСТАВЛЕН" in text             # the same error, counted together
    assert "TimeoutError:  <- handlers/autopilot.py:712 cb_review" in text    # where in our code it broke
    assert "пропусков задач (предыдущая не кончилась): parse_telegram_and_save 1" in text
    assert "автопилот: failed 1, missed 1, sent 1" in text
    assert f"#{failed} 10-21 10:00 Город failed" in text and "MaxNetworkError: down" in text
    assert f"#{missed} 10-21 11:00 Город missed" in text
    assert "[SCHED_RETRY] 1" in text
    assert "2 раз дольше 2 с, медиана 12.0 с, самая долгая 12.0 с" in text
    assert "сбитые часы" not in text                                     # too few to tell
    assert "циклов: Telegram 1, VK 1" in text
    assert "[AI_FALLBACK]: 1" in text
    assert "отказ   2 (реклама 1, чужой регион 1)" in text
    assert "подписаться: 1" in text and "@имя: 1" in text
    assert f"#{missed} 10-21 11:00 Город missed попыток 0" in text


def test_a_longer_period_reads_the_older_compressed_logs(tmp_path):
    names = [p.name for p in daily_check.log_files(tmp_path, 48)]
    assert names == ["bot.log.3.gz", "bot.log.2.gz", "bot.log.1.gz", "bot.log.1", "bot.log"]
    assert [p.name for p in daily_check.log_files(tmp_path, 24)][0] == "bot.log.2.gz"


def test_report_on_a_quiet_day(tmp_path):
    db_file = tmp_path / "news.db"
    Database(str(db_file))
    text = daily_check.report(db_file, tmp_path, 24, NOW)
    assert "слотов нет" in text and "не было" in text and "ERROR и CRITICAL: 0" in text


def test_the_same_delay_everywhere_points_at_the_clock():
    records = [("2026-10-22 14:00:00", "WARNING", "max_api",
                f"[MAX_DELAY] message_callback пришло через {200 + i / 10:.1f} с после создания (user=7)")
               for i in range(12)]
    text = "\n".join(daily_check.section_delay(records))
    assert "медиана 200.6 с" in text and "сбитые часы" in text
    real = [(r[0], r[1], r[2], r[3].replace("через 200", f"через {3 + 17 * i}")) for i, r in enumerate(records)]
    assert "сбитые часы" not in "\n".join(daily_check.section_delay(real))
    few = records[:3]                                                   # three equal ones prove nothing yet
    assert "сбитые часы" not in "\n".join(daily_check.section_delay(few))


def test_buttons_are_summed_by_button():
    records = [
        ("2026-10-23 01:00:00", "INFO", "max_api.press",
         "[PRESS] ap_review answer=0.00s ok=0.06s screen=0.40s total=0.41s user=1"),
        ("2026-10-23 01:00:05", "INFO", "max_api.press",
         "[PRESS] ap_review answer=0.00s ok=0.05s screen=0.60s total=4.61s user=1"),   # the screen counts, not the end
        ("2026-10-23 01:01:00", "WARNING", "max_api.press",
         "[PRESS_SLOW] ap_rebuild answer=0.30s ok=0.35s screen=- total=8.20s user=1: "
         "the screen did not change for 8.2s"),
        ("2026-10-23 01:01:02", "INFO", "max_api.press",
         "[PRESS_BUSY] ap_rebuild while ap_rebuild is handled: dropped (user=1)"),
        ("2026-10-23 01:02:00", "WARNING", "max_api.press",
         "[PRESS] ap_city: MAX did not take the answer to the press: TimeoutError: "),
        ("2026-10-23 01:03:00", "WARNING", "max_api",
         "[PRESS_STUCK] ap_rebuild still handled after 60s (user=1)"),
    ]
    text = "\n".join(daily_check.section_buttons(records))
    assert ("нажатий 3, экран дольше 1 с без изменений 1, повторных во время действия 1, ответ не принят MAX 1, "
            "зависших или оставивших «⏳» 1") in text
    lines = text.split("\n")
    assert lines[1].split()[0] == "ap_rebuild" and "худший 8.2 с" in lines[1] and "медленных 1" in lines[1]
    assert "ap_review" in lines[2] and "обычно 0.6 с" in lines[2]
    assert daily_check.section_buttons([]) == ["7. Кнопки: нажатий не было"]


def test_a_real_press_line_is_read_by_the_daily_check(caplog):
    """The [PRESS] line press.py writes is the one the daily check reads."""
    import asyncio
    import logging

    from fakes import FakeBot
    from max_api import MaxDispatcher

    bot = FakeBot()
    bot.own.add("screen")
    dp = MaxDispatcher(bot)

    @dp.on_callback("ap_city|")
    async def handler(update, bot):
        await bot.edit_message("screen", "Город")

    raw = {"update_type": "message_callback",
           "callback": {"callback_id": "c", "payload": "ap_city|7", "user": {"user_id": 1}},
           "message": {"recipient": {"chat_id": 100}, "body": {"mid": "screen"}}}
    with caplog.at_level(logging.INFO, logger="max_api.press"):
        asyncio.run(dp._dispatch(raw))
    records = [("2026-10-23 01:00:00", r.levelname, r.name, r.getMessage()) for r in caplog.records]
    assert "ap_city" in "\n".join(daily_check.section_buttons(records)).split("\n")[1]
