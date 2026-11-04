"""The "Срочные" screens from the admin's side (#81, version 1, 04.11).

Built like the autopilot (the owner): the "Срочные" screen lists the cities
with a queue and "Все срочные (N)", "Города" turns cities on with check marks
as in the ad flow, "Уведомления" is each admin's own. A card: "Далее",
"Опубликовать", "Редактировать", "К списку"; the queue of one city or of all;
when it ends, the "Срочные" screen comes back with the result on top.

Publishing (23.10, max_api/press.py): the screen says at once that it is
publishing, then shows the next urgent post with the result on top; when
nothing went out, the same post stays with the reason. A second press while
publishing does not publish twice.
"""
import asyncio
import sqlite3
import sys
import types
from datetime import timedelta

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import ORIGIN_NOW, Database, db  # noqa: E402
from fakes import ADMIN, BOT_MESSAGE, CHAT, Admin, FakeBot, labels, payloads  # noqa: E402
from scheduler import urgent as urgent_jobs  # noqa: E402
from utils import clock  # noqa: E402

OTHER = 8          # Казань: a second city with the AI filter


def city(folder_id=OTHER, name="Казань", channel="-801"):
    conn = sqlite3.connect(db.db_path)
    conn.execute("INSERT OR IGNORE INTO folders (id, name) VALUES (?, ?)", (folder_id, name))
    conn.execute("INSERT INTO publish_channels (folder_id, channel_id, channel_name) VALUES (?, ?, 'К')",
                 (folder_id, channel))
    conn.commit()
    conn.close()


def urgent(key, minutes_ago, text=None, folder_id=1):
    """An urgent post on the screen: its city is on, the model passed it."""
    db.add_post(post_id=key, source="vk", title="t", text=text or f"Пожар в центре города {key}", url="u",
                author="a", folder_id=folder_id, published_at=clock.utc_now() - timedelta(minutes=minutes_ago))
    pid = db.get_post_by_source_id(key)["id"]
    db.set_urgent_mode([folder_id], "manual")
    assert db.queue_urgent(pid, "пожар")
    db.set_urgent_approved(pid, needs_media=False, at=clock.utc_now() - timedelta(minutes=1))
    return pid


def screens(bot):
    return [str(c[2]) for c in bot.calls if c[0] == "edit"]


def last(bot):
    text, buttons = bot.last_screen()
    return str(text), buttons


def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def state(pid):
    return db.get_urgent(pid)["urgent_status"]


# --- the "Срочные" screen -----------------------------------------------------------

def test_all_cities_off_says_how_to_turn_them_on():
    a = admin()
    a.press("menu_urgent")
    text, buttons = last(a.bot)
    assert "Срочные выключены во всех городах" in text
    assert labels(buttons) == ["Города: включено 0 из 1", "Уведомления: вкл", "Закрыть"]


def test_the_screen_lists_the_cities_with_a_queue():
    city()
    urgent("vk_-1_1", 5)
    urgent("vk_-1_2", 6)
    urgent("vk_-8_1", 7, folder_id=OTHER)
    db.set_urgent_mode([OTHER], "manual")
    a = admin()
    a.say("/urgent")
    text, buttons = last(a.bot)
    assert "В очереди: 3 в 2 городах" in text
    assert labels(buttons) == ["Все срочные (3)", "Город (2)", "Казань (1)", "Города: включено 2 из 2",
                               "Уведомления: вкл", "Закрыть"]
    assert payloads(buttons)[:3] == ["urg_all", "urg_city|1", f"urg_city|{OTHER}"]


def test_a_city_without_a_queue_has_no_button_and_an_empty_queue_says_so():
    city()
    db.set_urgent_mode([1, OTHER], "manual")
    a = admin()
    a.press("menu_urgent")
    text, buttons = last(a.bot)
    assert "Новых срочных нет." in text and labels(buttons)[0] == "Города: включено 2 из 2"


