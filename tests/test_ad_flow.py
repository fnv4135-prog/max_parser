"""Scenario tests for /ad (issue #13).

A fake bot records every call the handlers make instead of sending it to MAX.
The real dispatcher routes the updates, so the tests go through the same code
path as a real admin pressing buttons: command -> text -> media -> city ->
channels -> signature -> preview -> publish or schedule.

The central promise checked here: what the preview shows is exactly what the
channels receive.
"""
import asyncio
import json
import sqlite3
from datetime import datetime

import pytest

import handlers.ad as ad
from max_api import MaxBot, MaxDispatcher
from state import user_ad_data, user_ad_msg_id, user_state

ADMIN = 1
CHAT = 100


class FakeBot(MaxBot):
    """MaxBot with the network replaced by a call log. The extract_* helpers
    are the real ones, so updates are parsed exactly as in production."""

    def __init__(self, fail_channels=()):
        self.calls = []
        self.fail_channels = set(fail_channels)
        self._next_mid = 0

    def _mid(self):
        self._next_mid += 1
        return f"mid{self._next_mid}"

    async def send_message(self, chat_id, text, attachments=None, format="html", **kwargs):
        if chat_id in self.fail_channels:
            raise RuntimeError("channel is not available")
        mid = self._mid()
        self.calls.append(("send", chat_id, text, attachments, mid))
        return {"message": {"body": {"mid": mid}}}

    async def edit_message(self, message_id, text, attachments=None, format="html"):
        self.calls.append(("edit", message_id, text, attachments))
        return {}

    async def delete_message(self, message_id):
        self.calls.append(("delete", message_id))
        return {}

    async def answer_callback(self, callback_id, text=None, notification=False):
        self.calls.append(("answer", callback_id, text))
        return {}

    # helpers for assertions
    def sends_to(self, chat_id):
        return [c for c in self.calls if c[0] == "send" and c[1] == chat_id]

    def last_screen(self):
        """Text and buttons of the last message the flow drew for the admin."""
        for call in reversed(self.calls):
            if call[0] == "edit" or (call[0] == "send" and call[1] == CHAT):
                text, attachments = call[2], call[3]
                buttons = []
                for att in attachments or []:
                    if att.get("type") == "inline_keyboard":
                        buttons = att["payload"]["buttons"]
                return text, buttons
        raise AssertionError("nothing was shown to the admin")

    def answers(self):
        return [c[2] for c in self.calls if c[0] == "answer" and c[2]]


def payloads(buttons):
    return [b["payload"] for row in buttons for b in row]


def labels(buttons):
    return [b["text"] for row in buttons for b in row]


class Admin:
    """Drives the dispatcher the way an admin would."""

    def __init__(self, bot):
        self.bot = bot
        self.dp = MaxDispatcher(bot)
        ad.register(self.dp)
        self._mid = 1000

    def _next(self):
        self._mid += 1
        return f"u{self._mid}"

    def run(self, update):
        asyncio.run(self.dp._dispatch(update))

    def say(self, text="", attachments=None):
        self.run({
            "update_type": "message_created",
            "message": {
                "sender": {"user_id": ADMIN},
                "recipient": {"chat_id": CHAT},
                "body": {"mid": self._next(), "text": text, "attachments": attachments or []},
            },
        })

    def press(self, payload):
        mid = user_ad_msg_id.get(ADMIN) or "flow"
        self.run({
            "update_type": "message_callback",
            "callback": {"callback_id": f"cb-{payload}", "payload": payload, "user": {"user_id": ADMIN}},
            "message": {"recipient": {"chat_id": CHAT}, "body": {"mid": mid}},
        })


def photo(token):
    return {"type": "image", "payload": {"token": token}}


