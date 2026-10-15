"""What the AI filter and the plan let through (15.10, owner's decisions).

- Kaliningrad (folder 28) gets the AI filter: its own city and region in the
  prompt and the agreed words that mark a post as local.
- A post shorter than MIN_POST_CHARS does not go into the plan, "Заменить" or
  the pool refill: plans had texts of 12-20 characters.
- A post an admin removed ("Заменить", "Удалить слот") is kept with its text
  and the AI verdict for REMOVED_BY_ADMIN_DAYS: a casino ad in ИЗБА was
  replaced and gone before anyone could see who let it through.
- Both prompts share one definition of an ad (AD_DEFINITION): a deciding
  question and a check instead of a list of cases.
"""
import sqlite3
import sys
import types
from datetime import UTC, datetime, timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import MIN_POST_CHARS, REMOVED_BY_ADMIN_DAYS, db  # noqa: E402
from fakes import Admin, FakeBot  # noqa: E402
from utils import ai_filter as af  # noqa: E402

KALININGRAD, CHELYABINSK = 28, 4


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def post(folder_id, key, text, *, approved=True):
    db.add_post(post_id=key, source="vk", source_name="Паблик", title="t", text=text, url="u", author="a",
                folder_id=folder_id, published_at=_now() - timedelta(hours=1))
    row = db.get_post_by_source_id(key)
    if approved:
        db.set_ai_model(row["id"], "m")
    return row["id"]


def ids(rows):
    return [r["id"] for r in rows]


# --- Kaliningrad ------------------------------------------------------------------------------

def test_kaliningrad_has_the_filter_with_its_city_and_region():
    assert KALININGRAD in af.ENABLED_FOLDER_IDS
    prompt = af.city_prompt("Новость", KALININGRAD)
    assert "Город канала: Калининград" in prompt
    assert "Регион канала: Калининградская область" in prompt


@pytest.mark.parametrize("text", [
    "В Калининграде открыли сквер", "Калининградская область получит деньги", "калининградцы вышли на субботник",
    "Кёнигсберг в старых фото", "На Куршской косе нашли кита", "В Светлогорске шторм",
    "Черняховск отмечает день города", "Багратионовский район", "Дорогу в Правдинске починят",
    "Полесск без воды", "Ладушкин", "В Славске открыли школу",
])
def test_kaliningrad_words_mark_a_post_as_local(text):
    assert af.find_region_marker(text, KALININGRAD)


@pytest.mark.parametrize("text", [
    "Советский район Казани", "Шторм на Балтийском море у Петербурга", "Иван Гусев стал чемпионом",
    "В Гурьевске Кузбасса прорвало трубу", "Озерск Челябинской области", "Пионерский лагерь открыт",
    "Янтарный браслет", "Зеленоградский округ Москвы",
])
def test_words_left_out_do_not_make_a_post_local(text):
    assert af.find_region_marker(text, KALININGRAD) is None


def test_the_left_out_words_do_not_steal_other_cities():
    assert af.find_region_marker("В Гурьевске прорвало трубу", 5)       # still Kemerovo's
    assert af.find_region_marker("Озерск закрыли", CHELYABINSK)         # still Chelyabinsk's


# --- short posts ------------------------------------------------------------------------------

SHORT = "Ракетная опасность! " + "!" * (MIN_POST_CHARS - 21)           # 49 characters
ENOUGH = "В городе перекрыли мост, объезд по соседней улице."            # 50 characters


def test_threshold_texts():
    assert len(SHORT) == MIN_POST_CHARS - 1 and len(ENOUGH) == MIN_POST_CHARS


def test_short_post_goes_nowhere_but_stays_in_the_base():
    short = post(CHELYABINSK, "short", "   " + SHORT + "\n\n")          # spaces do not count
    enough = post(CHELYABINSK, "enough", ENOUGH)
    unchecked_short = post(CHELYABINSK, "ushort", SHORT + " ", approved=False)
    unchecked = post(CHELYABINSK, "unchecked", ENOUGH + " Подробности позже.", approved=False)

    assert set(ids(db.get_posts_for_autopilot(CHELYABINSK))) == {enough, unchecked}
    assert set(ids(db.get_posts_for_replacement(CHELYABINSK))) == {enough, unchecked}
    assert db.get_ai_pool_count(CHELYABINSK) == 1
    assert ids(db.get_unclassified_posts_for_autopilot(CHELYABINSK, 10)) == [unchecked]
    assert db.count_unclassified_posts_for_autopilot(CHELYABINSK) == 1
    assert db.get_post_by_id(short) and db.get_post_by_id(unchecked_short)


def test_media_of_a_short_post_is_not_preloaded():
    db.save_autopilot_settings(CHELYABINSK, is_enabled=1, posts_per_day=1, slots=["10:00"])
    db.add_post(post_id="sp", source="vk", source_name="Паблик", title="t", text=SHORT, url="u", author="a",
                folder_id=CHELYABINSK, published_at=_now() - timedelta(hours=1), media_urls=["https://x/1.jpg"])
    db.set_ai_model(db.get_post_by_source_id("sp")["id"], "m")
    db.add_post(post_id="lp", source="vk", source_name="Паблик", title="t", text=ENOUGH, url="u", author="a",
                folder_id=CHELYABINSK, published_at=_now() - timedelta(hours=1), media_urls=["https://x/2.jpg"])
    long_one = db.get_post_by_source_id("lp")["id"]
    db.set_ai_model(long_one, "m")
    assert [p["id"] for p in db.get_posts_for_preload()] == [long_one]


# --- posts the admin removed ------------------------------------------------------------------