def test_cities_are_turned_on_with_check_marks_and_saved_at_once():
    city()
    a = admin()
    a.press("urg_cities")
    assert labels(last(a.bot)[1]) == ["Город", "Казань", "Выбрать все", "Готово"]
    a.press(f"urg_cty|{OTHER}")
    assert db.urgent_modes() == {OTHER: "manual"}
    assert labels(last(a.bot)[1]) == ["Город", "✓ Казань", "Выбрать все", "Готово"]
    a.press("urg_cty|all")
    assert db.urgent_modes() == {1: "manual", OTHER: "manual"}
    assert labels(last(a.bot)[1])[-2] == "Снять все"
    a.press("urg_cty|all")
    assert db.urgent_modes() == {1: "off", OTHER: "off"}
    a.press("urg_cty|2")                                      # not a city with the AI filter: ignored
    assert db.urgent_modes() == {1: "off", OTHER: "off"}
    a.press("urg_home")
    assert labels(last(a.bot)[1])[0] == "Города: включено 0 из 2"


def test_notices_are_each_admins_own_and_turning_them_off_removes_the_current_one():
    pid = urgent("vk_-1_1", 5)
    a = admin()
    import scheduler.urgent as jobs
    jobs.get_bot, real = (lambda: a.bot), jobs.get_bot
    try:
        asyncio.run(jobs.send_urgent_notices())
    finally:
        jobs.get_bot = real
    notice = [c for c in a.bot.calls if c[0] == "send_user"][0][4]
    a.press("urg_notify")
    assert db.urgent_admin(ADMIN)["notify"] is False and db.urgent_admin(2)["notify"] is True
    assert ("delete", notice) in a.bot.calls
    assert "Уведомления: выкл" in labels(last(a.bot)[1])
    a.press("urg_notify")
    assert db.urgent_admin(ADMIN)["notify"] is True and state(pid) == "ready"


def test_the_notice_button_turns_the_notice_into_the_screen():
    """The notice becomes the screen: emptying the queue must not delete it then."""
    urgent("vk_-1_1", 5)
    a = admin()
    db.save_bot_message(urgent_jobs.notice_key(ADMIN), ADMIN, BOT_MESSAGE)
    a.press("urg_open")
    assert "В очереди: 1 в 1 городе" in last(a.bot)[0]
    assert db.get_bot_message(urgent_jobs.notice_key(ADMIN)) is None


# --- the queue ---------------------------------------------------------------------

def test_a_city_queue_shows_only_that_city_newest_first_then_the_list():
    city()
    urgent("vk_-8_1", 1, folder_id=OTHER)
    newer, older = urgent("vk_-1_1", 3), urgent("vk_-1_2", 9)
    a = admin()
    a.press("urg_city|1")
    text, buttons = last(a.bot)
    assert "vk_-1_1" in text and "<b>СРОЧНАЯ</b> — Город" in text and "Ключевое слово: <b>пожар</b>" in text
    assert "В очереди: 2" in text and "Время новости: " in text and " МСК" in text
    assert payloads(buttons) == [f"urg_next|{newer}|1", f"urg_pub|{newer}|1", f"urg_edit|{newer}|1", "urg_home"]
    a.press(f"urg_next|{newer}|1")
    assert "vk_-1_2" in last(a.bot)[0]
    a.press(f"urg_next|{older}|1")
    text, _ = last(a.bot)
    assert "<b>Срочные</b>" in text and "В очереди: 1 в 1 городе" in text      # Kazan's is still waiting


def test_all_urgent_posts_go_across_the_cities_newest_first():
    city()
    first = urgent("vk_-8_1", 1, folder_id=OTHER)
    second = urgent("vk_-1_1", 3)
    a = admin()
    a.press("urg_all")
    assert "Казань" in last(a.bot)[0]
    a.press(f"urg_next|{first}|all")
    assert "vk_-1_1" in last(a.bot)[0] and state(first) == "skipped"
    a.press(f"urg_next|{second}|all")
    assert "Новых срочных нет." in last(a.bot)[0]


def test_buttons_drawn_before_04_11_still_work():
    newer = urgent("vk_-1_1", 1)
    urgent("vk_-1_2", 5)
    a = admin()
    a.press(f"urg_next|{newer}")                              # no queue in the payload: all cities
    assert "vk_-1_2" in last(a.bot)[0] and state(newer) == "skipped"


