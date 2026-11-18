"""A Telegram cycle does not redo known posts, and reports itself (#23).

04.10: a Telegram cycle took 63-84 minutes for ~67 new posts. Every message read
from a channel had its photo downloaded and uploaded to MAX and its video
downloaded, and only then the job dropped the posts already in the database -
nearly all of them. Now a known post is skipped before any media work, the set
of posts taken from a channel is the same as before, and each cycle writes one
[TG_CYCLE] line: duration, outcome per source, known and new posts, time spent
on photos and videos, the slowest sources.

Only Telegram and MAX are faked; the parser, the job and the database are real.
"""
import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest


from telethon.errors import ChannelPrivateError, FloodWaitError  # noqa: E402
from telethon.tl.types import Channel, ChatPhotoEmpty  # noqa: E402

from bots_core.prints import Match  # noqa: E402
from database import Original, RepeatCheck  # noqa: E402
from database import db  # noqa: E402
from parsers import tg_parser  # noqa: E402

# A day ago, not a fixed date: posts older than POST_MEMORY_DAYS are not taken (#88)
START = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(days=1)


class Msg:
    """A Telegram message as the parser reads it: id, date, text, maybe a
    photo, maybe part of an album."""

    def __init__(self, mid, photo=True, grouped_id=None, text=None):
        self.id = mid
        self.date = START + timedelta(minutes=mid)        # a higher id is newer
        self.text = self.message = text if text is not None else f"Новость номер {mid} про город"
        self.photo = object() if photo else None
        self.video = self.document = self.media = None
        self.grouped_id = grouped_id

    async def download_media(self, file):
        with open(file, "wb") as f:
            f.write(b"jpeg")
        return file


class FakeTelegram:
    def __init__(self, messages):
        self.messages = messages
        self.read_error = None

    def iter_messages(self, entity, limit=None):
        messages, error = sorted(self.messages, key=lambda m: m.id, reverse=True)[:limit], self.read_error

        async def gen():
            if error:
                raise error
            for m in messages:
                yield m
        return gen()

    async def get_entity(self, link):
        return Channel(id=7, title="Канал", photo=ChatPhotoEmpty(), date=None, access_hash=70, username="chan")

    async def download_media(self, message, file=None):      # TelegramClient.download_media
        return await message.download_media(file)


class FakeMax:
    def __init__(self):
        self.uploads = 0

    async def upload_image_file(self, path):
        self.uploads += 1
        return {"photos": {"x": {"token": f"tok-{self.uploads}"}}}


def parser_with(messages):
    max_bot = FakeMax()
    parser = tg_parser.TelegramParser(1, "hash", "phone", bot=max_bot)
    parser.client = FakeTelegram(messages)
    return parser, max_bot


def collect(parser, limit=10):
    return asyncio.run(parser._collect_posts(object(), "Канал", "chan", limit))


def known(*mids):
    for mid in mids:
        db.add_post(post_id=f"tg_chan_{mid}", source="telegram", title="t", text=f"Известная {mid}",
                    url="u", author="a", folder_id=1)


# --- known posts are skipped before media -------------------------------------------------

def test_known_post_is_not_downloaded_or_uploaded_again():
    known(2)
    parser, max_bot = parser_with([Msg(1), Msg(2), Msg(3)])
    posts = collect(parser)
    assert [p.post_id for p in posts] == ["tg_chan_3", "tg_chan_1"]
    assert max_bot.uploads == 2                                  # not 3
    assert (parser.stats.messages, parser.stats.known, parser.stats.photos) == (3, 1, 2)


def test_known_album_is_skipped_too():
    known(10)
    parser, max_bot = parser_with([Msg(10, grouped_id=5), Msg(11, grouped_id=5), Msg(12)])
    posts = collect(parser)
    assert [p.post_id for p in posts] == ["tg_chan_12"]
    assert max_bot.uploads == 1


def test_the_same_posts_are_taken_as_before():
    """The newest `limit` posts of the channel, as before: a known post still
    takes its place in the limit, an older new post beyond it is not taken."""
    known(3)
    parser, max_bot = parser_with([Msg(1), Msg(2), Msg(3)])
    posts = collect(parser, limit=2)
    assert [p.post_id for p in posts] == ["tg_chan_2"]
    assert max_bot.uploads == 1


def test_newest_post_first_albums_included():
    """Albums are gathered apart from single messages; the newest post wins the
    limit whichever kind it is."""
    parser, _ = parser_with([Msg(1), Msg(2), Msg(5, grouped_id=9), Msg(6, grouped_id=9)])
    posts = collect(parser, limit=1)
    assert [p.post_id for p in posts] == ["tg_chan_5"]


