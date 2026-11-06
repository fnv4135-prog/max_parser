"""No dead ends (07.11, the customer: "after deleting in «Отложенные» the
message disappears and I have to press /start").

A crawler starts from every command, presses every button it sees (each kind
of button a few times, numbers aside) and types a wrong answer into every
input prompt. After each step the admin's chat must hold a screen to go on
from:
- the screen the bot drew last has buttons, and one of them leads out
  ("Главное меню", "Назад", "Отмена", "Закрыть", ...); the main menu is the root;
- the bot did not delete (or plan to delete) its screen leaving nothing.
A new screen without a way out fails here, not in the customer's chat.
"""
import sys
import types
from collections import deque
from datetime import datetime, timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
import state  # noqa: E402
from database import db  # noqa: E402
from fakes import ADMIN, CHAT, Admin, FakeBot, set_msk_now  # noqa: E402
from utils import clock  # noqa: E402

COMMANDS = ["/start", "/posts", "/scheduled", "/autopilot", "/today", "/stopwords", "/cities", "/channels",
            "/sources", "/help", "/ad", "/urgent", "/add_source", "/add_channel", "/parse_now"]
EXITS = ("Главное меню", "Назад", "Отмена", "Закрыть", "◀", "К посту", "К городам", "К сводке", "Готово", "Нет",
         "К списку")
MENU = ("Главное меню", "Закрыть")    # owner, 07.11: every screen has the main menu; «Закрыть» leads there
SAME_KIND = 3                      # buttons of one kind (digits aside) pressed at most this often
LAST = ("confirm_del_city_",)       # deleting the city ends the crawl's material: pressed at the very end
NOW = datetime(2026, 10, 7, 9, 0)  # МСК


def kind(payload: str) -> str:
    import re
    return re.sub(r"\d+", "N", payload)


class Chat:
    """What the admin sees: the bot's messages in the admin's chat with
    their buttons, minus the deleted ones."""

    def __init__(self, bot):
        self.bot = bot
        self.seen = 0
        self.messages = {}             # mid -> (text, buttons)
        self.order = []                # mids, last drawn last
        self.gone = set()

    def update(self):
        self.drawn = False
        for call in self.bot.calls[self.seen:]:
            if call[0] == "send" and call[1] == CHAT:
                self._draw(call[4], call[2], call[3])
            elif call[0] == "edit":
                old = self.messages.get(call[1], ("", []))[1]
                self._draw(call[1], call[2], old if call[3] is None else call[3], keep=call[3] is None)
            elif call[0] in ("delete", "delete_later"):
                self.gone.add(call[1])
        self.seen = len(self.bot.calls)

    def _draw(self, mid, text, attachments, keep=False):
        buttons = attachments if keep else [b for att in attachments or [] if att.get("type") == "inline_keyboard"
                                            for row in att["payload"]["buttons"] for b in row]
        self.messages[mid] = (str(text), buttons)
        self.drawn = mid
        self.gone.discard(mid)
        if mid in self.order:
            self.order.remove(mid)
        self.order.append(mid)

    def screen(self):
        alive = [m for m in self.order if m not in self.gone]
        return (alive[-1], *self.messages[alive[-1]]) if alive else None


def problem(chat: Chat):
    screen = chat.screen()
    if screen is None:
        return "nothing left in the chat"
    mid, text, buttons = screen
    if not buttons:
        return f"no buttons: {text[:70]!r}"
    if {"menu_posts", "menu_urgent"} <= {b.get("payload") for b in buttons}:
        return None                                      # the main menu is the root
    labels = [b.get("text", "") for b in buttons]
    if not any(any(e in t for e in EXITS) for t in labels):
        return f"no way out: {text[:60]!r} {labels[:6]}"
    if state.get_state(ADMIN) or any(t.startswith(("✅ Да", "❌ Нет", "Да", "Нет")) for t in labels):
        return None                                      # an input prompt or a Да/Нет question: its answer is the way
    if not any(any(e in t for e in MENU) for t in labels):
        return f"no main menu: {text[:60]!r} {labels[-4:]}"
    return None