@pytest.fixture(autouse=True)
def clean_state_and_db():
    user_ad_data.clear()
    user_ad_msg_id.clear()
    user_state.clear()
    conn = sqlite3.connect(ad.db.db_path)
    for table in ("scheduled_posts", "publish_channels", "folders"):
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT INTO folders (id, name) VALUES (1, 'Город')")
    conn.executemany(
        "INSERT INTO publish_channels (folder_id, channel_id, channel_name, signature) VALUES (1, ?, ?, ?)",
        [("-501", "Канал А", "Подпись А"), ("-502", "Канал Б", None)],
    )
    conn.commit()
    conn.close()
    yield


def reach_preview(admin, signature=False):
    admin.say("/ad")
    admin.say("<b>Скидки</b> до конца недели")
    admin.say(attachments=[photo("tok-1")])
    admin.press("ad_media_done")
    admin.press("ad_city|1")
    admin.press("ad_toggle|-501")
    admin.press("ad_toggle|-502")
    admin.press("ad_channels_done")
    if signature:
        admin.press("ad_sig|1")
    admin.press("ad_preview")


def test_default_is_without_signature_and_preview_matches_channels():
    bot = FakeBot()
    admin = Admin(bot)
    reach_preview(admin)

    preview = [c for c in bot.sends_to(CHAT) if c[3] and c[3][0]["type"] == "image"]
    assert len(preview) == 1
    assert preview[0][2] == "<b>Скидки</b> до конца недели"
    assert preview[0][3] == [{"type": "image", "payload": {"token": "tok-1"}}]

    admin.press("ad_publish_now")
    for channel in (-501, -502):
        [sent] = bot.sends_to(channel)
        assert sent[2] == preview[0][2]            # same text as the preview, no signature
        assert sent[3] == preview[0][3]            # same media
    text, _ = bot.last_screen()
    assert "Опубликовано (2): Канал А, Канал Б" in text
    assert ("delete", preview[0][4]) in bot.calls   # preview removed at the end


def test_with_signature_each_channel_gets_its_own():
    bot = FakeBot()
    admin = Admin(bot)
    reach_preview(admin, signature=True)

    text, buttons = bot.last_screen()
    assert "своя в каждом канале" in text
    preview = [c for c in bot.sends_to(CHAT) if c[3] and c[3][0]["type"] == "image"][-1]
    assert preview[2] == "<b>Скидки</b> до конца недели\n\nПодпись А"   # first channel's signature

    admin.press("ad_publish_now")
    assert bot.sends_to(-501)[0][2] == "<b>Скидки</b> до конца недели\n\nПодпись А"
    assert bot.sends_to(-502)[0][2] == "<b>Скидки</b> до конца недели"   # channel without a signature


def test_signature_toggle_marks_the_choice():
    bot = FakeBot()
    admin = Admin(bot)
    admin.say("/ad")
    admin.say("Текст")
    admin.press("ad_media_skip")
    admin.press("ad_city|1")
    admin.press("ad_toggle|-501")
    admin.press("ad_channels_done")
    _, buttons = bot.last_screen()
    assert labels(buttons)[:2] == ["● Без подписи", "○ С подписью"]
    admin.press("ad_sig|1")
    _, buttons = bot.last_screen()
    assert labels(buttons)[:2] == ["○ Без подписи", "● С подписью"]


