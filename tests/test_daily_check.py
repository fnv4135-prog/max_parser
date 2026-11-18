"""scripts/daily_check.py (#81): the owner's daily look at the bot in one run -
delivery outcomes that admins are not told about, errors, MAX delays,
collection, the AI filter and cleaner leftovers. Read-only."""
import sqlite3
import sys
from datetime import datetime
from pathlib import Path


from database import Database  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import daily_check  # noqa: E402
from bots_core import leftovers  # noqa: E402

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
2026-10-21 09:06:00,001 [INFO] scheduler.jobs: VK готово. добавлено=3 уже_есть=40 повторы=2
2026-10-21 09:06:30,001 [INFO] database: [DEDUP] folder=1 post=tg_chan_5 like=17 score=0.41 at=вход text='Пожар в Кременкуле'
2026-10-21 09:07:00,001 [INFO] scheduler.jobs: Telegram готово. добавлено=1 повторы=1 не_записаны=1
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
    assert "добавлено постов: 4, отсеяно повторов: 3 (из них пересказов: 1)" in text   # copies are DEBUG (#14)
    assert "[AI_FALLBACK]: 1" in text
    assert "отказ   2 (реклама 1, чужой регион 1)" in text
    assert "подписаться: 1" in text and "Подписывайтесь на канал @gorod_news" in text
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


def test_urgent_section(tmp_path):
    """Section 8 (#81): where urgent posts are on and what became of them."""
    import sqlite3
    db_file = tmp_path / "news.db"
    db = Database(str(db_file))
    db.add_folder("Город")
    folder = db.get_folders()[0]["id"]
    db.set_urgent_mode([folder], "manual")
    conn = sqlite3.connect(db_file)
    for n, (state, ready) in enumerate((("published", 1), ("skipped", 1), ("ready", 1), ("rejected", 0),
                                        ("no_media", 0), ("expired", 0)), start=1):
        conn.execute("INSERT INTO posts (id, post_id, source, title, text, folder_id) VALUES (?, ?, 'vk', 't', 'x', ?)",
                     (n, f"vk_{n}", folder))
        conn.execute("INSERT INTO urgent_posts (post_id, folder_id, word, status, news_at, queued_at, ready_at) "
                     "VALUES (?, ?, 'дтп', ?, '2026-10-22 06:00:00', '2026-10-22 06:01:00', ?)",
                     (n, folder, state, f"2026-10-22 06:0{2 * n}:00" if ready else None))
    conn.commit()
    conn.close()
    records = [
        ("2026-10-22 06:59:00", "INFO", "scheduler.urgent",
         "[URGENT] queued=6 checked=5 model=4 rejected=1 ready=3 media_retry=2 no_media=1 media_conflict=0 "
         "expired=1 noverdict=2 notices=1 now: check=0 media=0 ready=1 cities=1 age=95s/300s"),
        ("2026-10-22 06:30:00", "WARNING", "scheduler.urgent",
         "[URGENT] пост 5 город 1: медиа не загрузилось (попытка 3 из 3, срочная снята): photo https://x: http 500"),
    ]
    text = "\n".join(daily_check.section_urgent(daily_check._ro(db_file), records, "2026-10-22 00:00:00",
                                                 {folder: "Город"}))
    assert "включены: Город" in text
    assert ("Город              найдено 6, на экран 3, опубликовано 1, в очереди 0, удалено 1, дубль 0, "
            "отказ ИИ 1, без медиа 1, без ответа ИИ 0, истекли 1, не ушли 0, пропущены 0") in text
    assert "от новости до экрана: медиана 4 мин, дольше всех 6 мин" in text
    assert "модель не ответила: 2, уведомлений: 1" in text
    assert "медиа не загрузилось: 1" in text and "срочная снята" in text


def test_urgent_section_reads_the_real_line():
    """The [URGENT] line scheduler/urgent.py writes is the one section 8 reads."""
    from scheduler import urgent
    urgent._hour.update({"noverdict": 3, "notices": 2})
    line = urgent.urgent_line()
    records = [("2026-10-22 06:59:00", "INFO", "scheduler.urgent", line)]
    from database import db
    text = "\n".join(daily_check.section_urgent(daily_check._ro(Path(db.db_path)), records, "2026-10-22", {}))
    assert "модель не ответила: 3, уведомлений: 2" in text and "включены: нигде" in text


def test_the_ai_section_names_cities_with_autopilot_and_no_filter(tmp_path):
    """#26: a city whose autopilot sends posts with no check at all is seen at once."""
    import sqlite3
    db_file = tmp_path / "news.db"
    db = Database(str(db_file))
    for name in ("Без фильтра", "С фильтром"):
        db.add_folder(name)
    off, on = (f["id"] for f in db.get_folders())
    region = db.ai_regions()[0]["id"]
    db.set_ai_city(on, by=1, region_id=region, city="Город", mode="region")
    db.set_ai_city(off, by=1, mode="off")                                 # switched off explicitly
    for folder in (off, on):
        db.save_autopilot_settings(folder, is_enabled=1, posts_per_day=2, slots=["10:00"])
    records = [("2026-10-22 06:00:00", "WARNING", "scheduler.delivery",
                "[SCHED_UNCHECKED] слот id=5 город=1: пост 7 не одобрен ИИ-фильтром - в слот поставлен одобренный 9"),
               ("2026-10-22 07:00:00", "ERROR", "scheduler.delivery",
                "[SCHED_UNCHECKED] слот id=6 город=1: пост 8 не одобрен ИИ-фильтром, а одобренного на замену нет"),
               ("2026-10-22 08:00:00", "ERROR", "scheduler.delivery",
                "[SCHED_UNCHECKED] слот id=7: пост 9 не одобрен ИИ-фильтром, исход прошлой попытки неизвестен"),
               ("2026-10-22 08:10:00", "WARNING", "scheduler.delivery",
                "[SCHED_UNCHECKED] слот id=8: пост 10 ждёт вердикта ИИ-фильтра, одобренного на замену нет"),
               ("2026-10-22 08:13:00", "WARNING", "scheduler.delivery",
                "[SCHED_UNCHECKED] слот id=8: пост 10 ждёт вердикта ИИ-фильтра, одобренного на замену нет"),
               ("2026-10-22 08:20:00", "WARNING", "scheduler.delivery",
                "[SCHED_UNCHECKED] слот id=9: пост 11 не одобрен ИИ-фильтром, но уже в каналах [1]")]
    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    text = "\n".join(daily_check.section_ai(conn, records, "2000-01-01 00:00:00", {off: "Без фильтра"}))
    assert f"автопилот без ИИ-фильтра: {off} Без фильтра" in text
    assert "правок настроек фильтра: 3" in text and "[SCHED_UNCHECKED]: заменён 1, ждал вердикта 1, не дослан 1, слот не отправлен 2" in text    # the move and two changes


