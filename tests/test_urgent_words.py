"""Срочные слова и исключения (#81, срочные 1.1, decisions of 05-06.11).

One list for all cities, any admin edits it: "Срочные" - "Настройки" -
"Срочные слова". A word counts from the start of a word of the text, not
inside one; phrases are fine; exclusions are cut out of the text before the
words are looked for. Before saving - a measure over a week of posts of the
cities with urgent posts on. Every edit is a [URGENT_WORDS] log line. The 15
default words are moved into the base once, by the migration: an empty list
stays empty.
"""
import logging
import sqlite3
import sys
import types
from datetime import timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import Database, db  # noqa: E402
from fakes import Admin, FakeBot, labels, payloads  # noqa: E402
from utils import clock  # noqa: E402
from utils import urgent_words as rule  # noqa: E402


def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def last(bot):
    text, buttons = bot.last_screen()
    return str(text), buttons


# --- the rule ---------------------------------------------------------------------

@pytest.mark.parametrize("text, found", [
    ("Пожар на складе", "пожар"),
    ("Тушили пожары всю ночь", "пожар"),                  # a word with an ending
    ("Пожарные учения в школе", None),                    # the exclusion is cut out
    ("Пожарные  учения\nи пожар на складе", "пожар"),     # cut, but a real fire is still there
    ("Противопожарный щит", None),                        # not inside another word
    ("Введён режим ЧС", "режим чс"),                      # a phrase
    ("Режим\nЧС в районе", "режим чс"),                   # any spaces between its words
    ("Объявили ЧС", "чс"),                                # no minimal length
    ("Ёлка упала на дорогу", "елка упала"),               # "ё" as "е" on both sides
])
def test_a_word_starts_a_word_and_exclusions_are_cut_first(text, found):
    words = ["елка упала", "пожар", "режим чс", "чс"]
    assert rule.match(text, words, ["пожарные учения"]) == found


def test_words_are_stored_normalized_and_checked():
    assert rule.normalize("  Режим   ЧС ") == "режим чс" and rule.normalize("Ёлка") == "елка"
    assert rule.problem("") == "пустое"
    assert rule.problem("пожар!") == "только буквы, цифры, пробел и дефис"
    assert rule.problem("а" * 41) == "длиннее 40 знаков"
    assert rule.problem("мчс") is None and rule.problem("covid-19") is None


def test_the_base_uses_the_same_rule():
    db.add_urgent_word("пожар")
    db.add_urgent_word("пожарные учения", "exclude")
    assert db.match_urgent_word("Пожар на складе") == "пожар"
    assert db.match_urgent_word("Пожарные учения в школе") is None


# --- the migration ----------------------------------------------------------------

def _fresh(path):
    Database._migrated_paths.discard(str(path.resolve()))
    return Database(str(path))


def test_a_new_base_gets_the_default_words_once(tmp_path):
    path = tmp_path / "news.db"
    base = _fresh(path)
    assert base.get_urgent_words() == sorted(rule.DEFAULT_WORDS) and base.get_urgent_words("exclude") == []
    for word in base.get_urgent_words():
        base.remove_urgent_word(word)
    assert _fresh(path).get_urgent_words() == []                         # the admins removed them: they stay away


def test_an_old_table_keeps_its_words(tmp_path, caplog):
    path = tmp_path / "news.db"
    _fresh(path)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE urgent_words")
    conn.execute("CREATE TABLE urgent_words (id INTEGER PRIMARY KEY AUTOINCREMENT, word TEXT UNIQUE NOT NULL)")
    conn.executemany("INSERT INTO urgent_words (word) VALUES (?)", [("пожар",), ("взрыв ",), ("Ёж",)])
    conn.commit()
    conn.close()
    with caplog.at_level(logging.INFO):
        base = _fresh(path)
    assert base.get_urgent_words() == ["взрыв", "еж", "пожар"]
    assert "[URGENT_WORDS] миграция: слов 3 (из старой таблицы)" in caplog.text