def test_schedule_through_calendar_stores_utc_and_preview_text(monkeypatch):
    monkeypatch.setattr(ad, "now_msk", lambda: datetime(2026, 9, 30, 22, 50))
    bot = FakeBot()
    admin = Admin(bot)
    reach_preview(admin)

    admin.press("ad_schedule")
    _, buttons = bot.last_screen()
    assert "Сегодня" in labels(buttons)          # 23:00-23:45 are still ahead
    admin.press("ad_cal|2026-09")
    _, buttons = bot.last_screen()
    assert "ad_date|2026-09-29" not in payloads(buttons)   # past day is inactive
    assert "ad_date|2026-09-30" in payloads(buttons)
    admin.press("ad_cal|2026-10")
    admin.press("ad_date|2026-10-05")
    _, buttons = bot.last_screen()
    assert labels(buttons)[:4] == ["08", "09", "10", "11"]
    admin.press("ad_hour|15")
    admin.press("ad_min|30")
    text, _ = bot.last_screen()
    assert "05.10.2026 в 15:30 (МСК)" in text
    admin.press("ad_confirm")

    conn = sqlite3.connect(ad.db.db_path)
    rows = conn.execute(
        "SELECT channel_ids, scheduled_at, text, is_ad, signature, media_list FROM scheduled_posts ORDER BY id"
    ).fetchall()
    conn.close()
    assert [json.loads(r[0]) for r in rows] == [["-501"], ["-502"]]
    assert all(r[1] == "2026-10-05 12:30:00" for r in rows)      # 15:30 MSK = 12:30 UTC
    assert all(r[2] == "<b>Скидки</b> до конца недели" for r in rows)
    assert all(r[3] == 1 and r[4] is None for r in rows)
    assert json.loads(rows[0][5]) == [{"type": "image", "file_id": "tok-1"}]
    assert not bot.sends_to(-501)                               # nothing published yet


def test_today_is_hidden_when_no_time_is_left(monkeypatch):
    monkeypatch.setattr(ad, "now_msk", lambda: datetime(2026, 9, 30, 23, 50))
    bot = FakeBot()
    admin = Admin(bot)
    reach_preview(admin)
    admin.press("ad_schedule")
    _, buttons = bot.last_screen()
    assert labels(buttons)[0] == "Завтра"


def test_hours_and_minutes_for_today_skip_the_past(monkeypatch):
    monkeypatch.setattr(ad, "now_msk", lambda: datetime(2026, 9, 30, 14, 20))
    bot = FakeBot()
    admin = Admin(bot)
    reach_preview(admin)
    admin.press("ad_schedule")
    admin.press("ad_date|2026-09-30")
    _, buttons = bot.last_screen()
    assert labels(buttons)[0] == "14"               # 14:30 and 14:45 are still ahead
    admin.press("ad_hour|14")
    _, buttons = bot.last_screen()
    assert labels(buttons)[:2] == ["14:30", "14:45"]


def test_confirm_refuses_a_time_that_has_passed(monkeypatch):
    clock = {"now": datetime(2026, 9, 30, 14, 20)}
    monkeypatch.setattr(ad, "now_msk", lambda: clock["now"])
    bot = FakeBot()
    admin = Admin(bot)
    reach_preview(admin)
    admin.press("ad_schedule")
    admin.press("ad_date|2026-09-30")
    admin.press("ad_hour|14")
    admin.press("ad_min|30")
    clock["now"] = datetime(2026, 9, 30, 14, 31)    # admin was slow
    admin.press("ad_confirm")
    conn = sqlite3.connect(ad.db.db_path)
    assert conn.execute("SELECT COUNT(*) FROM scheduled_posts").fetchone()[0] == 0
    conn.close()
    assert "Это время уже прошло. Выберите другое." in bot.answers()


def finish_by_publishing(admin):
    admin.press("ad_publish_now")


def finish_by_scheduling(admin):
    admin.press("ad_schedule")
    admin.press("ad_date|2026-10-05")
    admin.press("ad_hour|15")
    admin.press("ad_min|30")
    admin.press("ad_confirm")


@pytest.mark.parametrize("finish", [finish_by_publishing, finish_by_scheduling])
def test_result_leads_back_to_main_menu(monkeypatch, finish):
    """Issue #33: after scheduling, the result had only a Close button that left
    the chat empty. Both endings now keep the result and offer the main menu."""
    import handlers.start as start
    from handlers._kb import MAIN_MENU_TEXT

    monkeypatch.setattr(ad, "now_msk", lambda: datetime(2026, 9, 30, 12, 0))
    bot = FakeBot()
    admin = Admin(bot)
    start.register(admin.dp)
    reach_preview(admin)
    finish(admin)

    _, buttons = bot.last_screen()
    assert payloads(buttons) == ["back_to_main_menu"]
    assert labels(buttons) == ["Главное меню"]
    admin.press("back_to_main_menu")
    text, _ = bot.last_screen()
    assert text == MAIN_MENU_TEXT


