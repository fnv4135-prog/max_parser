"""The urgent screen from the admin's side (23.10, max_api/press.py).

"Опубликовать" -> "Да, опубликовать": the screen says at once that it is
publishing, then shows the next urgent post with the result on top; when
nothing went out, the same post stays with the reason. A second press while
publishing does not publish twice (the dispatcher answers it "busy").
"Далее" moves on. The admin's pop-up comes too when the action was quick.
"""
import asyncio
import sys
import types
from datetime import datetime, timedelta

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import db  # noqa: E402
from fakes import ADMIN, BOT_MESSAGE, CHAT, Admin, FakeBot  # noqa: E402

T0 = datetime(2026, 10, 23, 1, 0)


def urgent(key, minutes_ago, text=None):
    db.add_post(post_id=key, source="vk", title="t", text=text or f"Пожар в центре города {key}", url="u",
                author="a", folder_id=1)
    pid = db.get_post_by_source_id(key)["id"]
    db.mark_post_urgent(pid, "пожар")
    import sqlite3
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET parsed_at = ? WHERE id = ?",
                 ((T0 - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S"), pid))
    conn.commit()
    conn.close()
    return pid


def screens(bot):
    return [str(c[2]) for c in bot.calls if c[0] == "edit"]


def test_publish_shows_progress_then_the_next_post_with_the_result():
    newer = urgent("vk_-1_1", 1)
    older = urgent("vk_-1_2", 5)
    admin = Admin(FakeBot(), build=main._build_dispatcher)

    admin.press(f"urg_pub_confirm|{newer}")

    shown = screens(admin.bot)
    assert shown[0] == "⏳ Публикую в 2 канал(ов)…"
    assert shown[-1].startswith("✅ Опубликовано в 2 канал(ов)") and "vk_-1_2" in shown[-1]
    assert len(admin.bot.sends_to(-501)) == len(admin.bot.sends_to(-502)) == 1
    assert db.get_post_by_id(newer)["urgent_status"] == "published"
    assert db.get_post_by_id(older)["urgent_status"] == "new"
    assert admin.bot.answers() and admin.bot.answers()[0].startswith("✅ Опубликовано")


def test_nothing_went_out_keeps_the_post_with_the_reason():
    pid = urgent("vk_-1_1", 1)
    admin = Admin(FakeBot(fail_channels={-501, -502}), build=main._build_dispatcher)

    admin.press(f"urg_pub_confirm|{pid}")

    last = screens(admin.bot)[-1]
    assert last.startswith("❌ Не удалось опубликовать, пост остался в очереди") and "vk_-1_1" in last
    assert db.get_post_by_id(pid)["urgent_status"] == "new"


def test_a_second_press_while_publishing_does_not_publish_twice(monkeypatch):
    pid = urgent("vk_-1_1", 1)
    bot = FakeBot()
    admin = Admin(bot, build=main._build_dispatcher)

    real_send = bot.send_message

    async def slow_send(chat_id, text, attachments=None, disable_link_preview=False, notify=True):
        if chat_id in (-501, -502):
            await asyncio.sleep(0.05)                          # MAX is slow today
        return await real_send(chat_id, text, attachments, disable_link_preview, notify)
    monkeypatch.setattr(bot, "send_message", slow_send)

    def press_raw(cb):
        return {"update_type": "message_callback",
                "callback": {"callback_id": cb, "payload": f"urg_pub_confirm|{pid}", "user": {"user_id": ADMIN}},
                "message": {"recipient": {"chat_id": CHAT}, "body": {"mid": BOT_MESSAGE}}}

    async def double_tap():
        first = asyncio.create_task(admin.dp._dispatch(press_raw("tap1")))
        await asyncio.sleep(0.01)
        await admin.dp._dispatch(press_raw("tap2"))
        await first
    asyncio.run(double_tap())

    assert len(bot.sends_to(-501)) == 1 and len(bot.sends_to(-502)) == 1
    assert dict((c[1], c[2]) for c in bot.calls if c[0] == "answer")["tap2"].startswith("⏳ Ещё выполняю")


def test_next_moves_on_and_remembers_the_skip():
    newer = urgent("vk_-1_1", 1)
    urgent("vk_-1_2", 5)
    admin = Admin(FakeBot(), build=main._build_dispatcher)

    admin.press(f"urg_next|{newer}")

    assert "vk_-1_2" in screens(admin.bot)[-1]
    assert db.get_post_by_id(newer)["urgent_status"] == "skipped"
    assert not any(s.startswith("⏳") for s in screens(admin.bot))      # quick: no progress flash


def test_the_last_one_published_leaves_an_empty_queue_with_the_result():
    pid = urgent("vk_-1_1", 1)
    admin = Admin(FakeBot(), build=main._build_dispatcher)

    admin.press(f"urg_pub_confirm|{pid}")

    last = screens(admin.bot)[-1]
    assert last.startswith("✅ Опубликовано в 2 канал(ов)") and "Нет новых срочных новостей." in last


def test_a_late_press_after_publication_does_not_publish_again():
    """MAX delivered the second tap late, or a second admin pressed the same post."""
    pid = urgent("vk_-1_1", 1)
    urgent("vk_-1_2", 5)
    admin = Admin(FakeBot(), build=main._build_dispatcher)

    admin.press(f"urg_pub_confirm|{pid}")
    admin.press(f"urg_pub_confirm|{pid}")

    assert len(admin.bot.sends_to(-501)) == 1
    assert screens(admin.bot)[-1].startswith("⚠️ Эту срочную уже публикуют, опубликовали или сняли")


def test_failed_publication_puts_the_post_back_in_the_queue():
    pid = urgent("vk_-1_1", 1)
    admin = Admin(FakeBot(fail_channels={-501, -502}), build=main._build_dispatcher)
    admin.press(f"urg_pub_confirm|{pid}")
    assert db.get_post_by_id(pid)["urgent_status"] == "new"
    admin.bot.fail_channels.clear()
    admin.press(f"urg_pub_confirm|{pid}")                            # the admin tries again: it works
    assert len(admin.bot.sends_to(-501)) == 1


def test_publication_cut_by_a_restart_is_resolved_at_start(tmp_path):
    """The bot stopped while publishing an urgent post (status 'publishing')."""
    from database import Database
    path = tmp_path / "news.db"
    other = Database(str(path))
    for key, posted in (("vk_-1_1", 1), ("vk_-1_2", 0)):
        other.add_post(post_id=key, source="vk", title="t", text=f"Пожар {key}", url="u", author="a", folder_id=1)
        pid = other.get_post_by_source_id(key)["id"]
        other.mark_post_urgent(pid, "пожар")
        assert other.claim_urgent(pid)
        if posted:
            other.mark_as_posted(pid)
    Database._migrated_paths.discard(str(path.resolve()))
    again = Database(str(path))                                     # the bot starts
    assert again.get_post_by_source_id("vk_-1_1")["urgent_status"] == "published"
    assert again.get_post_by_source_id("vk_-1_2")["urgent_status"] == "new"


def test_publish_shows_the_result_before_the_next_post_loads():
    newer = urgent("vk_-1_1", 1)
    urgent("vk_-1_2", 5)
    admin = Admin(FakeBot(), build=main._build_dispatcher)
    admin.press(f"urg_pub_confirm|{newer}")
    shown = screens(admin.bot)
    assert shown[1].startswith("✅ Опубликовано в 2 канал(ов)") and "⏳ Открываю следующую…" in shown[1]


def test_next_on_an_old_screen_does_not_skip_a_post_being_published():
    pid = urgent("vk_-1_1", 1)
    assert db.claim_urgent(pid)                                      # another admin is publishing it
    admin = Admin(FakeBot(), build=main._build_dispatcher)
    admin.press(f"urg_next|{pid}")
    assert db.get_post_by_id(pid)["urgent_status"] == "publishing"


def test_a_failing_publication_does_not_leave_the_post_publishing(monkeypatch, caplog):
    import scheduler.delivery as delivery
    pid = urgent("vk_-1_1", 1)

    async def broken(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(delivery, "publish_now", broken)
    admin = Admin(FakeBot(), build=main._build_dispatcher)
    admin.press(f"urg_pub_confirm|{pid}")
    assert db.get_post_by_id(pid)["urgent_status"] == "new"


def test_a_post_whose_slot_still_delivers_is_not_put_back_at_start(tmp_path):
    """Stopped after the slot was made, before any channel took it: the slot
    will send it, the queue must not offer it again."""
    from database import ORIGIN_NOW, Database
    path = tmp_path / "news.db"
    other = Database(str(path))
    other.add_post(post_id="vk_-1_1", source="vk", title="t", text="Пожар", url="u", author="a", folder_id=1)
    pid = other.get_post_by_source_id("vk_-1_1")["id"]
    other.mark_post_urgent(pid, "пожар")
    assert other.claim_urgent(pid)
    other.add_scheduled_post(pid, ["-501"], T0, text="Пожар", folder_id=1, origin=ORIGIN_NOW)
    Database._migrated_paths.discard(str(path.resolve()))
    assert Database(str(path)).get_post_by_id(pid)["urgent_status"] == "published"


def test_the_result_stays_when_the_next_post_does_not_open(monkeypatch, caplog):
    """Published; the next urgent post fails to open: the screen says it was
    published, not "try again"."""
    import handlers.urgent as urgent_handlers
    pid = urgent("vk_-1_1", 1)
    urgent("vk_-1_2", 5)

    async def broken(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(urgent_handlers, "_show_next_urgent", broken)
    admin = Admin(FakeBot(), build=main._build_dispatcher)
    admin.press(f"urg_pub_confirm|{pid}")
    last = screens(admin.bot)[-1]
    assert last.startswith("✅ Опубликовано в 2 канал(ов)") and "Следующий экран не открылся" in last
    assert "Попробуйте ещё раз" not in last