def test_ad_post_does_not_use_up_the_limit():
    parser, _ = parser_with([Msg(1), Msg(2), Msg(3, text="Реклама. erid: 2VtzqwXyZ")])
    posts = collect(parser, limit=2)
    assert [p.post_id for p in posts] == ["tg_chan_2", "tg_chan_1"]


# --- the outcome of each source -------------------------------------------------------------

@pytest.fixture
def identity():
    """The shared book of both bots: real core code on this test's own file (conftest)."""
    return tg_parser.tg_identity


def outcome_of(parser, channel):
    asyncio.run(parser.get_channel_posts(channel, limit=5))
    return parser.outcome


def test_outcomes(identity, monkeypatch):
    parser, _ = parser_with([Msg(1, photo=False)])
    assert outcome_of(parser, "good_channel") == "ok"

    identity.save_flood_wait("paused", 600, resolved_by="news_parser")
    assert outcome_of(parser, "paused") == "waiting"

    async def flood(link):
        raise FloodWaitError(request=None, capture=30)
    monkeypatch.setattr(parser.client, "get_entity", flood)
    assert outcome_of(parser, "flooded") == "flood"

    async def private(link):
        raise ChannelPrivateError(request=None)
    monkeypatch.setattr(parser.client, "get_entity", private)
    assert outcome_of(parser, "closed") == "not_member"

    async def reset(link):
        raise ConnectionError("reset")
    monkeypatch.setattr(parser.client, "get_entity", reset)
    assert outcome_of(parser, "offline") == "network"


def test_invite_outcomes_are_mapped(identity):
    parser, _ = parser_with([])
    parser.invite_outcomes["+AAA"] = "cached"

    async def invite(channel, invite_hash, limit):
        return [], False
    parser._invite_posts = invite
    assert outcome_of(parser, "+AAA") == "ok"
    parser.invite_outcomes["+AAA"] = "dead_skipped"
    assert outcome_of(parser, "+AAA") == "dead"


# --- the cycle line ---------------------------------------------------------------------------

def test_cycle_writes_one_line(identity, monkeypatch, caplog):
    from scheduler import jobs
    known(2)
    tg = FakeTelegram([Msg(1), Msg(2), Msg(3)])

    async def fake_client(*args, **kwargs):
        return tg

    async def no_sleep(*_):
        return None

    identity.save_flood_wait("paused_channel", 600, resolved_by="news_parser")
    monkeypatch.setattr(tg_parser, "get_tg_client", fake_client)
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(jobs, "get_bot", lambda: object())
    monkeypatch.setattr("random.shuffle", lambda items: None)
    for name in ("TG_API_ID", "TG_API_HASH", "TG_PHONE"):
        monkeypatch.setenv(name, "1")
    max_bot = FakeMax()
    real_init = tg_parser.TelegramParser.__init__

    def init_with_max(self, *args, **kwargs):
        kwargs["bot"] = max_bot
        real_init(self, *args, **kwargs)
    monkeypatch.setattr(tg_parser.TelegramParser, "__init__", init_with_max)
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT INTO sources (id, folder_id, type, value, name) VALUES (?, 1, 'telegram', ?, ?)",
                     [(41, "https://t.me/chan", "a"), (42, "https://t.me/paused_channel", "b")])
    conn.commit()
    conn.close()

    with caplog.at_level(logging.INFO):
        asyncio.run(jobs.parse_telegram_and_save())

    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[TG_CYCLE]")]
    assert "sources=2 ok=1 waiting=1 flood=0" in line
    assert "messages=3 known=1 new=2 photo=2/" in line
    assert "slowest=" in line and ("41:" in line and "42:" in line)
    assert max_bot.uploads == 2
    assert db.post_exists("tg_chan_1") and db.post_exists("tg_chan_3")


