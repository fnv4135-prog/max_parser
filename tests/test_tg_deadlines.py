"""Every Telegram call has a deadline (principle 9, bots-core v0.6.0, #8 and #23).

12.10.2026 one Telethon request without a deadline stopped news_parser's
collection for three days. Now a request, a download, a channel and the whole
cycle have deadlines; running over is an outcome (`timeout`), the hung client
is replaced, and a post interrupted half-way is not lost: it comes next cycle.

Only Telegram and MAX are faked; the parser, the job, the database and the
shared book (bots_core.tg_identity, its own file per test) are real."""
import asyncio
import logging
import sqlite3
import types

from telethon.errors import ChannelInvalidError, ChannelPrivateError, FloodWaitError

from bots_core import telegram, tg_identity
from database import db
from parsers import tg_parser
from test_tg_cycle import FakeMax, FakeTelegram, Msg


async def forever():
    await asyncio.Event().wait()


class Session:
    closed = 0

    def close(self):
        self.closed += 1


class Client(FakeTelegram):
    """FakeTelegram that can hang where the real one did, and can be disconnected."""

    def __init__(self, messages=(), hang=()):
        super().__init__(list(messages))
        self.hang = set(hang)
        self.session = Session()
        self.disconnected = 0

    def iter_messages(self, entity, limit=None):
        if "read" in self.hang:
            async def stuck():
                await forever()
                yield
            return stuck()
        return super().iter_messages(entity, limit)

    async def download_media(self, message, file=None):
        if "download" in self.hang:
            with open(file + ".mp4", "wb") as f:
                f.write(b"half")
            await forever()
        return await super().download_media(message, file)

    async def disconnect(self):
        self.disconnected += 1


def use_clients(monkeypatch, *clients):
    """The first client is connected now; each reconnect (get_tg_client) hands
    out the next one, the last one stays."""
    queue = list(clients[1:]) or [clients[0]]

    async def get_client(*args, **kwargs):
        tg_parser._tg_client = queue.pop(0) if len(queue) > 1 else queue[0]
        return tg_parser._tg_client
    monkeypatch.setattr(tg_parser, "get_tg_client", get_client)
    tg_parser._tg_client = clients[0]


def parser_on(client, monkeypatch, *more):
    use_clients(monkeypatch, client, *more)
    parser = tg_parser.TelegramParser(1, "hash", "phone", bot=FakeMax())
    parser.client = client
    return parser


def fetch(parser, channel="chan"):
    return asyncio.run(parser.get_channel_posts(channel, limit=5))


# --- a request ---------------------------------------------------------------------------

def test_a_hanging_read_is_a_timeout_and_the_client_is_replaced(monkeypatch, caplog):
    monkeypatch.setattr(telegram, "REQUEST_SECONDS", 0.05)
    stuck, fresh = Client([Msg(1)], hang={"read"}), Client([Msg(1)])
    parser = parser_on(stuck, monkeypatch, fresh)

    assert fetch(parser) == ([], False)
    assert parser.outcome == "timeout"
    assert stuck.disconnected == 1 and stuck.session.closed == 1
    assert parser.client is fresh and tg_parser._tg_client is fresh
    assert "[TG_TIMEOUT] read 15 messages" in caplog.text

    posts, _ = fetch(parser)                       # the next channel works on the new client
    assert parser.outcome == "ok" and [p.post_id for p in posts] == ["tg_chan_1"]


def test_a_hanging_video_is_a_timeout_not_a_failed_video(monkeypatch, tmp_path):
    """A failed video drops the post for good; a timeout must not: the post
    comes again next cycle, and no half file is left on disk."""
    monkeypatch.setattr(telegram, "VIDEO_SECONDS", 0.05)
    message = Msg(1, photo=False)
    message.video = types.SimpleNamespace(attributes=[], size=None)
    message.media = "video-media"
    parser = parser_on(Client([message], hang={"download"}), monkeypatch, Client([message]))
    videos = tmp_path / "videos"
    parser.video_path = str(videos)

    assert fetch(parser) == ([], False)
    assert parser.outcome == "timeout"
    assert not parser.intake.seen("tg_chan_1")               # not remembered as rejected
    assert list(videos.iterdir()) == []                       # the half file is removed


