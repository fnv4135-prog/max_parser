"""Post prints (18.11.2026, bots-core v0.9.0): a post of a city that retells
a post the city already has is not taken.

One week of production (11-18.11.2026): every fifth collected post retold a
post of its own city, one piece of news went out twice 19 times. Before, only
a copy letter for letter was caught. The measure and the threshold are the
core's (bots_core.prints, its labelled pairs); here - how the bot uses them:
which posts are compared, when, and what is remembered."""
import logging
import sqlite3
import threading
import time

import pytest

from bots_core import prints
from database import POST_MEMORY_DAYS, PRINT_WEIGHTS_STABLE_DOCS, Database, Original, db
from utils.intake import Intake

CITY, OTHER = 1, 2

FIRE = "В Кременкуле горит двухэтажный коттедж на улице Тихой, на месте работают пожарные МЧС"
RETOLD = "Двухэтажный коттедж полыхает в Кременкуле: пожар на улице Тихой тушат пожарные МЧС"
OTHER_NEWS = "Курс рубля к доллару вырос на торгах Московской биржи сегодня утром после выходных"


def _sql(query, params=()):
    conn = sqlite3.connect(db.db_path)
    rows = conn.execute(query, params).fetchall()
    conn.commit()
    conn.close()
    return rows


@pytest.fixture
def known_words():
    """Word frequencies of a big base: every word equally rare. The real ones
    come from the base's own prints (refresh_print_weights) - in a test base
    there are a handful, and below PRINT_WEIGHTS_STABLE_DOCS only copies are caught."""
    Database._weights = (time.monotonic(), prints.Weights({}, 5000))
    _sql("INSERT OR IGNORE INTO folders (id, name) VALUES (?, 'Другой город')", (OTHER,))


def add(key, text, folder_id=CITY):
    return db.add_post(post_id=key, source="vk", title="t", text=text, url="u", author="a", folder_id=folder_id)


def post_id(key):
    return db.get_post_by_source_id(key)["id"]


def rejected(key, folder_id=CITY):
    return _sql("SELECT reason FROM rejected_posts WHERE source_key = ? AND folder_id = ?", (key, folder_id))


def test_the_measure_says_the_fixture_texts_are_what_they_stand_for():
    w = prints.Weights({}, 5000)
    assert prints.similarity(prints.words(FIRE), prints.words(RETOLD), w) >= prints.THRESHOLD
    assert prints.similarity(prints.words(FIRE), prints.words(OTHER_NEWS), w) < prints.THRESHOLD


# --- when a post is written ------------------------------------------------------------

def test_a_retelling_is_not_written_and_is_remembered_as_a_repeat(known_words, caplog):
    assert add("vk_-1_1", FIRE)
    with caplog.at_level(logging.INFO):
        assert not add("tg_chan_5", RETOLD)
    assert db.get_post_by_source_id("tg_chan_5") is None
    assert rejected("tg_chan_5") == [("duplicate",)]
    assert db.post_seen("tg_chan_5", CITY) == "rejected"         # the next cycle does not check it again
    [line] = [r.getMessage() for r in caplog.records if "[DEDUP]" in r.getMessage()]
    assert line.startswith(f"[DEDUP] folder={CITY} post=tg_chan_5 like={post_id('vk_-1_1')} score=0.")
    assert "at=запись" in line and "Двухэтажный коттедж" in line
    assert line.endswith("was='В Кременкуле горит двухэтажный коттедж на улице Тихой, на месте работают пожарные МЧС'")


def test_different_news_and_another_city_are_written(known_words):
    assert add("vk_-1_1", FIRE)
    assert add("vk_-1_2", OTHER_NEWS)
    assert add("vk_-2_1", RETOLD, folder_id=OTHER)               # cities with the same name: only the folder counts
    assert _sql("SELECT COUNT(*) FROM post_prints") == [(3,)]


