"""Telegram channels added by invite link (#38).

02.10: the invite check (CheckChatInviteRequest) has one account-wide limit;
invites the account is not a member of were checked every hour and burned it,
and after every restart all working invites were checked again. Now a channel
found once is kept in the database and read directly, a failed invite is
rechecked once a day, a FloodWait pauses all invite checks and counts as one,
and each cycle writes one [TG_INVITE] line.

Only Telegram is faked, and like Telethon: get_entity on an invite link is the
invite check; a member gets the channel, a non-member a ValueError, an expired
link an RPC error, the limit a FloodWaitError.
"""
import asyncio
import logging
import sqlite3
import time
import types
from datetime import timedelta

import pytest


from telethon.errors import ChannelPrivateError, FloodWaitError, InviteHashExpiredError  # noqa: E402
from telethon.tl.types import Channel, ChatPhotoEmpty, InputPeerChannel  # noqa: E402

from database import db  # noqa: E402
from parsers import tg_parser  # noqa: E402
from utils import clock  # noqa: E402

NOT_MEMBER = "Cannot get entity from a channel (or group) that you are not part of. Join the group and retry"


def channel(peer_id, title="Канал"):
    return Channel(id=peer_id, title=title, photo=ChatPhotoEmpty(), date=None, access_hash=peer_id * 10)


class FakeTelegram:
    def __init__(self, invites):
        self.invites = invites          # invite hash -> Channel or the exception Telegram answers
        self.checked = []               # invite checks, in order
        self.read = []                  # what messages were read from
        self.read_error = None

    async def get_entity(self, link):
        invite_hash = link.rsplit("/", 1)[-1]
        self.checked.append(invite_hash)
        answer = self.invites[invite_hash]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def iter_messages(self, entity, limit=None):
        self.read.append(entity)
        error = self.read_error

        async def messages():
            if error:
                raise error
            return
            yield
        return messages()


def parser_with(client):
    """A parser of one cycle; a new one is what the next cycle or a restart gets."""
    parser = tg_parser.TelegramParser(1, "hash", "phone")
    parser.client = client
    return parser


def fetch(parser, value):
    return asyncio.run(parser.get_channel_posts(value, limit=5))


def later(monkeypatch, delta):
    """Moves both clocks: the bot's (invite recheck) and the shared book's (pauses)."""
    now = clock.utc_now() + delta
    monkeypatch.setattr(clock, "utc_now", lambda: now)
    unix = time.time() + delta.total_seconds()
    monkeypatch.setattr(tg_parser.tg_identity, "time", types.SimpleNamespace(time=lambda: unix))


# --- a working invite is checked once ---------------------------------------------------

def test_found_channel_is_read_without_checking_the_invite_again():
    tg = FakeTelegram({"AAA": channel(101)})
    assert fetch(parser_with(tg), "+AAA") == ([], False)
    assert tg.checked == ["AAA"]

    restarted = parser_with(tg)                       # next cycle, or after a restart
    assert fetch(restarted, "+AAA") == ([], False)
    assert tg.checked == ["AAA"]                      # no second invite check
    assert isinstance(tg.read[-1], InputPeerChannel)
    assert (tg.read[-1].channel_id, tg.read[-1].access_hash) == (101, 1010)
    assert restarted.invite_outcomes == {"+AAA": "cached"}


def test_joinchat_links_are_the_same_invite():
    tg = FakeTelegram({"BBB": channel(102)})
    fetch(parser_with(tg), "joinchat/BBB")
    fetch(parser_with(tg), "+BBB")
    assert tg.checked == ["BBB"]


def test_removed_from_the_channel_checks_the_invite_again():
    tg = FakeTelegram({"CCC": channel(103)})
    fetch(parser_with(tg), "+CCC")
    tg.read_error = ChannelPrivateError(request=None)
    tg.invites["CCC"] = ValueError(NOT_MEMBER)
    parser = parser_with(tg)
    assert fetch(parser, "+CCC") == ([], False)
    assert tg.checked == ["CCC", "CCC"]
    assert parser.invite_outcomes == {"+CCC": "dead"}


def test_network_failure_on_reading_keeps_the_channel():
    tg = FakeTelegram({"DDD": channel(104)})
    fetch(parser_with(tg), "+DDD")
    tg.read_error = ConnectionError("reset")
    fetch(parser_with(tg), "+DDD")
    tg.read_error = None
    fetch(parser_with(tg), "+DDD")
    assert tg.checked == ["DDD"]


# --- a failed invite is rechecked once a day ----------------------------------------------

@pytest.mark.parametrize("answer", [ValueError(NOT_MEMBER), InviteHashExpiredError(request=None),
                                    ValueError('Cannot find any entity corresponding to "x"')])