def test_next_moves_on_and_remembers_the_skip():
    newer = urgent("vk_-1_1", 1, text="Пожар в центре города: горит склад, движение по Ленина перекрыто")
    urgent("vk_-1_2", 5)
    a = admin()
    a.press(f"urg_next|{newer}|all")
    assert "vk_-1_2" in screens(a.bot)[-1]
    assert db.get_urgent(newer)["urgent_status"] == "skipped"
    assert db.post_is_duplicate(1, db.get_post_by_id(newer)["text"])      # the same text will not come back
    assert not any(s.startswith("⏳") for s in screens(a.bot))           # quick: no progress flash


def test_a_card_older_than_three_hours_is_not_published():
    """The admin left the card open; the news got old in the meantime."""
    pid = urgent("vk_-1_1", 3 * 60 - 1)
    a = admin()
    conn = sqlite3.connect(db.db_path)                        # two minutes later; the worker has not run yet
    conn.execute("UPDATE urgent_posts SET news_at = datetime(news_at, '-2 minutes') WHERE post_id = ?", (pid,))
    conn.commit()
    conn.close()
    a.press(f"urg_pub_cancel|{pid}|all")
    assert "Новых срочных нет." in last(a.bot)[0]                         # the card does not come back
    a.press(f"urg_pub|{pid}|all")                             # the first step says so already
    assert screens(a.bot)[-1].startswith("⚠️ Новости больше 3 часов - уже не срочная, не опубликована")
    a.press(f"urg_pub_confirm|{pid}|all")                     # a confirm screen left open before
    assert a.bot.sends_to(-501) == [] and state(pid) == "ready"
    assert screens(a.bot)[-1].startswith("⚠️ Новости больше 3 часов - уже не срочная, не опубликована")


# --- publishing ----------------------------------------------------------------------

def test_publish_shows_progress_then_the_next_post_with_the_result():
    newer = urgent("vk_-1_1", 1)
    older = urgent("vk_-1_2", 5)
    a = admin()

    a.press(f"urg_pub_confirm|{newer}|all")

    shown = screens(a.bot)
    assert shown[0] == "⏳ Публикую в 2 канал(ов)…"
    assert shown[-1].startswith("✅ Опубликовано в 2 канал(ов)") and "vk_-1_2" in shown[-1]
    assert len(a.bot.sends_to(-501)) == len(a.bot.sends_to(-502)) == 1
    row = db.get_urgent(newer)
    assert (row["urgent_status"], state(older)) == ("published", "ready")
    conn = sqlite3.connect(db.db_path)
    assert conn.execute("SELECT decided_by FROM urgent_posts WHERE post_id = ?", (newer,)).fetchone() == (ADMIN,)
    conn.close()
    assert a.bot.answers() and a.bot.answers()[0].startswith("✅ Опубликовано")


def test_the_same_text_in_another_city_is_dismissed_with_the_decision():
    city()
    text = "Пожар на складе на окраине, пострадавших нет, движение перекрыто"
    pid = urgent("vk_-1_1", 1, text=text)
    copy = urgent("vk_-8_1", 2, text=text, folder_id=OTHER)
    other = urgent("vk_-8_2", 3, folder_id=OTHER)
    a = admin()
    a.press(f"urg_pub_confirm|{pid}|all")
    assert (state(copy), state(other)) == ("duplicate", "ready")
    assert "ещё 1 дублей снято из очереди" in screens(a.bot)[-1]


def test_nothing_went_out_keeps_the_post_with_the_reason():
    pid = urgent("vk_-1_1", 1)
    a = Admin(FakeBot(fail_channels={-501, -502}), build=main._build_dispatcher)

    a.press(f"urg_pub_confirm|{pid}|1")

    final = screens(a.bot)[-1]
    assert final.startswith("❌ Не удалось опубликовать, пост остался в очереди") and "vk_-1_1" in final
    assert state(pid) == "ready"