def test_every_written_post_has_both_prints_with_its_number_and_beginning(known_words):
    """The beginning of the text: the post lives 3-7 days, its print 30, and
    the review of dropped pairs must show the original."""
    add("vk_-1_1", FIRE + "\n\nВторая строка " + "очень длинная " * 20)
    [(folder, pid, exact, words, excerpt)] = _sql("SELECT folder_id, post_id, exact, words, excerpt FROM post_prints")
    assert (folder, pid) == (CITY, post_id("vk_-1_1"))
    assert exact == prints.exact(db.get_post_by_id(pid)["text"]) and prints.loads(words) == prints.words(
        db.get_post_by_id(pid)["text"])
    assert excerpt.startswith(FIRE + " / Вторая строка очень") and len(excerpt) == 150


def test_a_short_post_has_no_prints_and_repeats_freely(known_words):
    """Short rubrics repeat every day by right ("Доброе утро, Вологда!"), as before."""
    assert add("vk_-1_1", "Доброе утро, Вологда!")
    assert add("vk_-1_2", "Доброе утро, Вологда!")
    assert _sql("SELECT COUNT(*) FROM post_prints") == [(0,)]


def test_a_post_written_twice_is_not_its_own_repeat(known_words):
    assert add("vk_-1_1", FIRE)
    assert not add("vk_-1_1", FIRE)
    assert rejected("vk_-1_1") == [] and db.post_seen("vk_-1_1", CITY) == "stored"


def test_a_post_without_a_city_is_written_without_prints(known_words):
    assert db.add_post(post_id="rss_1", source="rss", title="t", text=FIRE, url="u", author="a")
    assert _sql("SELECT COUNT(*) FROM post_prints") == [(0,)]


# --- what is remembered and how long -------------------------------------------------------

def test_a_deleted_post_is_remembered(known_words):
    """Replaced by the admin, cleaned up over the limit, published - the text
    and its retellings do not come back for POST_MEMORY_DAYS. Before 18.11 a
    post cleaned up over the limit left no print."""
    add("vk_-1_1", FIRE)
    db.delete_post(post_id("vk_-1_1"), reason="cleanup:over_limit_vk")
    assert not add("tg_chan_5", RETOLD)
    assert not add("tg_chan_6", FIRE)


def test_prints_older_than_the_memory_do_not_count_and_are_cleaned_up(known_words):
    add("vk_-1_1", FIRE)
    _sql("UPDATE post_prints SET created_at = datetime('now', ?)", (f"-{POST_MEMORY_DAYS + 1} days",))
    assert db.find_repeat(CITY, RETOLD).match is None and db.find_repeat(CITY, FIRE).match is None
    db.cleanup_old_posts(days=3)
    assert _sql("SELECT COUNT(*) FROM post_prints") == [(0,)]


def test_a_print_moved_from_the_old_table_catches_copies(known_words):
    """Exact prints kept before 18.11 have no words and no post: a copy of the
    text is still a repeat for the rest of the month."""
    _sql("INSERT INTO post_prints (folder_id, exact, created_at) VALUES (?, ?, datetime('now', '-20 days'))",
         (CITY, prints.exact(FIRE)))
    assert db.find_repeat(CITY, "🔥 " + FIRE.upper() + "!").match == prints.Match(Original(None, None), 1.0)
    assert db.find_repeat(CITY, RETOLD).match is None


# --- copies and a young base ------------------------------------------------------------------

def test_a_copy_is_caught_from_the_first_post(caplog):
    """A new base has too few prints to tell rare words from common ones: only
    copies are caught there, as before 18.11. A copy is logged at DEBUG (#14:
    copies are many, the cycle line counts them)."""
    assert add("vk_-1_1", FIRE)
    with caplog.at_level(logging.INFO):
        assert not add("tg_chan_5", f"🔥 {FIRE}!")
    assert rejected("tg_chan_5") == [("duplicate",)]
    assert not [r for r in caplog.records if "[DEDUP]" in r.getMessage()]
    assert add("tg_chan_6", RETOLD)                                # a young base: retellings pass