def test_a_hanging_resolve_saves_nothing_in_the_book(monkeypatch):
    monkeypatch.setattr(telegram, "REQUEST_SECONDS", 0.05)
    stuck = Client([Msg(1)])

    async def hang(link):
        await forever()
    stuck.get_entity = hang
    parser = parser_on(stuck, monkeypatch, Client([Msg(1)]))
    fetch(parser, "new_channel")
    assert parser.outcome == "timeout" and tg_identity.get_cached_peer("new_channel") is None


def test_a_lost_reconnect_does_not_poison_the_next_channel(monkeypatch):
    """The new client did not connect: the error goes to the cycle, and the
    next channel connects by itself instead of using the dead client."""
    monkeypatch.setattr(telegram, "REQUEST_SECONDS", 0.05)
    stuck, fresh = Client([Msg(1)], hang={"read"}), Client([Msg(1)])
    parser = parser_on(stuck, monkeypatch)
    calls = []

    async def get_client(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("no network")
        return fresh
    monkeypatch.setattr(tg_parser, "get_tg_client", get_client)
    try:
        fetch(parser)
    except ConnectionError:
        pass
    assert parser.client is None
    posts, _ = fetch(parser)
    assert parser.client is fresh and parser.outcome == "ok" and len(posts) == 1


# --- FloodWait and the shared book -------------------------------------------------------

def test_flood_while_reading_a_known_channel_keeps_its_record(monkeypatch):
    """Before v0.6.0 the record was dropped and the channel resolved again -
    one more request under Telegram's pause."""
    tg_identity.save_resolved("chan", peer_id=7, access_hash=70, title="Канал", resolved_by="news_parser")
    client = Client([Msg(1)])
    client.read_error = FloodWaitError(request=None, capture=120)
    resolves = []
    real_get_entity = client.get_entity

    async def get_entity(link):
        resolves.append(link)
        return await real_get_entity(link)
    client.get_entity = get_entity
    parser = parser_on(client, monkeypatch)

    assert fetch(parser) == ([], True)
    assert parser.outcome == "flood" and resolves == []
    assert tg_identity.get_cached_peer("chan") is not None


def test_the_invite_pause_is_in_the_shared_book_and_survives_a_restart(monkeypatch):
    client = Client()

    async def flood(link):
        raise FloodWaitError(request=None, capture=600)
    client.get_entity = flood
    parser = parser_on(client, monkeypatch)
    assert fetch(parser, "+HASH1") == ([], True)
    tg_identity._method_floods.clear()                         # a restart: process memory is gone
    assert tg_identity.method_paused_until(tg_parser.INVITE_METHOD) is not None
    assert fetch(parser_on(client, monkeypatch), "+HASH2") == ([], False)
    assert parser.invite_outcomes == {"+HASH1": "flood"}


# --- the cycle ---------------------------------------------------------------------------

def run_cycle(monkeypatch, caplog, client, sources, fresh=None, bot=None):
    from scheduler import jobs

    async def no_sleep(*_):
        return None
    use_clients(monkeypatch, client, client, *([fresh] if fresh else []))    # the cycle connects first too
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(jobs, "get_bot", lambda: object())
    monkeypatch.setattr("random.shuffle", lambda items: None)
    for name in ("TG_API_ID", "TG_API_HASH", "TG_PHONE"):
        monkeypatch.setenv(name, "1")
    max_bot = bot or FakeMax()
    real_init = tg_parser.TelegramParser.__init__

    def init_with_max(self, *args, **kwargs):
        kwargs["bot"] = max_bot
        real_init(self, *args, **kwargs)
    monkeypatch.setattr(tg_parser.TelegramParser, "__init__", init_with_max)
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT INTO sources (id, folder_id, type, value, name) VALUES (?, 1, 'telegram', ?, ?)",
                     sources)
    conn.commit()
    conn.close()
    with caplog.at_level(logging.INFO):
        asyncio.run(jobs.parse_telegram_and_save())
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[TG_CYCLE]")]
    return line