def test_a_second_press_while_publishing_does_not_publish_twice(monkeypatch):
    pid = urgent("vk_-1_1", 1)
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)

    real_send = bot.send_message

    async def slow_send(chat_id, text, attachments=None, disable_link_preview=False, notify=True):
        if chat_id in (-501, -502):
            await asyncio.sleep(0.05)                          # MAX is slow today
        return await real_send(chat_id, text, attachments, disable_link_preview, notify)
    monkeypatch.setattr(bot, "send_message", slow_send)

    def press_raw(cb):
        return {"update_type": "message_callback",
                "callback": {"callback_id": cb, "payload": f"urg_pub_confirm|{pid}|all", "user": {"user_id": ADMIN}},
                "message": {"recipient": {"chat_id": CHAT}, "body": {"mid": BOT_MESSAGE}}}

    async def double_tap():
        first = asyncio.create_task(a.dp._dispatch(press_raw("tap1")))
        await asyncio.sleep(0.01)
        await a.dp._dispatch(press_raw("tap2"))
        await first
    asyncio.run(double_tap())

    assert len(bot.sends_to(-501)) == 1 and len(bot.sends_to(-502)) == 1
    assert dict((c[1], c[2]) for c in bot.calls if c[0] == "answer")["tap2"].startswith("⏳ Ещё выполняю")


def test_the_last_one_published_returns_to_the_list_with_the_result():
    pid = urgent("vk_-1_1", 1)
    a = admin()

    a.press(f"urg_pub_confirm|{pid}|1")

    final = screens(a.bot)[-1]
    assert final.startswith("✅ Опубликовано в 2 канал(ов)") and "Новых срочных нет." in final


def test_a_late_press_after_publication_does_not_publish_again():
    """MAX delivered the second tap late, or a second admin pressed the same post."""
    pid = urgent("vk_-1_1", 1)
    urgent("vk_-1_2", 5)
    a = admin()

    a.press(f"urg_pub_confirm|{pid}|all")
    a.press(f"urg_pub_confirm|{pid}|all")

    assert len(a.bot.sends_to(-501)) == 1
    assert screens(a.bot)[-1].startswith("⚠️ Эту срочную уже публикуют, опубликовали или сняли")


def test_failed_publication_puts_the_post_back_in_the_queue():
    pid = urgent("vk_-1_1", 1)
    a = Admin(FakeBot(fail_channels={-501, -502}), build=main._build_dispatcher)
    a.press(f"urg_pub_confirm|{pid}|all")
    assert state(pid) == "ready"
    a.bot.fail_channels.clear()
    a.press(f"urg_pub_confirm|{pid}|all")                    # the admin tries again: it works
    assert len(a.bot.sends_to(-501)) == 1


def test_publication_cut_by_a_restart_is_resolved_at_start(tmp_path):
    """The bot stopped while publishing an urgent post (status 'publishing')."""
    path = tmp_path / "news.db"
    other = Database(str(path))
    other.set_urgent_mode([1], "manual")
    for key, posted in (("vk_-1_1", 1), ("vk_-1_2", 0)):
        other.add_post(post_id=key, source="vk", title="t", text=f"Пожар {key}", url="u", author="a", folder_id=1)
        pid = other.get_post_by_source_id(key)["id"]
        assert other.queue_urgent(pid, "пожар")
        other.set_urgent_approved(pid, needs_media=False, at=clock.utc_now())
        assert other.claim_urgent(pid)
        if posted:
            other.mark_as_posted(pid)
    Database._migrated_paths.discard(str(path.resolve()))
    again = Database(str(path))                                     # the bot starts
    assert again.get_urgent(again.get_post_by_source_id("vk_-1_1")["id"])["urgent_status"] == "published"
    assert again.get_urgent(again.get_post_by_source_id("vk_-1_2")["id"])["urgent_status"] == "ready"


def test_a_post_whose_slot_still_delivers_is_not_put_back_at_start(tmp_path):
    """Stopped after the slot was made, before any channel took it: the slot
    will send it, the queue must not offer it again."""
    path = tmp_path / "news.db"
    other = Database(str(path))
    other.set_urgent_mode([1], "manual")
    other.add_post(post_id="vk_-1_1", source="vk", title="t", text="Пожар", url="u", author="a", folder_id=1)
    pid = other.get_post_by_source_id("vk_-1_1")["id"]
    assert other.queue_urgent(pid, "пожар")
    other.set_urgent_approved(pid, needs_media=False, at=clock.utc_now())
    assert other.claim_urgent(pid)
    other.add_scheduled_post(pid, ["-501"], clock.utc_now(), text="Пожар", folder_id=1, origin=ORIGIN_NOW)
    Database._migrated_paths.discard(str(path.resolve()))
    assert Database(str(path)).get_urgent(pid)["urgent_status"] == "published"