def test_retellings_are_caught_once_the_base_is_big_enough(monkeypatch):
    monkeypatch.setattr("database.PRINT_WEIGHTS_STABLE_DOCS", 3)
    add("vk_-1_1", FIRE)
    add("vk_-1_2", OTHER_NEWS)
    assert add("vk_-1_3", "Новый сквер с фонтаном открыли в Заречном районе после ремонта двора и дорожек")
    assert db.find_repeat(CITY, RETOLD).match.key.post_id == post_id("vk_-1_1")


# --- the collection's entrance ------------------------------------------------------------

def test_the_entrance_drops_a_retelling_before_any_media(known_words, caplog):
    add("vk_-1_1", FIRE)
    intake = Intake("VK")
    intake.folder_id = CITY
    with caplog.at_level(logging.INFO):
        assert not intake.admit_text("vk_-7_1", RETOLD)
        assert intake.admit_text("vk_-7_2", OTHER_NEWS)
    assert rejected("vk_-7_1") == [("duplicate",)]
    assert intake.checked == {"vk_-7_2": _sql("SELECT MAX(id) FROM post_prints")[0][0]}   # for the write
    assert intake.line() == "VK готово. добавлено=0 повторы=1"
    assert "at=вход" in caplog.text


def test_a_repeat_caught_when_written_is_counted_as_a_repeat(known_words):
    """The other collection wrote a retelling while this post's media were
    downloading: the post passed the entrance, the write refused it."""
    intake = Intake("Telegram")
    intake.folder_id = CITY
    assert intake.admit_text("tg_chan_5", RETOLD)
    add("vk_-1_1", FIRE)                                           # the VK cycle, meanwhile
    assert not add("tg_chan_5", RETOLD)
    intake.not_added("tg_chan_5")
    intake.not_added("tg_chan_6")                                  # not written for another reason
    assert intake.line() == "Telegram готово. добавлено=0 повторы=1 не_записаны=1"


def test_two_retellings_written_at_once_give_one_post(known_words):
    """Telegram and VK collections write in their own threads: the check and
    the write are one operation, so of two retellings written at the same
    moment exactly one gets in."""
    start = threading.Barrier(2)
    results = {}

    def write(key, text):
        start.wait()
        results[key] = Database(db.db_path).add_post(post_id=key, source="vk", title="t", text=text, url="u",
                                                     author="a", folder_id=CITY)

    threads = [threading.Thread(target=write, args=args) for args in (("vk_-1_1", FIRE), ("tg_chan_5", RETOLD))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results.values()) == [False, True]
    assert _sql("SELECT COUNT(*) FROM posts") == [(1,)] and _sql("SELECT COUNT(*) FROM post_prints") == [(1,)]


def test_the_write_compares_only_with_prints_after_the_entrance(known_words):
    """The entrance compared the post with every print of the city; the write
    compares it only with prints written since (a few while media download),
    so the base's write lock is held for milliseconds, not tens of them. A copy
    is checked whole every time (by an index)."""
    add("vk_-1_1", FIRE)
    check = db.find_repeat(CITY, OTHER_NEWS)
    assert check.match is None and check.checked_to == _sql("SELECT MAX(id) FROM post_prints")[0][0]
    _sql("UPDATE post_prints SET words = ?", (prints.dumps(prints.words(OTHER_NEWS)),))   # seen as different
    assert add("vk_-1_2", OTHER_NEWS + " Подробности позже.", ) is False                     # whole check: caught
    assert db.add_post(post_id="vk_-1_3", source="vk", title="t", text=OTHER_NEWS + " Подробности позже.", url="u",
                       author="a", folder_id=CITY, prints_checked_to=check.checked_to)        # only newer prints
    assert db.add_post(post_id="vk_-1_4", source="vk", title="t", text=f"🔥 {FIRE}!", url="u", author="a",
                       folder_id=CITY, prints_checked_to=check.checked_to) is False          # a copy: always