def test_failed_invite_is_rechecked_once_a_day(monkeypatch, answer):
    tg = FakeTelegram({"EEE": answer})
    first = parser_with(tg)
    assert fetch(first, "+EEE") == ([], False)
    assert first.invite_outcomes == {"+EEE": "dead"}

    later(monkeypatch, timedelta(hours=23))
    skipped = parser_with(tg)
    fetch(skipped, "+EEE")
    assert tg.checked == ["EEE"] and skipped.invite_outcomes == {"+EEE": "dead_skipped"}

    later(monkeypatch, timedelta(hours=25))
    fetch(parser_with(tg), "+EEE")
    assert tg.checked == ["EEE", "EEE"]


def test_subscribed_later_the_channel_is_picked_up_at_the_recheck(monkeypatch):
    tg = FakeTelegram({"FFF": ValueError(NOT_MEMBER)})
    fetch(parser_with(tg), "+FFF")
    tg.invites["FFF"] = channel(106)                  # the admin joined from the parser's account
    later(monkeypatch, timedelta(hours=25))
    parser = parser_with(tg)
    fetch(parser, "+FFF")
    assert parser.invite_outcomes == {"+FFF": "resolved"}
    assert db.get_tg_invite("FFF")["failed_at"] is None


def test_network_failure_on_the_check_is_not_a_dead_invite():
    tg = FakeTelegram({"GGG": ConnectionError("reset")})
    fetch(parser_with(tg), "+GGG")
    fetch(parser_with(tg), "+GGG")
    assert tg.checked == ["GGG", "GGG"] and db.get_tg_invite("GGG") is None


# --- FloodWait: one pause for all invites ------------------------------------------------

def test_flood_wait_pauses_every_invite_check_and_counts_as_flood(monkeypatch):
    tg = FakeTelegram({"HHH": FloodWaitError(request=None, capture=600), "III": channel(109)})
    parser = parser_with(tg)
    assert fetch(parser, "+HHH") == ([], True)
    assert fetch(parser, "+III") == ([], False)
    assert tg.checked == ["HHH"]                      # the other invite waits, no request
    assert parser.invite_outcomes == {"+HHH": "flood", "+III": "waiting"}
    assert db.get_tg_invite("HHH") is None            # a flood is not a dead invite

    later(monkeypatch, timedelta(seconds=601))
    fetch(parser_with(tg), "+III")
    assert tg.checked == ["HHH", "III"]


# --- the cycle ------------------------------------------------------------------------------

def test_cycle_writes_one_invite_line_and_reports_the_flood(monkeypatch, caplog):
    from scheduler import jobs
    tg = FakeTelegram({"JJJ": channel(110), "KKK": ValueError(NOT_MEMBER),
                       "LLL": FloodWaitError(request=None, capture=60)})

    async def fake_client(*args, **kwargs):
        return tg

    async def no_sleep(*_):
        return None

    monkeypatch.setattr(tg_parser, "get_tg_client", fake_client)
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(jobs, "get_bot", lambda: object())
    monkeypatch.setattr("random.shuffle", lambda items: None)      # sources in id order
    for name in ("TG_API_ID", "TG_API_HASH", "TG_PHONE"):
        monkeypatch.setenv(name, "1")
    conn = sqlite3.connect(db.db_path)
    conn.executemany("INSERT INTO sources (id, folder_id, type, value, name) VALUES (?, 1, 'telegram', ?, ?)",
                     [(31, "https://t.me/+JJJ", "a"), (32, "https://t.me/+KKK", "b"),
                      (33, "https://t.me/+LLL", "c")])
    conn.commit()
    conn.close()
    with caplog.at_level(logging.INFO):
        asyncio.run(jobs.parse_telegram_and_save())
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[TG_INVITE]")]
    assert "resolved=1 " in line and "dead=1 " in line and "flood=1 " in line and line.endswith("dead_ids=32")
    assert "TG FloodWait: https://t.me/+LLL" in caplog.text


def test_an_invite_open_for_preview_is_recorded_as_join_needed():
    """Telethon answers a preview-only invite (ChatInvitePeek) with «Cannot find
    any entity», as if the link were gone. It works: the account must join
    (17.11.2026, two Kursk and Smolensk links)."""
    tg = FakeTelegram({"PEEK": ValueError('Cannot find any entity corresponding to "https://t.me/joinchat/PEEK"')})
    fetch(parser_with(tg), "+PEEK")
    error = db.get_tg_invite("PEEK")["error"]
    assert "not part of" in error and "Join the group" in error and "preview" in error
    tg = FakeTelegram({"GONE": InviteHashExpiredError(request=None)})
    fetch(parser_with(tg), "+GONE")
    assert "preview" not in db.get_tg_invite("GONE")["error"]