def test_publish_error_is_reported_by_channel_name():
    bot = FakeBot(fail_channels={-502})
    admin = Admin(bot)
    reach_preview(admin)
    admin.press("ad_publish_now")
    text, _ = bot.last_screen()
    assert "Опубликовано (1): Канал А" in text
    assert "Ошибка (1): Канал Б (channel is not available)" in text


def test_second_press_does_not_publish_twice():
    bot = FakeBot()
    admin = Admin(bot)
    reach_preview(admin)
    admin.press("ad_publish_now")
    admin.press("ad_publish_now")
    assert len(bot.sends_to(-501)) == 1
    assert ad.STALE in bot.answers()


def test_lost_session_is_reported_not_crashed():
    bot = FakeBot()
    admin = Admin(bot)
    admin.press("ad_preview")          # e.g. after a restart: no data in memory
    assert bot.answers() == [ad.STALE]
    assert not [c for c in bot.calls if c[0] == "send"]


def test_old_media_commands_still_work():
    bot = FakeBot()
    admin = Admin(bot)
    admin.say("/ad")
    admin.say("Текст")
    admin.say("/skip")
    text, buttons = bot.last_screen()
    assert text == "Выберите город для рекламы:"
    assert "ad_city|1" in payloads(buttons)


def test_media_buttons_change_after_the_first_file():
    bot = FakeBot()
    admin = Admin(bot)
    admin.say("/ad")
    admin.say("Текст")
    _, buttons = bot.last_screen()
    assert labels(buttons)[0] == "Без медиа"
    admin.say(attachments=[photo("tok-1")])
    text, buttons = bot.last_screen()
    assert labels(buttons)[0] == "Готово"
    assert "Принято: 1 из 10." in text


def test_no_emoji_in_the_flow():
    """Decided 30.09: the new /ad has no emoji. Symbols used on purpose:
    ● ○ (signature switch), ✓ (selected channel), · (inactive calendar cell)."""
    allowed = set("●○✓·")
    bot = FakeBot()
    admin = Admin(bot)
    reach_preview(admin)
    admin.press("ad_schedule")
    admin.press("ad_cal|2026-10")
    texts = [c[2] for c in bot.calls if c[0] in ("send", "edit")]
    for att_call in [c for c in bot.calls if c[0] in ("send", "edit")]:
        texts += labels((att_call[3] or [{}])[-1].get("payload", {}).get("buttons", []))
    for text in texts:
        odd = [ch for ch in text if ord(ch) > 0x2000 and ch not in allowed]
        assert not odd, f"unexpected symbol in {text!r}: {odd}"


@pytest.mark.parametrize("year,month", [(2026, 9), (2026, 10), (2027, 2), (2027, 9)])
def test_calendar_fits_max_keyboard_limits(year, month):
    """MAX: at most 210 buttons, 30 rows, 7 buttons per row."""
    rows = ad._calendar_kb(year, month, datetime(2026, 9, 30, 12, 0))
    assert len(rows) <= 30
    assert all(len(r) <= 7 for r in rows)
    assert sum(len(r) for r in rows) <= 210
    assert all(b["text"].strip() for r in rows for b in r)   # no blank button text


def test_calendar_does_not_go_back_before_the_current_month():
    rows = ad._calendar_kb(2026, 9, datetime(2026, 9, 30, 12, 0))
    assert not any(p.startswith("ad_cal|2026-08") for p in payloads(rows))


def test_compose_text_cuts_the_text_not_the_signature():
    text = ad.compose_text("x" * 5000, "Подпись")
    assert len(text) == ad.TEXT_LIMIT
    assert text.endswith("\n\nПодпись")
