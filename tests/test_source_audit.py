"""scripts/source_audit.py: the monthly check of every source (17.11.2026).
Read-only; VK is asked by a stand-in here."""
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import source_audit  # noqa: E402
from database import Database  # noqa: E402

NOW = datetime(2026, 11, 17, 8, 0)


def build(tmp_path):
    db = Database(str(tmp_path / "news.db"))
    city = db.add_folder("Курск")
    ids = {
        "fine": db.add_source(city, "telegram", "https://t.me/kursk_news", "kursk_news"),
        "quiet": db.add_source(city, "telegram", "@sleepy", "sleepy"),
        "join": db.add_source(city, "telegram", "+AbCdEfGh123", "+AbCdEfGh123"),
        "wrong": db.add_source(city, "vk", "https://t.me/rajonka46", "x"),
        "gone": db.add_source(city, "vk", "https://vk.com/gone_group", "x"),
        "closed": db.add_source(city, "vk", "club7", "club7"),
        "back": db.add_source(city, "vk", "live_city", "live_city"),
        "feed": db.add_source(city, "rss", "https://56.ru/rss-feeds/rss.xml", "56.ru"),
        "vk_ok": db.add_source(city, "vk", "city_vk", "city_vk"),
    }
    db.source_refused(ids["back"], "VK 15: доступ к стене закрыт", 1)
    db.mark_tg_invite_failed("AbCdEfGh123", "Cannot get entity from a channel (or group) that you are not part of. "
                                            "Join the group and retry")
    db.add_post(post_id="tg_kursk_news_5", source="telegram", title="t", text="Новость", url="u", author="a",
                folder_id=city)
    db.add_post(post_id="vk_-9_1", source="vk", title="t", text="Новость 2", url="u", author="a", folder_id=city)
    conn = sqlite3.connect(tmp_path / "news.db")
    conn.execute("UPDATE posts SET parsed_at = ?", ("2026-11-16 10:00:00",))
    conn.execute("UPDATE sources SET created_at = '2026-09-01 10:00:00'")
    conn.execute("INSERT INTO sources (folder_id, type, value, name, created_at) "        # added yesterday, not read yet
                 "VALUES (?, 'telegram', 'brand_new', 'brand_new', '2026-11-16 10:00:00')", (city,))
    conn.execute("INSERT INTO rejected_posts VALUES ('tg_sleepy_3', ?, 'ad', 1, 1, '2026-10-20 10:00:00')", (city,))
    conn.commit()
    conn.close()
    return ids


VK = {"gone_group": {"error": {"error_code": 100}},
      "club7": {"response": [{"id": 7, "is_closed": 0, "wall": 0}]},
      "live_city": {"response": [{"id": 8, "is_closed": 0, "wall": 1}]},
      "city_vk": {"response": [{"id": 9, "is_closed": 0, "wall": 1}]}}


def audit(tmp_path, answers=VK):
    build(tmp_path)
    conn = sqlite3.connect(f"file:{tmp_path / 'news.db'}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    data = source_audit.Data(conn, NOW)
    conn.close()
    asked = []

    def ask(name, token):
        asked.append(name)
        return answers[name]
    groups, ok = source_audit.vk_groups(data.vk_keys(), "token", ask=ask, pause=0)
    return "\n".join(source_audit.report(data, groups, ok)), asked


def test_every_source_lands_under_its_action(tmp_path):
    text, asked = audit(tmp_path)
    assert sorted(asked) == ["city_vk", "club7", "gone_group", "live_city"]      # not the Telegram link typed as VK
    assert "Источников 10: в порядке 3, требуют действия 6" in text
    assert "brand_new" not in text                                              # too new to be silent
    assert "=== УДАЛИТЬ: 1\n  Курск | №5 | vk | https://vk.com/gone_group | VK: такой группы нет" in text
    assert "=== ЗАМЕНИТЬ: 1\n  Курск | №6 | vk | https://vk.com/club7 | VK: стена выключена - читать нечего" in text
    assert "=== ИСПРАВИТЬ: 1\n  Курск | №4 | vk | https://t.me/rajonka46 | ссылка telegram, а тип vk" in text
    assert "=== ПОДПИСАТЬСЯ: 1\n  Курск | №3 | telegram | https://t.me/+AbCdEfGh123" in text
    assert ("=== ВКЛЮЧИТЬ: 1\n  Курск | выключен | vk | https://vk.com/live_city | "
            "VK: группа сейчас открыта (выключена: VK 15: доступ к стене закрыт)") in text
    assert "=== МОЛЧИТ: 1\n  Курск | №2 | telegram | https://t.me/sleepy | последний пост 2026-10-20 (27 дн. назад)" in text
    assert "=== RSS: 1" in text and "сбор RSS выключен" in text


def test_vk_key_or_quota_trouble_skips_the_vk_check(tmp_path):
    answers = dict(VK, gone_group={"error": {"error_code": 5}})
    text, _ = audit(tmp_path, answers)
    assert "(VK не проверен: ключ или квота; групп VK без проверки 3)" in text
    assert "=== УДАЛИТЬ" not in text and "=== ЗАМЕНИТЬ" not in text
    assert "| vk |" not in text.split("=== МОЛЧИТ")[1].split("===")[0]      # VK groups are not «silent» unchecked


def test_a_group_vk_did_not_answer_about_is_to_check(tmp_path):
    answers = dict(VK, club7={"error": {"error_code": 18}})
    text, _ = audit(tmp_path, answers)
    assert "=== ПРОВЕРИТЬ: 1\n  Курск | №6 | vk | https://vk.com/club7 | VK не ответил по группе: 18" in text


def test_vk_is_asked_again_after_a_network_failure_and_stops_on_quota(monkeypatch):
    monkeypatch.setattr(source_audit.time, "sleep", lambda seconds: None)
    replies = {"a": [{"error": {"error_code": "network"}}, {"response": [{"id": 1}]}],
               "b": [{"error": {"error_code": 6}}, {"error": {"error_code": 100}}]}
    groups, ok = source_audit.vk_groups(["a", "b"], "token", ask=lambda name, token: replies[name].pop(0), pause=0)
    assert ok and groups["a"] == {"id": 1} and groups["b"] is source_audit.NOT_FOUND
    groups, ok = source_audit.vk_groups(["a"], "token", ask=lambda name, token: {"error": {"error_code": 29}}, pause=0)
    assert (groups, ok) == ({}, False)


def test_a_closed_wall_is_readable_and_not_to_replace(tmp_path):
    """wall=3: only members may post, the bot's key reads it (17.11.2026)."""
    text, _ = audit(tmp_path, dict(VK, club7={"response": [{"id": 7, "is_closed": 0, "wall": 3}]}))
    assert "=== ЗАМЕНИТЬ" not in text and "club7" not in text.split("=== МОЛЧИТ")[0].split("=== ИСПРАВИТЬ")[0]