def test_publish_shows_the_result_before_the_next_post_loads():
    newer = urgent("vk_-1_1", 1)
    urgent("vk_-1_2", 5)
    a = admin()
    a.press(f"urg_pub_confirm|{newer}|all")
    shown = screens(a.bot)
    assert shown[1].startswith("✅ Опубликовано в 2 канал(ов)") and "⏳ Открываю следующую…" in shown[1]


def test_next_on_an_old_screen_does_not_skip_a_post_being_published():
    pid = urgent("vk_-1_1", 1)
    assert db.claim_urgent(pid)                                      # another admin is publishing it
    a = admin()
    a.press(f"urg_next|{pid}|all")
    assert state(pid) == "publishing"


def test_a_failing_publication_does_not_leave_the_post_publishing(monkeypatch):
    import scheduler.delivery as delivery
    pid = urgent("vk_-1_1", 1)

    async def broken(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(delivery, "publish_now", broken)
    a = admin()
    a.press(f"urg_pub_confirm|{pid}|all")
    assert state(pid) == "ready"


def test_the_result_stays_when_the_next_post_does_not_open(monkeypatch):
    """Published; the next urgent post fails to open: the screen says it was
    published, not "try again"."""
    import handlers.urgent as urgent_handlers
    pid = urgent("vk_-1_1", 1)
    urgent("vk_-1_2", 5)

    async def broken(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(urgent_handlers, "_show_next", broken)
    a = admin()
    a.press(f"urg_pub_confirm|{pid}|all")
    final = screens(a.bot)[-1]
    assert final.startswith("✅ Опубликовано в 2 канал(ов)") and "Следующий экран не открылся" in final
    assert "Попробуйте ещё раз" not in final


# --- editing -----------------------------------------------------------------------

def test_cancel_and_edit_come_back_to_the_same_post_in_the_same_queue():
    city()
    urgent("vk_-8_1", 1, folder_id=OTHER)
    pid = urgent("vk_-1_1", 3)
    a = admin()
    a.press(f"urg_edit|{pid}|1")
    assert payloads(last(a.bot)[1]) == [f"urg_edit_cancel|{pid}|1"]
    a.press(f"urg_edit_cancel|{pid}|1")
    assert "vk_-1_1" in last(a.bot)[0] and payloads(last(a.bot)[1])[0] == f"urg_next|{pid}|1"
    a.press(f"urg_edit|{pid}|1")
    a.say("Пожар потушен, пострадавших нет")
    text, buttons = last(a.bot)
    assert "Пожар потушен" in text and payloads(buttons)[0] == f"urg_next|{pid}|1"


def test_a_copy_still_waiting_for_the_model_is_dismissed_too():
    """The same text in another city, not checked yet: the model is not asked about it."""
    city()
    text = "Пожар на складе на окраине, пострадавших нет, движение перекрыто"
    pid = urgent("vk_-1_1", 1, text=text)
    db.add_post(post_id="vk_-8_9", source="vk", title="t", text=text, url="u", author="a", folder_id=OTHER,
                published_at=clock.utc_now())
    copy = db.get_post_by_source_id("vk_-8_9")["id"]
    db.set_urgent_mode([OTHER], "manual")
    assert db.queue_urgent(copy, "пожар") and state(copy) == "check"
    admin().press(f"urg_next|{pid}|all")
    assert state(copy) == "duplicate"


def test_the_cursor_does_not_go_back_to_a_post_of_the_same_minute():
    """A post with the same news time that came after the admin passed it is
    not shown again in this run through the queue (the cursor is the post)."""
    older = urgent("vk_-1_1", 5)
    a = admin()
    a.press("urg_all")
    conn = sqlite3.connect(db.db_path)
    news_at = conn.execute("SELECT news_at FROM urgent_posts WHERE post_id = ?", (older,)).fetchone()[0]
    conn.close()
    newer = urgent("vk_-1_2", 5)                               # the same second, a higher id
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE urgent_posts SET news_at = ? WHERE post_id = ?", (news_at, newer))
    conn.commit()
    conn.close()
    assert db.next_urgent(after=db.get_urgent(newer))["id"] == older      # newer comes first by id
    assert db.next_urgent(after={"news_at": db.get_urgent(older)["news_at"], "id": older}) is None