def test_the_cycle_stops_at_its_deadline_and_counts_the_rest(monkeypatch, caplog):
    from scheduler import jobs
    now = [0.0]
    real_deadline = telegram.Deadline
    monkeypatch.setattr(jobs.telegram, "Deadline", lambda seconds: real_deadline(seconds, clock=lambda: now[0]))
    client = Client([Msg(1)])
    real_iter = client.iter_messages

    def slow_read(entity, limit=None):
        now[0] += jobs.TG_CYCLE_SECONDS + 1                       # the first channel eats the cycle
        return real_iter(entity, limit)
    client.iter_messages = slow_read

    line = run_cycle(monkeypatch, caplog, client,
                     [(41, "https://t.me/chan", "a"), (42, "https://t.me/two", "b"), (43, "https://t.me/three", "c")])
    assert "sources=1 ok=1" in line and " not_reached=2" in line
    assert "[TG_TIMEOUT] cycle: 50 min are over, 2 sources not read this cycle" in caplog.text


def test_a_channel_over_its_deadline_is_cut_and_the_next_one_is_read(monkeypatch, caplog):
    """MAX hangs on a photo upload: no Telegram request is late, but the channel
    as a whole is - the channel deadline cuts it, the cycle goes on."""
    monkeypatch.setattr(telegram, "CHANNEL_SECONDS", 0.2)

    class HangingMax(FakeMax):
        async def upload_image_file(self, path):
            if not getattr(self, "hung", False):
                self.hung = True
                await forever()
            return await super().upload_image_file(path)

    first, fresh = Client([Msg(1)]), Client([Msg(1)])
    # the fake Telegram finds every name as the same channel "chan": the cut
    # channel's post is not saved, the next channel saves the same post id
    line = run_cycle(monkeypatch, caplog, first, [(41, "https://t.me/chan", "a"), (42, "https://t.me/chan2", "b")],
                     fresh=fresh, bot=HangingMax())
    assert "sources=2 ok=1 " in line and " timeout=1 " in line and "not_reached" not in line
    assert first.disconnected == 1                              # the client is replaced after the cut
    assert "[TG_TIMEOUT] channel 41" in caplog.text
    assert db.post_exists("tg_chan_1")                          # by channel 42, read on the new client


def test_an_unavailable_shared_book_does_not_stop_the_cycle(monkeypatch, caplog):
    """A channel this process already knows is read from memory; unknown ones wait
    (test_unknown_channels_wait_while_the_book_is_down)."""
    tg_identity.save_resolved("chan", peer_id=7, access_hash=70, title="Канал", resolved_by="max_parser")
    monkeypatch.setenv("TG_IDENTITY_DB", "/nonexistent-dir/tg_identity.db")
    line = run_cycle(monkeypatch, caplog, Client([Msg(1)]), [(41, "https://t.me/chan", "a")])
    assert "ok=1 " in line and " shared_store=unavailable " in line
    assert db.post_exists("tg_chan_1")


def test_a_healthy_cycle_line_has_no_new_fields(monkeypatch, caplog):
    line = run_cycle(monkeypatch, caplog, Client([Msg(1)]), [(41, "https://t.me/chan", "a")])
    assert " timeout=0 " in line and "not_reached" not in line and "shared_store" not in line