def test_a_retelling_written_after_the_entrance_is_caught_by_the_write(known_words):
    add("vk_-1_1", OTHER_NEWS)
    check = db.find_repeat(CITY, FIRE)                             # the entrance: let in
    assert check.match is None and check.checked_to > 0
    add("vk_-1_2", RETOLD)                                         # the other collection, while media download
    assert not db.add_post(post_id="tg_chan_5", source="telegram", title="t", text=FIRE, url="u", author="a",
                           folder_id=CITY, prints_checked_to=check.checked_to)


def test_the_cycle_hands_the_entrance_check_to_the_write(known_words, monkeypatch):
    """VK: what the entrance checked goes to add_post (Telegram - the same
    Intake.checked, tests/test_tg_cycle.py runs that cycle)."""
    import asyncio
    from types import SimpleNamespace

    from scheduler import jobs
    from utils import vk_video
    add("vk_-1_1", OTHER_NEWS)
    _sql("INSERT INTO sources (folder_id, type, value, name) VALUES (?, 'vk', 'club1', 'club1')", (CITY,))
    wall = [SimpleNamespace(post_id="vk_-5_1", text=FIRE, published_at=None, media_urls=[], source="vk", author="a",
                            title="t", url="u", image_url=None, text_raw=FIRE, video=None)]
    passed = []

    class FakeVK:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get_wall_posts(self, value, count=20):
            return wall, None

    async def no_video(post, folder_id, path, stats):
        return True

    async def no_sleep(*_):
        return None

    real = db.add_post
    monkeypatch.setenv("VK_TOKEN", "token")
    monkeypatch.setattr(jobs, "VKParser", FakeVK)
    monkeypatch.setattr(jobs.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(jobs.cb, "is_open", lambda name: False)
    monkeypatch.setattr(vk_video, "attach", no_video)
    monkeypatch.setattr(jobs, "queue_urgent", lambda key, text: None)
    monkeypatch.setattr(jobs.db, "add_post", lambda **kw: passed.append(kw["prints_checked_to"]) or real(**kw))
    asyncio.run(jobs.parse_vk_and_save())
    assert passed == [_sql("SELECT MIN(id) FROM post_prints")[0][0]] and passed[0] > 0


def test_an_entrance_without_prints_checks_from_the_start(known_words):
    check = db.find_repeat(CITY, FIRE)
    assert check == (None, 0)
    add("vk_-1_1", RETOLD)                                         # written meanwhile by the other collection
    assert not db.add_post(post_id="vk_-1_2", source="vk", title="t", text=FIRE, url="u", author="a",
                           folder_id=CITY, prints_checked_to=check.checked_to)


# --- word frequencies --------------------------------------------------------------------

def test_word_frequencies_are_counted_from_the_prints_of_every_city():
    _sql("INSERT OR IGNORE INTO folders (id, name) VALUES (?, 'Другой город')", (OTHER,))
    add("vk_-1_1", FIRE)
    add("vk_-2_1", OTHER_NEWS, folder_id=OTHER)
    _sql("INSERT INTO post_prints (folder_id, exact, words, created_at) VALUES (1, 'x', '{\"стар\":1}', "
         "datetime('now', ?))", (f"-{POST_MEMORY_DAYS + 1} days",))   # older than the memory: not counted
    weights = db.refresh_print_weights()
    assert weights.docs == 2 and weights.df["кременкул"] == 1 and "стар" not in weights.df


def test_word_frequencies_are_counted_once_for_threads_that_ask_at_once(monkeypatch):
    """The daily refresh is due and both collections write at once: one
    counts, the other waits and takes the result."""
    counted = []
    real = Database._count_print_weights

    def slow_count(self):
        counted.append(1)
        time.sleep(0.2)
        real(self)
        Database._weights = (time.monotonic(), prints.Weights({}, PRINT_WEIGHTS_STABLE_DOCS))
        return Database._weights[1]

    monkeypatch.setattr(Database, "_count_print_weights", slow_count)
    start = threading.Barrier(3)

    def ask():
        start.wait()
        Database(db.db_path).print_weights()

    threads = [threading.Thread(target=ask) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert counted == [1]


def test_word_frequencies_are_kept_a_day_once_the_base_is_big(monkeypatch):
    calls = []
    monkeypatch.setattr(Database, "_count_print_weights",
                        lambda self: calls.append(1) or prints.Weights({}, PRINT_WEIGHTS_STABLE_DOCS))
    Database._weights = (time.monotonic(), prints.Weights({}, PRINT_WEIGHTS_STABLE_DOCS))
    db.print_weights()
    assert calls == []
    Database._weights = (time.monotonic() - 25 * 3600, Database._weights[1])     # a day old
    db.print_weights()
    assert calls == [1]
    Database._weights = (time.monotonic(), prints.Weights({}, PRINT_WEIGHTS_STABLE_DOCS - 1))
    db.print_weights()                                              # a small base: counted at every check
    assert calls == [1, 1]


# --- urgent copies in other cities ----------------------------------------------------------

def test_an_urgent_decision_takes_off_copies_with_the_same_exact_print(known_words):
    """A network of city portals sends one piece of news to every city (01.09);
    a copy differing in punctuation or emoji is a copy too since 18.11. A
    retelling in another city is not touched (the owner, 04.11)."""
    _sql("INSERT OR IGNORE INTO folders (id, name) VALUES (3, 'Третий город')")
    add("vk_-1_1", FIRE)
    add("vk_-2_1", f"🔥 {FIRE}!", folder_id=OTHER)
    add("vk_-3_1", RETOLD, folder_id=3)
    ids = {key: post_id(key) for key in ("vk_-1_1", "vk_-2_1", "vk_-3_1")}
    for key, pid in ids.items():
        _sql("INSERT INTO urgent_posts (post_id, folder_id, word, status, news_at, queued_at) "
             "VALUES (?, (SELECT folder_id FROM posts WHERE id = ?), 'пожар', 'ready', datetime('now'), datetime('now'))",
             (pid, pid))
    assert db.dismiss_duplicate_urgent(ids["vk_-1_1"]) == 1
    states = dict(_sql("SELECT post_id, status FROM urgent_posts"))
    assert states[ids["vk_-2_1"]] == "duplicate" and states[ids["vk_-3_1"]] == "ready"


# --- RSS (off since 14.08, the same rules when it is back) ----------------------------------

def test_the_rss_collection_counts_a_refused_repeat_as_skipped_and_does_not_retry_it(monkeypatch, caplog):
    import asyncio
    from types import SimpleNamespace

    from scheduler import jobs
    _sql("INSERT INTO sources (folder_id, type, value, name, is_active) VALUES (?, 'rss', 'https://x.ru/rss', 'x', 1)",
         (CITY,))
    add("vk_-1_1", FIRE)
    feed = [SimpleNamespace(post_id="rss_1", text=f"🔥 {FIRE}!", source="rss", author="x", title="t", url="u",
                            image_url=None, media_urls=[], published_at=None),
            SimpleNamespace(post_id="rss_2", text=OTHER_NEWS, source="rss", author="x", title="t", url="u",
                            image_url=None, media_urls=[], published_at=None)]
    written = []

    class FakeRSS:
        def __init__(self, *args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def fetch_feed(self):
            return feed, False

    real_add = jobs.db.add_post
    monkeypatch.setattr(jobs, "RSSParser", FakeRSS)
    monkeypatch.setattr(jobs, "queue_urgent", lambda key, text: None)
    monkeypatch.setattr(jobs.db, "add_post", lambda **kw: written.append(kw["post_id"]) or real_add(**kw))
    with caplog.at_level(logging.INFO):
        asyncio.run(jobs.parse_rss_and_save())
        asyncio.run(jobs.parse_rss_and_save())
    assert written == ["rss_1", "rss_2"]                           # the second cycle checks neither again
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("RSS готово")] == [
        "RSS готово. Добавлено: 1, пропущено: 1", "RSS готово. Добавлено: 0, пропущено: 0"]