def test_the_short_summary_for_the_owner(tmp_path):
    """#16: the morning message in MAX - 10-15 lines from the same sources."""
    db_file = tmp_path / "news.db"
    db = Database(str(db_file))
    db.add_folder("Город")
    db.add_folder("Тихий")
    folders = {f["name"]: f["id"] for f in db.get_folders()}
    failed = db.add_scheduled_post(2, ["-501"], datetime(2026, 10, 21, 10, 0), text="b", folder_id=folders["Город"])
    db.claim_slot(failed, NOW)
    db.finish_slot(failed, "failed", "down")
    db.add_source(folders["Тихий"], "vk", "club1", "club1")
    db.add_source(folders["Город"], "vk", "club2", "club2")
    for value, at, reason in (("club3", "2026-10-21 09:09:00", "VK 15: доступ к стене закрыт"),
                              ("club4", "2026-10-21 10:00:00", None),
                              ("https://vk.com/old_one", "2026-10-19 09:00:00", "VK 100: группы нет")):
        off = db.add_source(folders["Город"], "vk", value, value)
        conn = sqlite3.connect(db_file)
        conn.execute("UPDATE sources SET is_active = 0, disabled_at = ?, disabled_reason = ? WHERE id = ?",
                     (at, reason, off))
        conn.commit()
        conn.close()
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Пост", url="u", author="a", folder_id=folders["Город"])
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "bot.log").write_text(LOG, encoding="utf-8")
    lines = daily_check.summary(db_file, logs, 24, NOW)
    text = "\n".join(lines)
    assert len(lines) <= 15
    assert "⚠️ Доставка: ушло 0, не доставлено 1, пропущено 0, частично 0" in text
    assert "⚠️ Сбор: VK 1, Telegram 1 циклов из 24; повторов отсеяно 3" in text
    assert "ℹ️ Ошибки: 3, перезапусков 1" in text and "2 × [SCHED] пост id=N НЕ ДОСТАВЛЕН" in text
    assert "⚠️ Источники: выключилось за сутки 2, всего выключено 3" in lines        # 19.10 - раньше суток
    assert "      Город: club3 (VK 15: доступ к стене закрыт)" in lines
    assert "      Город: club4 (причина не записана)" in lines
    assert "⚠️ Без новых постов дольше 6 ч: Тихий" in lines                # "Город" got a post just now


def test_the_short_summary_on_a_quiet_day(tmp_path):
    db_file = tmp_path / "news.db"
    Database(str(db_file))
    text = "\n".join(daily_check.summary(db_file, tmp_path, 24, NOW))
    assert "✅ Доставка: ушло 0" in text and "✅ Ошибки: 0" in text and "Без новых постов дольше 6 ч: нет" in text


def test_cleaner_section_uses_the_core_scan_on_cleaned_texts(tmp_path):
    """Section 6 is bots_core.leftovers.scan_clean (bots-core #11): the bot's
    stored, already cleaned text is scanned as it is - a line the cleaner would
    cut is still reported, because it is in the post."""
    db_file = tmp_path / "news.db"
    db = Database(str(db_file))
    db.add_folder("Город")
    folder = db.get_folders()[0]["id"]
    texts = ["Новость\nВсе подробности на city-news.online",
             "Новость\nСтали свидетелем ДТП? Присылайте видео",
             "Новость\nСтали свидетелем ДТП? Присылайте видео",
             "Его отпустили под подписку о невыезде.",                    # news, not junk
             "Скидки в нашем MAX\n\nРеклама. ООО «Шубы», ИНН 7606136796"]   # ad-marked: skipped
    for i, text in enumerate(texts):
        db.add_post(post_id=f"vk_-1_{i}", source="vk", title="t", text=text, url="u", author="a", folder_id=folder)
    db.add_post(post_id="rss_1", source="rss", title="t", text="Новость\nПодписывайтесь на наш канал",
                url="u", author="a", folder_id=folder)                  # RSS is not cleaned: not counted
    conn = daily_check._ro(db_file)
    try:
        out = daily_check.section_cleaner(conn, "2000-01-01 00:00:00")
    finally:
        conn.close()
    text = "\n".join(out)
    assert out[0] == "6. Очистка: строки с признаками мусора в новых постах (постов 5)"
    assert "   адрес сайта: 1" in out and "Все подробности на city-news.online" in text
    assert "   прислать новость: 2" in out and "Присылайте видео  (×2)" in text
    assert "   подписаться: 0" in out and "   реклама: 0" in out and "   мы в MAX/ВК/TG: 0" in out


def test_every_core_class_has_a_label():
    assert set(daily_check.JUNK_LABELS) == set(leftovers.CLASSES)