def test_an_old_empty_table_gets_the_defaults(tmp_path):
    path = tmp_path / "news.db"
    _fresh(path)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE urgent_words")
    conn.execute("CREATE TABLE urgent_words (id INTEGER PRIMARY KEY AUTOINCREMENT, word TEXT UNIQUE NOT NULL)")
    conn.commit()
    conn.close()
    assert _fresh(path).get_urgent_words() == sorted(rule.DEFAULT_WORDS)


def test_showing_the_screens_does_not_bring_the_defaults_back():
    a = admin()
    a.press("menu_urgent")
    a.press("urg_settings")
    a.press("urg_words")
    assert db.get_urgent_words() == []
    assert "Список пуст" in last(a.bot)[0]


# --- the screens ------------------------------------------------------------------

def _posts_of_the_week():
    """Город (1) with urgent posts on: three posts with "мчс" (two approved by
    the AI filter), one about drills, one old."""
    db.set_urgent_mode([1], "manual")
    texts = [("МЧС предупреждает о ветре", True), ("Сотрудники МЧС спасли кота", True),
             ("МЧС: пожарные учения в школе", False), ("Пожарные учения у моста", True)]
    for i, (text, approved) in enumerate(texts):
        db.add_post(post_id=f"vk_-1_{i}", source="vk", title="t", text=text, url="u", author="a", folder_id=1)
        if approved:
            db.set_ai_model(db.get_post_by_source_id(f"vk_-1_{i}")["id"], "test")
    db.add_post(post_id="vk_-1_old", source="vk", title="t", text="МЧС давно", url="u", author="a", folder_id=1)
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET parsed_at = ? WHERE post_id = 'vk_-1_old'",
                 (clock.utc_now() - timedelta(days=8),))
    conn.commit()
    conn.close()


def test_the_list_screen_looks_like_the_stop_words():
    for word in ("дтп", "пожар", "режим чс"):
        db.add_urgent_word(word)
    a = admin()
    a.press("urg_words")
    text, buttons = last(a.bot)
    assert "<b>Срочные слова</b> (3)" in text and "• режим чс" in text
    assert labels(buttons) == ["- дтп", "- пожар", "- режим чс", "Добавить", "Исключения", "Закрыть", "Назад"]
    assert payloads(buttons)[:3] == ["urg_wdel|w|дтп", "urg_wdel|w|пожар", "urg_wdel|w|режим чс"]
    assert payloads(buttons)[-4:] == ["urg_wadd|w", "urg_excl", "urg_close", "urg_settings"]
    a.press("urg_excl")
    text, buttons = last(a.bot)
    assert "Фразы, из-за которых пост не считается срочным" in text and "«пожарные учения»" in text
    assert payloads(buttons) == ["urg_wadd|x", "urg_close", "urg_words"]


def test_adding_words_measures_them_and_saves_only_on_save(caplog):
    _posts_of_the_week()
    db.add_urgent_word("пожар")
    a = admin()
    a.press("urg_words")
    a.press("urg_wadd|w")
    a.say("МЧС, пожар\nрежим ЧС, плохо!")
    text, buttons = last(a.bot)
    assert "✓ мчс - за 7 дн. нашло бы постов: 3, из них ИИ одобрил 2" in text
    assert "«МЧС предупреждает о ветре»" in text
    assert "✓ режим чс - за 7 дн. нашло бы постов: 0" in text
    assert "✗ пожар - уже есть" in text and "✗ плохо! - только буквы" in text
    assert db.get_urgent_words() == ["пожар"]                             # nothing saved yet
    with caplog.at_level(logging.INFO):
        a.press(payloads(buttons)[0])                                     # "Сохранить"
    assert db.get_urgent_words() == ["мчс", "пожар", "режим чс"]
    assert last(a.bot)[0].startswith("✅ Добавлено: мчс, режим чс")
    assert "[URGENT_WORDS] админ 1: + «мчс»" in caplog.text


def test_an_exclusion_is_measured_by_the_urgent_posts_it_removes(caplog):
    _posts_of_the_week()
    db.add_urgent_word("мчс")
    db.add_urgent_word("пожар")
    a = admin()
    a.press("urg_wadd|x")
    a.say("пожарные учения")
    text, buttons = last(a.bot)
    assert "✓ пожарные учения - за 7 дн. убрало бы из срочных постов: 1" in text   # "МЧС: ..." keeps "мчс"
    with caplog.at_level(logging.INFO):
        a.press(payloads(buttons)[0])
    assert db.get_urgent_words("exclude") == ["пожарные учения"]
    assert "[URGENT_WORDS] админ 1: исключение + «пожарные учения»" in caplog.text