def test_a_channel_never_runs_past_the_cycle_deadline(monkeypatch, caplog):
    """The last channel of a cycle gets what is left of the cycle, not 5 more minutes."""
    import time
    from scheduler import jobs
    monkeypatch.setattr(jobs, "TG_CYCLE_SECONDS", 0.3)
    monkeypatch.setattr(jobs, "TG_MIN_CHANNEL_SECONDS", 0.05)

    class HangingMax(FakeMax):
        async def upload_image_file(self, path):
            await forever()

    started = time.monotonic()
    line = run_cycle(monkeypatch, caplog, Client([Msg(1)]), [(41, "https://t.me/chan", "a")],
                     fresh=Client([Msg(1)]), bot=HangingMax())
    assert time.monotonic() - started < 5
    assert " timeout=1 " in line


def test_little_left_of_the_cycle_is_not_reached_not_a_timeout(monkeypatch, caplog):
    """A channel started with seconds to go would only be cut and cost a reconnect."""
    from scheduler import jobs
    monkeypatch.setattr(jobs, "TG_CYCLE_SECONDS", 5)            # less than TG_MIN_CHANNEL_SECONDS
    client = Client([Msg(1)])
    line = run_cycle(monkeypatch, caplog, client, [(41, "https://t.me/chan", "a")])
    assert "sources=0 " in line and " timeout=0 " in line and " not_reached=1" in line
    assert client.disconnected == 0


# --- review of v0.6.0 ------------------------------------------------------------------------

def known_channel():
    tg_identity.save_resolved("chan", peer_id=7, access_hash=70, title="Канал", resolved_by="news_parser")


def count_resolves(client):
    resolves = []
    real_get_entity = client.get_entity

    async def get_entity(link):
        resolves.append(link)
        return await real_get_entity(link)
    client.get_entity = get_entity
    return resolves


def test_a_network_failure_keeps_the_shared_record(monkeypatch):
    """The old delete had no commit, so it never happened; the core's does. A
    network failure must not erase the book of both bots."""
    known_channel()
    client = Client([Msg(1)])
    client.read_error = ConnectionError("Cannot send requests while disconnected")
    resolves = count_resolves(client)
    parser = parser_on(client, monkeypatch)
    assert fetch(parser) == ([], False)
    assert parser.outcome == "network" and resolves == []
    assert tg_identity.get_cached_peer("chan") is not None


def test_a_closed_channel_keeps_its_record_too(monkeypatch):
    known_channel()
    client = Client([Msg(1)])
    client.read_error = ChannelPrivateError(request=None)
    resolves = count_resolves(client)
    parser = parser_on(client, monkeypatch)
    fetch(parser)
    assert parser.outcome == "not_member" and resolves == []
    assert tg_identity.get_cached_peer("chan") is not None


def test_a_stale_record_is_dropped_and_the_channel_found_again(monkeypatch):
    known_channel()
    client = Client([Msg(1)])
    reads = []
    real_iter = client.iter_messages

    def iter_messages(entity, limit=None):
        reads.append(entity)
        if len(reads) == 1:                                     # the old access_hash
            client.read_error = ChannelInvalidError(request=None)
        else:
            client.read_error = None
        return real_iter(entity, limit)
    client.iter_messages = iter_messages
    resolves = count_resolves(client)
    parser = parser_on(client, monkeypatch)
    posts, _ = fetch(parser)
    assert parser.outcome == "ok" and resolves == ["chan"] and len(posts) == 1


def test_posts_built_before_a_timeout_are_kept(monkeypatch):
    """The second photo hangs: the first post (its photo already in MAX) is saved."""
    monkeypatch.setattr(telegram, "PHOTO_SECONDS", 0.05)
    client = Client([Msg(1), Msg(2)])
    real_download = client.download_media
    downloads = []

    async def download_media(message, file=None):
        downloads.append(message.id)
        if len(downloads) == 2:
            await forever()
        return await real_download(message, file)
    client.download_media = download_media
    parser = parser_on(client, monkeypatch, Client([Msg(1), Msg(2)]))
    posts, _ = fetch(parser)
    assert parser.outcome == "timeout" and [p.post_id for p in posts] == ["tg_chan_2"]