@pytest.fixture
def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def removed():
    conn = sqlite3.connect(db.db_path)
    rows = conn.execute("SELECT post_id, folder_id, source_name, text, ai_model, ai_reject_reason, reason "
                        "FROM removed_by_admin ORDER BY id").fetchall()
    conn.close()
    return rows


def test_replace_keeps_a_copy_of_the_removed_post(admin, monkeypatch):
    casino = post(CHELYABINSK, "casino", "Мне выпал подарок Holiday Drink за 427 звёзд с бесплатного спина в RubUP")
    spare = post(CHELYABINSK, "spare", ENOUGH)
    sid = db.add_scheduled_post(post_id=casino, channel_ids=["-501"], scheduled_at=datetime(2030, 1, 1, 9, 0),
                                text=db.get_post_by_id(casino)["text"], folder_id=CHELYABINSK)

    admin.press(f"ap_replace|{CHELYABINSK}|{sid}|0|2030-01-01")

    assert db.get_scheduled_by_id(sid)["post_id"] == spare
    assert db.get_post_by_id(casino) is None                           # removed as before
    [(pid, folder, source, text, model, reject, reason)] = removed()
    assert (pid, folder, source, model, reject, reason) == (casino, CHELYABINSK, "Паблик", "m", None, "replace")
    assert "RubUP" in text
    conn = sqlite3.connect(db.db_path)
    assert conn.execute("SELECT source_key, url FROM removed_by_admin").fetchone() == ("casino", "u")
    conn.close()


def test_delete_slot_keeps_a_copy_too(admin):
    planned = post(CHELYABINSK, "planned", ENOUGH)
    sid = db.add_scheduled_post(post_id=planned, channel_ids=["-501"], scheduled_at=datetime(2030, 1, 1, 9, 0),
                                text=ENOUGH, folder_id=CHELYABINSK)

    admin.press(f"confirm_del_slot|{sid}|{CHELYABINSK}|0|2030-01-01|ap")

    assert [r[6] for r in removed()] == ["slot_deleted"]


def test_the_copy_keeps_the_ai_verdict():
    rejected = post(CHELYABINSK, "rej", ENOUGH)
    db.set_ai_reject_reason(rejected, "реклама: казино")
    db.delete_post(rejected, reason="replace")
    [(_, _, _, _, model, reject, _)] = removed()
    assert (model, reject) == ("m", "реклама: казино")


@pytest.mark.parametrize("reason", ["broken_media", "cleanup", "test"])
def test_other_deletions_are_not_kept(reason):
    db.delete_post(post(CHELYABINSK, "p", ENOUGH), reason=reason)
    assert removed() == []


def test_copies_are_kept_for_two_weeks():
    assert REMOVED_BY_ADMIN_DAYS == 14                                 # owner, 15.10
    for key, days in (("fresh", 13), ("old", 15)):
        db.delete_post(post(CHELYABINSK, key, ENOUGH + key), reason="replace")
        conn = sqlite3.connect(db.db_path)
        conn.execute("UPDATE removed_by_admin SET removed_at = datetime('now', ?) WHERE text LIKE ?",
                     (f"-{days} days", f"%{key}"))
        conn.commit()
        conn.close()

    db.cleanup_old_posts()

    assert [r[3][-5:] for r in removed()] == ["fresh"]


# --- the prompts --------------------------------------------------------------------------------
# One definition of an ad for both prompts (15.10): the city and ИЗБА texts had
# drifted apart, and ИЗБА did not know native ads at all.

@pytest.mark.parametrize("prompt", [af.city_prompt("П", CHELYABINSK), af.aggregator_prompt("П")],
                         ids=["city", "aggregator"])
def test_both_prompts_carry_the_one_definition(prompt):
    assert af.AD_DEFINITION in prompt


def test_the_definition_is_a_test_not_a_list_of_cases():
    d = " ".join(af.AD_DEFINITION.split())
    assert "Главный вопрос: зачем существует этот пост?" in d
    assert "замени название продвигаемой стороны" in d
    assert "Пост без продвигаемой стороны — не реклама" in d            # the default
    assert "решай по главному герою" in d                               # the tie-break


@pytest.mark.parametrize("kind", ["прямая", "нативная", "самопродвижение источника",
                                  "приглашение сыграть или получить выгоду", "вакансии"])
def test_the_kinds_of_ads(kind):
    assert "— " + kind in " ".join(af.AD_DEFINITION.split())


def test_news_about_rates_and_gambling_stays_news():
    not_ad = " ".join(af.AD_DEFINITION[af.AD_DEFINITION.index("Не реклама"):].split())   # lines are wrapped
    for words in ("новости о компаниях, где компания — участник события", "ключевая ставка", "как о факте",
                  "предупреждения о мошенниках", "итоги официальных конкурсов", "просьбы о помощи",
                  "ссылка на источник новости", "бесплатные мероприятия"):
        assert words in not_ad, words


def test_aggregator_checks_only_ads():
    assert "проверяй только рекламу" in af.aggregator_prompt("П")
    assert "ЧУЖОЙ РЕГИОН" not in af.aggregator_prompt("П")


def test_the_bot_checks_izba_with_the_aggregator_prompt(monkeypatch):
    import asyncio
    seen = []

    async def fake_enqueue(prompt, schema, source, background, use_api):
        seen.append((prompt, schema))
        return {"reason": "реклама казино", "passed": False}, "m"

    monkeypatch.setattr(af, "_enqueue", fake_enqueue)
    result = asyncio.run(af.classify_post("Бонус за спин", folder_id=14, source="автопилот"))

    assert seen == [(af.aggregator_prompt("Бонус за спин"), af.RESPONSE_SCHEMA_AGGREGATOR)]
    assert result["passed"] is False