def _run_cycle(monkeypatch, messages, folder_id=4):
    """One real Telegram cycle over a channel with these messages; Telegram
    and MAX faked. Returns the pauses the cycle made."""
    from scheduler import jobs
    tg = FakeTelegram(messages)
    sleeps = []

    async def fake_client(*args, **kwargs):
        return tg

    async def record_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(tg_parser, "get_tg_client", fake_client)
    monkeypatch.setattr(jobs.asyncio, "sleep", record_sleep)
    monkeypatch.setattr(jobs, "get_bot", lambda: object())
    for name in ("TG_API_ID", "TG_API_HASH", "TG_PHONE"):
        monkeypatch.setenv(name, "1")
    real_init = tg_parser.TelegramParser.__init__

    def init_with_max(self, *args, **kwargs):
        kwargs["bot"] = FakeMax()
        real_init(self, *args, **kwargs)
    monkeypatch.setattr(tg_parser.TelegramParser, "__init__", init_with_max)
    conn = sqlite3.connect(db.db_path)
    conn.execute("INSERT INTO sources (id, folder_id, type, value, name) VALUES (41, ?, 'telegram', "
                 "'https://t.me/chan', 'a')", (folder_id,))
    conn.commit()
    conn.close()
    asyncio.run(jobs.parse_telegram_and_save())
    return sleeps


def test_cycle_queues_urgent_posts_without_waiting_for_the_model(identity, monkeypatch):
    """05.10: 94 urgent checks waited 62 minutes inside the cycles. The cycle
    now only queues an urgent post; the 0.5 s pause per post is gone too."""
    from utils import ai_filter

    async def no_model(*args, **kwargs):
        raise AssertionError("the cycle must not wait for the model")

    db.add_urgent_word("дтп")
    db.set_urgent_mode([4], "manual")                          # the cycle's city
    monkeypatch.setattr(ai_filter, "classify_post", no_model)
    messages = [Msg(1, text="ДТП на Ленина"), Msg(2)]
    for message in messages:
        message.date = datetime.now(timezone.utc) - timedelta(minutes=10)    # urgent news is fresh news
    sleeps = _run_cycle(monkeypatch, messages)

    urgent = db.get_urgent(db.get_post_by_source_id("tg_chan_1")["id"])
    assert (urgent["urgent_status"], urgent["word"]) == ("check", "дтп")
    assert db.get_urgent(db.get_post_by_source_id("tg_chan_2")["id"]) is None
    assert sleeps == [2.0, 0, 0]          # the pause before the source, then no pause per post


def test_cycle_keeps_the_raw_text(identity, monkeypatch):
    """#53: the text as the channel sent it is kept next to the cleaned one."""
    raw = "Открыли новый сквер на Ленина.\n\nПодпишитесь на наш канал"
    _run_cycle(monkeypatch, [Msg(1, text=raw), Msg(5, grouped_id=9, text=raw), Msg(6, grouped_id=9, text="")])
    for key in ("tg_chan_1", "tg_chan_5"):                 # a single message and an album
        post = db.get_post_by_source_id(key)
        assert (post["text"], post["text_raw"]) == ("Открыли новый сквер на Ленина.", raw)


def test_duration_format():
    from scheduler import jobs
    assert jobs._duration(41.2) == "41s"
    assert jobs._duration(558) == "9.3m"


# --- the circuit breaker counts only answers from Telegram (#11) -----------------------------

@pytest.mark.parametrize("outcomes,successes", [
    (["ok", "network", "ok"], 2),
    (["network", "network"], 0),           # a network failure is not a success
    (["waiting", "dead"], 0),              # no request to Telegram, nothing learned
    (["not_member", "other"], 2),          # Telegram answered: the API works
])
def test_breaker_success_only_when_telegram_answered(monkeypatch, outcomes, successes):
    from scheduler import jobs
    calls = {"success": 0, "error": 0}
    monkeypatch.setattr(jobs.cb_tg, "record_success", lambda st: calls.__setitem__("success", calls["success"] + 1))
    monkeypatch.setattr(jobs.cb_tg, "record_error", lambda st, code=None: calls.__setitem__("error", calls["error"] + 1))
    monkeypatch.setattr(jobs.cb_tg, "is_open", lambda st: False)
    sequence = iter(outcomes)

    async def fake_posts(self, channel, limit=10):
        self.outcome = next(sequence)
        return [], False

    async def fake_client(*args, **kwargs):
        return FakeTelegram([])

    async def no_sleep(*_):
        return None

    monkeypatch.setattr(tg_parser.TelegramParser, "get_channel_posts", fake_posts)
    monkeypatch.setattr(tg_parser, "get_tg_client", fake_client)
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(jobs, "get_bot", lambda: object())
    monkeypatch.setattr("random.shuffle", lambda items: None)
    for name in ("TG_API_ID", "TG_API_HASH", "TG_PHONE"):
        monkeypatch.setenv(name, "1")
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT INTO sources (id, folder_id, type, value, name) VALUES (?, 1, 'telegram', ?, ?)",
                     [(50 + i, f"https://t.me/chan{i}", "a") for i in range(len(outcomes))])
    conn.commit()
    conn.close()
    asyncio.run(jobs.parse_telegram_and_save())
    assert calls == {"success": successes, "error": 0}