def test_the_cycle_saves_what_a_cut_channel_built(monkeypatch, caplog):
    monkeypatch.setattr(telegram, "CHANNEL_SECONDS", 0.2)

    class SecondUploadHangs(FakeMax):
        async def upload_image_file(self, path):
            if self.uploads == 1:
                await forever()
            return await super().upload_image_file(path)

    line = run_cycle(monkeypatch, caplog, Client([Msg(1), Msg(2)]), [(41, "https://t.me/chan", "a")],
                     fresh=Client([]), bot=SecondUploadHangs())
    assert " timeout=1 " in line
    assert db.post_exists("tg_chan_2") and not db.post_exists("tg_chan_1")


def test_an_invite_read_cut_by_its_deadline_is_not_reported_resolved(monkeypatch):
    monkeypatch.setattr(telegram, "REQUEST_SECONDS", 0.05)
    from telethon.tl.types import Channel, ChatPhotoEmpty
    client = Client([Msg(1)], hang={"read"})

    async def invite(link):
        return Channel(id=9, title="По приглашению", photo=ChatPhotoEmpty(), date=None, access_hash=90)
    client.get_entity = invite
    parser = parser_on(client, monkeypatch, Client([]))
    fetch(parser, "+HASH9")
    assert parser.outcome == "timeout" and parser.invite_outcomes.get("+HASH9") != "resolved"


def test_connecting_has_a_deadline_and_a_half_connected_client_is_freed(monkeypatch):
    monkeypatch.setattr(telegram, "REQUEST_SECONDS", 0.05)
    made = []

    class FakeTelegramClient:
        def __init__(self, session, api_id, api_hash):
            self.session = Session()
            self.hang = not made
            self.connected = False
            self.disconnected = 0
            made.append(self)

        async def connect(self):
            if self.hang:
                await forever()
            self.connected = True

        def is_connected(self):
            return self.connected

        async def is_user_authorized(self):
            return True

        async def disconnect(self):
            self.disconnected += 1

    monkeypatch.setattr(tg_parser, "TelegramClient", FakeTelegramClient)
    monkeypatch.setattr(tg_parser, "_tg_client", None)
    try:
        asyncio.run(tg_parser.get_tg_client(1, "hash", "phone"))
        raise AssertionError("connect must time out")
    except telegram.TgTimeout:
        pass
    client = asyncio.run(tg_parser.get_tg_client(1, "hash", "phone"))
    assert client is made[1] and client.connected
    assert made[0].disconnected == 1 and made[0].session.closed == 1      # its session file is free



class ConnectClient:
    """TelegramClient for get_tg_client: `hang` - where connecting hangs."""
    made = []

    def __init__(self, session, api_id, api_hash):
        self.session = Session()
        self.hang = ConnectClient.plan.pop(0) if ConnectClient.plan else None
        self.connected = False
        self.disconnected = 0
        ConnectClient.made.append(self)

    async def connect(self):
        if self.hang == "connect":
            await forever()
        self.connected = True                    # like Telethon: "connected" before the first answer

    def is_connected(self):
        return self.connected and not self.disconnected

    async def is_user_authorized(self):
        if self.hang == "authorized":
            await forever()
        return True

    async def disconnect(self):
        self.disconnected += 1


def test_a_half_connected_client_is_not_reused(monkeypatch):
    monkeypatch.setattr(telegram, "REQUEST_SECONDS", 0.05)
    ConnectClient.made, ConnectClient.plan = [], ["authorized", None]
    monkeypatch.setattr(tg_parser, "TelegramClient", ConnectClient)
    monkeypatch.setattr(tg_parser, "_tg_client", None)
    try:
        asyncio.run(tg_parser.get_tg_client(1, "hash", "phone"))
        raise AssertionError("connect must time out")
    except telegram.TgTimeout:
        pass
    half = ConnectClient.made[0]
    assert half.disconnected == 1 and half.session.closed == 1 and tg_parser._tg_client is None
    client = asyncio.run(tg_parser.get_tg_client(1, "hash", "phone"))
    assert client is ConnectClient.made[1]