def test_a_slow_measure_still_offers_to_save(monkeypatch, caplog):
    import time

    import handlers.urgent_words as screen
    monkeypatch.setattr(screen, "MEASURE_SECONDS", 0.05)
    monkeypatch.setattr(screen, "_measure", lambda *a: time.sleep(0.3) or {})
    a = admin()
    a.press("urg_wadd|w")
    a.say("мчс")
    text, buttons = last(a.bot)
    assert "✓ мчс" in text and "Замер не успел" in text and labels(buttons)[0] == "Сохранить"
    a.press(payloads(buttons)[0])
    assert db.get_urgent_words() == ["мчс"]


def test_cancel_and_leaving_drop_the_input():
    a = admin()
    a.press("urg_wadd|w")
    a.press("urg_wcancel|w")
    a.say("мчс")
    assert db.get_urgent_words() == []
    a.press("urg_wadd|w")
    a.press("menu_urgent")                                                 # left with another button
    a.say("мчс")
    assert "мчс" not in str(last(a.bot)[0]) and db.get_urgent_words() == []
    a.press("urg_wadd|w")
    a.say("мчс")
    save = payloads(last(a.bot)[1])[0]
    a.press("urg_words")                                                   # left the measure screen
    a.press(save)
    assert db.get_urgent_words() == [] and "устарел" in a.bot.answers()[-1]


def test_removing_a_word_logs_and_keeps_the_urgent_posts_on_the_screen(caplog):
    db.add_urgent_word("пожар")
    db.set_urgent_mode([1], "manual")
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Пожар на складе", url="u", author="a",
                folder_id=1, published_at=clock.utc_now())
    pid = db.get_post_by_source_id("vk_-1_1")["id"]
    assert db.queue_urgent(pid, "пожар")
    db.set_urgent_approved(pid, needs_media=False, at=clock.utc_now())
    a = admin()
    with caplog.at_level(logging.INFO):
        a.press("urg_wdel|w|пожар")
    assert db.get_urgent_words() == [] and db.get_urgent(pid)["urgent_status"] == "ready"
    assert "[URGENT_WORDS] админ 1: - «пожар»" in caplog.text
    assert last(a.bot)[0].startswith("✅ Убрано: пожар")
    a.press("urg_wdel|w|пожар")                                            # an old button
    assert last(a.bot)[0].startswith("⚠️ Уже нет в списке: пожар")
    a.press("urg_wdel|zz|пожар")                                           # a broken one: ignored, no error


def test_only_the_last_measure_screen_saves():
    a = admin()
    a.press("urg_wadd|w")
    a.say("мчс")
    stale = payloads(last(a.bot)[1])[0]
    a.press("urg_wadd|w")
    a.say("дтп")
    a.press(stale)                                                         # the first screen, still in the chat
    assert db.get_urgent_words() == [] and "устарел" in a.bot.answers()[-1]


def test_a_long_list_stays_within_the_keyboard_limit():
    """MAX takes up to 30 rows: more than 56 words - more buttons in a row."""
    from handlers._kb import KB_MAX_ROWS
    db.add_urgent_words([f"слово{i}" for i in range(60)], "word")
    a = admin()
    a.press("urg_words")
    _, buttons = last(a.bot)
    assert len(buttons) <= KB_MAX_ROWS
    assert len([p for p in payloads(buttons) if p.startswith("urg_wdel|w|")]) == 60


def test_a_very_long_list_fits_the_text_limit():
    """MAX takes up to 4000 characters of text: the rest of the list is on the buttons."""
    db.add_urgent_words([f"очень длинная срочная фраза номер {i}" for i in range(150)], "word")
    a = admin()
    a.press("urg_words")
    text, buttons = last(a.bot)
    assert len(text) < 4000 and "… и ещё" in text and "все на кнопках ниже" in text