def seed(monkeypatch):
    set_msk_now(monkeypatch, NOW)
    db.add_source(1, "vk", "club1", "club1")
    pids = []
    for i in range(3):
        db.add_post(post_id=f"vk_-1_{i}", source="vk", title="t", url="u", author="a", folder_id=1,
                    text=f"Новость номер {i}: на улице Ленина отремонтировали тротуар и поставили скамейки",
                    published_at=clock.utc_now() - timedelta(minutes=10 + i))
        pid = db.get_post_by_source_id(f"vk_-1_{i}")["id"]
        db.set_ai_model(pid, "test")
        pids.append(pid)
    db.save_autopilot_settings(1, is_enabled=1)
    db.add_scheduled_post(post_id=pids[0], channel_ids=["-501"], text="Новость в плане", folder_id=1,
                          scheduled_at=clock.msk_to_utc(NOW + timedelta(hours=2)))
    from database import ORIGIN_ADMIN
    db.add_scheduled_post(post_id=pids[1], channel_ids=["-501"], text="Отложенная новость", folder_id=1,
                          origin=ORIGIN_ADMIN, scheduled_at=clock.msk_to_utc(NOW + timedelta(hours=3)))
    db.add_stop_word("казино")
    db.set_urgent_mode([1], "manual")
    assert db.queue_urgent(pids[2], "пожар")
    db.set_urgent_approved(pids[2], needs_media=False, at=clock.utc_now())


@pytest.fixture
def crawl(monkeypatch):
    monkeypatch.setenv("ADMIN_NOTICES", "")              # off on the server: no "План на сегодня" summary
    seed(monkeypatch)
    bot = FakeBot()
    import bot_instance
    monkeypatch.setattr(bot_instance, "_bot", bot, raising=False)
    later = lambda b, mid, delay=0: bot.calls.append(("delete_later", str(mid)))     # noqa: E731
    for module in ("handlers.schedule", "handlers.stopwords", "handlers.sources", "handlers.publish_channels",
                   "handlers.post_edit", "utils.delete_utils"):
        mod = sys.modules.get(module) or __import__(module, fromlist=["x"])
        if hasattr(mod, "delete_message_later"):
            monkeypatch.setattr(mod, "delete_message_later", later)
    import scheduler.jobs as jobs

    async def nothing():
        return None
    for name in ("parse_vk_and_save", "parse_rss_and_save"):
        monkeypatch.setattr(jobs, name, nothing)
    import handlers.parse_now as parse_now
    for name in ("parse_vk_and_save", "parse_rss_and_save"):
        if hasattr(parse_now, name):
            monkeypatch.setattr(parse_now, name, nothing)
    return bot


def test_every_screen_has_a_way_on(crawl, caplog):
    import logging
    caplog.set_level(logging.ERROR)
    bot = crawl
    a = Admin(bot, build=main._build_dispatcher)
    chat = Chat(bot)
    found, counts, typed = {}, {}, set()
    queue = deque()

    last = []

    def step(label, action):
        errors = len(caplog.records)
        before = chat.screen()
        action()
        chat.update()
        trouble = problem(chat)
        if before and before[0] in chat.gone and not chat.drawn:
            trouble = f"the screen was removed: {before[1][:60]!r}"
        elif chat.drawn and chat.drawn in chat.gone:
            trouble = f"the new screen is removed: {chat.messages[chat.drawn][0][:60]!r}"
        for r in caplog.records[errors:]:
            if r.levelno >= logging.ERROR:
                found.setdefault(f"ERROR in the log: {r.getMessage()[:120]}", label)
        if trouble:
            found.setdefault(trouble, label)
        screen = chat.screen()
        for b in (screen[2] if screen else []):
            p = b.get("payload")
            if p and p.startswith(LAST):
                last.append(p)
            elif p and counts.get(kind(p), 0) < SAME_KIND:
                counts[kind(p)] = counts.get(kind(p), 0) + 1
                queue.append(p)
        waiting = state.get_state(ADMIN)
        if waiting and waiting not in typed:             # an input prompt: a wrong answer must not strand
            typed.add(waiting)
            step(f"{label} -> type '???' ({waiting})", lambda: a.say("???"))
            state.clear_state(ADMIN)

    for command in COMMANDS:
        step(command, lambda c=command: a.say(c))
        while queue:
            payload = queue.popleft()
            step(f"{command} .. {payload}", lambda p=payload: a.press(p))
    for payload in dict.fromkeys(last):
        step(f"(last) {payload}", lambda p=payload: a.press(p))
    assert len(counts) > 120, f"the crawl reached only {len(counts)} kinds of buttons"
    report = "\n".join(f"{where}: {what}" for what, where in found.items())
    assert not found, f"{len(found)} dead ends:\n{report}"