def test_built_posts_are_saved_even_if_the_reconnect_fails(monkeypatch, caplog):
    """The channel is cut after one post; the network is down for the reconnect."""
    monkeypatch.setattr(telegram, "CHANNEL_SECONDS", 0.2)

    class SecondUploadHangs(FakeMax):
        async def upload_image_file(self, path):
            if self.uploads == 1:
                await forever()
            return await super().upload_image_file(path)

    from scheduler import jobs
    first = Client([Msg(1), Msg(2)])
    connects = []

    async def get_client(*args, **kwargs):
        connects.append(1)
        if len(connects) == 1:
            tg_parser._tg_client = first
            return first
        raise telegram.TgTimeout("connect", 60)
    monkeypatch.setattr(tg_parser, "get_tg_client", get_client)

    async def no_sleep(*_):
        return None
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(jobs, "get_bot", lambda: object())
    for name in ("TG_API_ID", "TG_API_HASH", "TG_PHONE"):
        monkeypatch.setenv(name, "1")
    bot = SecondUploadHangs()
    real_init = tg_parser.TelegramParser.__init__

    def init_with_max(self, *args, **kwargs):
        kwargs["bot"] = bot
        real_init(self, *args, **kwargs)
    monkeypatch.setattr(tg_parser.TelegramParser, "__init__", init_with_max)
    conn = sqlite3.connect(db.db_path)
    conn.execute("INSERT INTO sources (id, folder_id, type, value, name) VALUES (41, 1, 'telegram', 'https://t.me/chan', 'a')")
    conn.commit()
    conn.close()
    with caplog.at_level(logging.INFO):
        asyncio.run(jobs.parse_telegram_and_save())
    assert db.post_exists("tg_chan_2")
    assert "после срока клиент не подключился" in caplog.text


def test_unknown_channels_wait_while_the_book_is_down(monkeypatch):
    """After a restart with the book down: no blind ResolveUsername per channel."""
    monkeypatch.setenv("TG_IDENTITY_DB", "/nonexistent-dir/tg_identity.db")
    client = Client([Msg(1)])
    resolves = count_resolves(client)
    parser = parser_on(client, monkeypatch)
    fetch(parser, "never_seen")
    assert parser.outcome == "waiting" and resolves == []


def test_a_dropped_client_frees_its_session_before_a_new_one(monkeypatch):
    """The network broke the connection: the old client is reset (session file
    freed) before the new one opens the same file."""
    ConnectClient.made, ConnectClient.plan = [], [None]
    monkeypatch.setattr(tg_parser, "TelegramClient", ConnectClient)
    dropped = Client()
    dropped.is_connected = lambda: False
    monkeypatch.setattr(tg_parser, "_tg_client", dropped)
    client = asyncio.run(tg_parser.get_tg_client(1, "hash", "phone"))
    assert client is ConnectClient.made[0]
    assert dropped.disconnected == 1 and dropped.session.closed == 1


def test_a_failed_reconnect_inside_the_channel_still_returns_what_was_built(monkeypatch):
    monkeypatch.setattr(telegram, "PHOTO_SECONDS", 0.05)
    client = Client([Msg(1), Msg(2)])
    real_download = client.download_media
    downloads = []

    async def download_media(message, file=None):
        downloads.append(message.id)
        if len(downloads) == 2:
            await forever()
        return await real_download(message, file)
    client.download_media = download_media
    parser = parser_on(client, monkeypatch)

    async def no_network(*args, **kwargs):
        raise telegram.TgTimeout("connect", 60)
    monkeypatch.setattr(tg_parser, "get_tg_client", no_network)
    posts, _ = fetch(parser)
    assert parser.outcome == "timeout" and [p.post_id for p in posts] == ["tg_chan_2"]
    assert parser.client is None                                 # the next channel connects by itself