def test_flood_streak_is_not_reset_by_a_network_failure(monkeypatch):
    """flood, network, flood, flood: three FloodWaits on different channels in a
    row (the network failure between them says nothing) - the breaker gets one
    error."""
    from scheduler import jobs
    errors = []
    monkeypatch.setattr(jobs.cb_tg, "record_success", lambda st: None)
    monkeypatch.setattr(jobs.cb_tg, "record_error", lambda st, code=None: errors.append(st) or False)
    monkeypatch.setattr(jobs.cb_tg, "is_open", lambda st: False)
    sequence = iter([("flood", True), ("network", False), ("flood", True), ("flood", True)])

    async def fake_posts(self, channel, limit=10):
        self.outcome, flood = next(sequence)
        return [], flood

    async def fake_client(*args, **kwargs):
        return FakeTelegram([])

    async def no_sleep(*_):
        return None

    monkeypatch.setattr(tg_parser.TelegramParser, "get_channel_posts", fake_posts)
    monkeypatch.setattr(tg_parser, "get_tg_client", fake_client)
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(jobs, "get_bot", lambda: object())
    monkeypatch.setattr("random.shuffle", lambda items: None)
    for name in ("TG_API_ID", "TG_API_HASH", "TG_PHONE"):
        monkeypatch.setenv(name, "1")
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT INTO sources (id, folder_id, type, value, name) VALUES (?, 1, 'telegram', ?, ?)",
                     [(60 + i, f"https://t.me/fl{i}", "a") for i in range(4)])
    conn.commit()
    conn.close()
    asyncio.run(jobs.parse_telegram_and_save())
    assert errors == ["tg"]


def test_repeats_are_counted_not_logged_one_by_one(identity, monkeypatch, caplog):
    """#14: one [DEDUP] line per repeat was 53% of the log on 06.10 (14 205 of
    26 731 lines). A copy is DEBUG now; the count is in the summary line. A
    retelling (post prints, 18.11) is INFO - tests/test_prints.py."""
    from scheduler import jobs
    monkeypatch.setattr(jobs.db, "find_repeat",
                        lambda folder_id, text: RepeatCheck(Match(Original(7, "x"), 1.0) if text.startswith("Открыли") else None, 0))
    with caplog.at_level(logging.INFO):
        _run_cycle(monkeypatch, [Msg(1, text="Открыли новый сквер на Ленина"),
                                 Msg(2, text="Открыли новый мост через реку"),
                                 Msg(3, text="Длинная новость. " * 300)])     # > 4000 chars: skipped, not a repeat
    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert not [line for line in lines if "[DEDUP]" in line]
    [summary] = [line for line in lines if line.startswith("Telegram готово.")]
    assert summary == "Telegram готово. добавлено=0 повторы=2 длинные=1"     # a long post is not a repeat


def test_a_post_the_write_refused_as_a_repeat_is_counted_as_a_repeat(identity, monkeypatch, caplog):
    """The VK collection wrote a retelling while this post's photo was
    downloading: the write refuses it as a repeat (post prints, 18.11) - a
    repeat in the summary, not a failed write."""
    from scheduler import jobs

    def refused(post, folder_id, checked_to=None):
        jobs.db.reject_post(post.post_id, folder_id, "duplicate")     # what add_post does with a repeat
        return False

    monkeypatch.setattr(jobs, "_add_post", refused)
    with caplog.at_level(logging.INFO):
        _run_cycle(monkeypatch, [Msg(1, text="Открыли новый сквер на Ленина")])
    [summary] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Telegram готово.")]
    assert summary == "Telegram готово. добавлено=0 повторы=1"


# --- the channel is the cleaner's source (bots-core v0.4.0) ---------------------------------

def test_cleaner_knows_the_channel_title_and_its_own_posts():
    """A line that is the channel's own title (two words or more) and a digest
    of the channel's own posts are cut."""
    digest = "\n".join(f"🔘Новость дня номер {i} [читать](https://t.me/chan/{100 + i})" for i in range(3))
    parser, _ = parser_with([Msg(1, text=f"Пожар на улице Ленина потушили за час.\n\n{digest}\n\nНовости канала")])
    posts = asyncio.run(parser._collect_posts(object(), "Новости канала", "chan", 10))
    assert [p.text for p in posts] == ["Пожар на улице Ленина потушили за час."]
    assert "Новости канала" in posts[0].text_raw and "t.me/chan/100" in posts[0].text_raw
