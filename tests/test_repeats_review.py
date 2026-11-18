"""scripts/repeats_review.py: the retellings the bot dropped, next to their
originals, from the lowest similarity - the first week after 18.11 shows
whether news is being cut."""
import logging
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import repeats_review  # noqa: E402

from bots_core.prints import Match  # noqa: E402
from database import Database, Original, log_repeat  # noqa: E402

NOW = datetime(2026, 11, 19, 8, 0)


def _lines(caplog, *repeats):
    """[DEDUP] lines exactly as the bot writes them (database.log_repeat)."""
    caplog.clear()
    with caplog.at_level(logging.INFO):
        for args in repeats:
            log_repeat(*args)
    return [r.getMessage() for r in caplog.records]


def _log(tmp_path, entries):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "bot.log").write_text("".join(f"{at},001 [INFO] database: {message}\n" for at, message in entries),
                                  encoding="utf-8")
    return logs


def test_pairs_from_the_lowest_similarity_with_their_originals(tmp_path, caplog):
    db_file = tmp_path / "news.db"
    db = Database(str(db_file))
    db.add_folder("Челябинск")
    folder = db.get_folders()[0]["id"]
    old, high, low, quoted = _lines(
        caplog,
        (folder, "tg_a_1", Match(Original(5, "Старое"), 0.30), "too old", "вход"),
        (folder, "tg_a_2", Match(Original(5, "В Кременкуле горит коттедж / На месте пожарные"), 0.83),
         "Коттедж полыхает в Кременкуле\nТушат пожарные", "вход"),
        (folder, "tg_a_3", Match(Original(6, "Пожар в частном доме"), 0.29), "Пожар: 'частный дом' сгорел", "запись"),
        (folder, "tg_a_4", Match(Original(None, None), 0.31), 'Цитата "в кавычках" и \\ знак', "вход"))
    logs = _log(tmp_path, [("2026-11-17 09:00:00", old), ("2026-11-18 09:00:00", high),
                           ("2026-11-18 10:00:00", low), ("2026-11-18 11:00:00", quoted),
                           ("2026-11-18 12:00:00", "VK готово. добавлено=1 повторы=3")])

    text = repeats_review.report(db_file, logs, 24, NOW)

    assert text.startswith("Отсеянные пересказы за 24 ч: 3")                     # 17.11 is outside the day
    blocks = text.split("\n\n")[1:]
    assert [b.split()[0] for b in blocks] == ["0.29", "0.31", "0.83"]           # the border first
    assert "Челябинск  tg_a_2" in blocks[2]
    assert "было: В Кременкуле горит коттедж / На месте пожарные" in blocks[2]
    assert "повтор: Коттедж полыхает в Кременкуле / Тушат пожарные" in blocks[2]
    assert "было: Пожар в частном доме" in blocks[0] and "повтор: Пожар: 'частный дом' сгорел" in blocks[0]
    assert "повтор: Цитата \"в кавычках\" и \\ знак" in blocks[1]
    assert "было: текста оригинала нет" in blocks[1]


def test_the_report_is_cut_to_the_limit(tmp_path, caplog):
    db_file = tmp_path / "news.db"
    Database(str(db_file))
    lines = _lines(caplog, *[(1, f"k{i}", Match(Original(i, f"o{i}"), 0.5 + i / 100), f"t{i}", "вход")
                             for i in range(5)])
    logs = _log(tmp_path, [(f"2026-11-18 09:0{i}:00", line) for i, line in enumerate(lines)])
    text = repeats_review.report(db_file, logs, 24, NOW, limit=2)
    assert text.startswith("Отсеянные пересказы за 24 ч: 5, показаны 2 с самой низкой похожестью")
    assert text.count("повтор:") == 2 and "k0" in text and "k1" in text and "k2" not in text


def test_a_copy_is_not_in_the_review(caplog):
    """A copy (score 1) is DEBUG (#14): not at INFO, so not in the log the review reads."""
    assert _lines(caplog, (1, "k", Match(Original(1, "o"), 1.0), "t", "вход")) == []
