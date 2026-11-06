"""AI filter settings in the database, managed from the bot (#26, 04.11).

- The settings that lived in utils/ai_filter.py move into the database once:
  a region (what the model is told, its words and excluded phrases) and a
  city (mode, region, name for the model). Pairs of cities that shared one
  word list share one region. Words are normalised on the way.
- Only the owner (OWNER_ID) changes them; every handler checks it itself.
- A new word is measured on the posts of the last week before it is saved.
- A change reviews old verdicts: a new word lifts "чужой регион" from posts
  it now finds; a new mode, region or name resets the city's fresh verdicts.
- At send time a plan post without a verdict in a filtered city does not go
  out: a checked post of the city goes instead.
- The autopilot is switched on without the filter, and the filter off under a
  running autopilot, only after a confirmation.
"""
import asyncio
import logging
import sqlite3
import sys
import types
from datetime import datetime, timedelta

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
import scheduler.delivery as delivery  # noqa: E402
import scheduler.jobs as jobs  # noqa: E402
from database import AI_EXCLUDE, AI_MARKER, Database, db  # noqa: E402
from fakes import ADMIN, Admin, FakeBot, labels, payloads  # noqa: E402
from filter_fixtures import settings as S  # noqa: E402
from scheduler import ai_settings  # noqa: E402
from utils import ai_filter as af  # noqa: E402
from utils import ai_filter_seed as seed  # noqa: E402
from utils import clock  # noqa: E402
import state  # noqa: E402
from utils.filter_settings import find_marker, normalize_word, phrase_problem, word_problem  # noqa: E402

ROSTOV, ROSTOV_2, KAZAN, CITY_WITHOUT = 6, 33, 8, 34


def _region_id(folder_id):
    return db.ai_city(folder_id)["region_id"]


def _sql(query, args=()):
    conn = sqlite3.connect(db.db_path)
    try:
        rows = conn.execute(query, args).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _city(folder_id, name):
    _sql("INSERT OR IGNORE INTO folders (id, name) VALUES (?, ?)", (folder_id, name))


_seq = iter(range(1, 100_000))


def _post(folder_id, text, *, hours_ago=1, model="m", reason=None, says=None):
    """A post; with model - checked. says - what the model answered ("ad",
    "region", "ad,region", "" - neither); None - unknown, as posts checked
    before #26 (a refusal's answer comes from its reason labels)."""
    key = f"vk_-{folder_id}_{next(_seq)}"
    db.add_post(post_id=key, source="vk", title="t", text=text, url="u", author="a", folder_id=folder_id,
                published_at=clock.utc_now() - timedelta(hours=hours_ago))
    pid = db.get_post_by_source_id(key)["id"]
    if model:
        db.set_ai_model(pid, model)
    if reason:
        db.set_ai_reject_reason(pid, reason)
    if says is not None:
        _sql("UPDATE posts SET ai_model_says = ? WHERE id = ?", (says, pid))
    return pid


def _row(post_id):
    post = db.get_post_by_id(post_id)
    return post["ai_model"], post["ai_reject_reason"]


# --- the move from the code ----------------------------------------------------------------

def test_the_move_keeps_every_city_and_the_shared_regions():
    from filter_fixtures import seed_settings
    assert set(seed_settings()) == set(seed.FOLDERS)
    for folder_id, (mode, region, city) in seed.FOLDERS.items():
        st = S(folder_id)
        assert (st.mode, st.region or None, st.city) == (mode, region, city)
    shared = _sql_seed("SELECT region_id, COUNT(*) FROM folder_ai_settings GROUP BY region_id HAVING COUNT(*) > 1")
    assert len(shared) == 4                    # Тюмень, Москва, Казань, Ростов: two cities, one region each


def test_the_move_normalises_words_and_drops_the_dead_ones():
    moscow = S(22)
    assert "королев" in moscow.markers and "королёв" not in moscow.markers
    assert "ликино-дулев" in moscow.markers                                   # never matched before 04.11
    assert not any(" " in w for w in moscow.markers)                          # "сергиев посад" is gone
    assert af.find_region_marker("Пожар в Ликино-Дулёве", moscow) == "ликино-дулев"
    [(changes,)] = _sql_seed("SELECT new FROM ai_settings_log WHERE action = 'seed'")
    assert "«сергиев посад» не перенесено" in changes and "«королёв» -> «королев»" in changes


def _sql_seed(query):
    from filter_fixtures import seed_db
    conn = sqlite3.connect(seed_db())
    try:
        return conn.execute(query).fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("folder_id", sorted(seed.FOLDERS))
def test_prompts_and_words_are_the_ones_the_code_had(folder_id):
    """What the model is asked is the same as before the move, for every city."""
    mode, region, city = seed.FOLDERS[folder_id]
    st = S(folder_id)
    if st.is_aggregator:
        assert af.ad_check("Пост", st) == (af.aggregator_prompt("Пост"), af.RESPONSE_SCHEMA_AGGREGATOR)
        return
    assert af.city_prompt("Пост", st) == af.PROMPT_TEMPLATE_CITY.format(city=city, region=region, text="Пост")
    [(_, words, excludes, _note)] = [r for r in seed.REGIONS if r[0] == region]
    assert set(st.markers) == {normalize_word(w) for w in words if " " not in w}
    assert set(st.excludes) == set(excludes)


def test_excluded_phrases_stay_with_their_region():
    assert af.find_region_marker("Владимир Путин провёл совещание", S(10)) is None
    assert af.find_region_marker("Во Владимире открыли сквер", S(10)) == "владимир"
    assert af.find_region_marker("В Нижнем Новгороде пожар", S(1)) is None
    assert af.find_region_marker("Ростов Великий принял туристов", S(ROSTOV)) is None


def test_a_second_start_does_not_bring_back_a_deleted_word(tmp_path):
    path = tmp_path / "news.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE folders (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO folders (id, name) VALUES (6, 'Ростов')")
    conn.commit()
    conn.close()
    first = Database(str(path))
    region = first.ai_city(ROSTOV)["region_id"]
    assert first.set_ai_region_words(region, AI_MARKER, ["азов"], False, by=ADMIN)["changed"] == ["азов"]
    Database._migrated_paths.discard(str(path.resolve()))
    again = Database(str(path))                                   # the bot restarts
    assert "азов" not in again.ai_settings(ROSTOV).markers


def test_a_new_install_starts_with_every_city_off(tmp_path):
    fresh = Database(str(tmp_path / "news.db"))                    # no cities yet
    assert fresh.ai_filtered_folders() == set() and len(fresh.ai_regions()) == len(seed.REGIONS)


def test_the_database_refuses_a_broken_setting():
    logged = len(db.ai_settings_log())
    with pytest.raises(ValueError):                                # a region city needs a region and a name
        db.set_ai_city(CITY_WITHOUT, ADMIN, mode="region")
    assert db.ai_city(CITY_WITHOUT)["mode"] == "off" and len(db.ai_settings_log()) == logged
    with pytest.raises(sqlite3.IntegrityError):
        _sql("INSERT INTO folder_ai_settings (folder_id, mode) VALUES (99, 'regoin')")
    with pytest.raises(TypeError):
        db.set_ai_city(KAZAN, ADMIN, colour="red")


def test_off_means_no_settings_and_deleting_a_city_takes_them():
    db.set_ai_city(KAZAN, ADMIN, mode="off")
    assert db.ai_settings(KAZAN) is None and KAZAN not in db.ai_filtered_folders()
    _city(ROSTOV, "Ростов")
    db.set_urgent_mode([ROSTOV], "manual")
    db.delete_folder(ROSTOV)
    assert _sql("SELECT COUNT(*) FROM folder_ai_settings WHERE folder_id = ?", (ROSTOV,)) == [(0,)]
    assert _sql("SELECT COUNT(*) FROM urgent_cities WHERE folder_id = ?", (ROSTOV,)) == [(0,)]


def test_every_change_is_in_the_log():
    db.set_ai_city(KAZAN, ADMIN, city="Казань-столица")
    db.set_ai_region_words(_region_id(KAZAN), AI_MARKER, ["иннопол"], True, by=ADMIN)
    log = db.ai_settings_log(2)
    assert [(e["by"], e["target"], e["action"]) for e in log] == [
        (ADMIN, f"region:{_region_id(KAZAN)}", "add_marker"), (ADMIN, f"city:{KAZAN}", "set")]
    assert log[1]["old"] == '{"city": "Казань"}' and log[1]["new"] == '{"city": "Казань-столица"}'


# --- the word rule -----------------------------------------------------------------------------

@pytest.mark.parametrize("raw, problem", [
    ("Королёв", None), ("ликино-дулёв", None), ("ухт", "короче"), ("сергиев посад", "одно слово"),
    ("моск@ва", "только"), ("а" * 31, "длиннее"), ("", "пустое"),
])
def test_word_rules(raw, problem):
    found = word_problem(normalize_word(raw))
    assert (found is None) if problem is None else (problem in found)


def test_phrase_rules():
    assert phrase_problem("нижний новгород") is None and "короче" in phrase_problem("а б")


def test_a_word_finds_its_endings_only():
    assert find_marker("Суворовский район", ("суворовск",)) == "суворовск"
    assert find_marker("суворовскийпарк", ("суворовск",)) is None


# --- reviewing old verdicts ----------------------------------------------------------------------

def _words(folder_id, kind, words, add):
    return db.set_ai_region_words(_region_id(folder_id), kind, words, add, by=ADMIN)


def test_a_new_word_lifts_the_region_refusal_it_now_explains():
    rescued = _post(ROSTOV, "В Суворовском отключат воду", reason="[фон] чужой регион: не Ростов")
    ad = _post(ROSTOV, "В Суворовском скидки", reason="[фон] реклама: магазин; чужой регион: тест")
    other = _post(ROSTOV, "В Сочи открыли пляж", reason="[фон] чужой регион: Сочи")
    old = _post(ROSTOV, "В Суворовском прорвало трубу", hours_ago=30, reason="[фон] чужой регион: тест")
    twin = _post(ROSTOV_2, "Суворовский микрорайон без света", reason="[фон] чужой регион: тест")
    planned = _post(ROSTOV, "Суворовский рынок закрыт", reason="[фон] чужой регион: тест")
    db.add_scheduled_post(planned, ["-1"], clock.utc_now() + timedelta(hours=1), text="x", folder_id=ROSTOV)
    done = _words(ROSTOV, AI_MARKER, ["суворовск"], True)
    assert (done["changed"], done["lifted"], done["revoked"], done["recheck"]) == (["суворовск"], 4, 0, 0)
    for post in (rescued, twin, old, planned):                     # both cities of the region, any age
        assert _row(post) == ("m", None), post
    assert _row(ad)[1] and _row(other)[1]


def test_a_removed_word_takes_back_the_approvals_it_made(monkeypatch):
    """The owner removes a word because it let foreign news in: what it let in
    goes back to a refusal, a planned post too - and that post is not sent."""
    let_in = _post(ROSTOV, f"{TEXT}: Азов, набережная", says="region")
    planned = _post(ROSTOV, f"{TEXT}: в Азове ремонт", says="region")
    sid = _plan_slot(planned, ROSTOV)
    own = _post(ROSTOV, f"{TEXT}: Азов и Ростов", says="")              # the model said own region itself
    legacy = _post(ROSTOV, f"{TEXT}: азовский порт")                    # before #26: answer unknown
    legacy_other = _post(ROSTOV, f"{TEXT}: Таганрог")                   # unknown, but no word ever matched
    spare = _post(ROSTOV, f"{TEXT}: Ростов, спокойный день", says="")
    done = _words(ROSTOV, AI_MARKER, ["азов"], False)
    assert (done["revoked"], done["recheck"], done["lifted"]) == (2, 1, 0)
    assert _row(let_in)[1].startswith("чужой регион:") and _row(planned)[1]
    assert _row(own) == ("m", None) and _row(legacy) == (None, None) and _row(legacy_other) == ("m", None)
    bot = FakeBot()
    _send(monkeypatch, bot)
    put_instead = db.get_scheduled_by_id(sid)["post_id"]                  # a refused post never goes out
    assert put_instead in (own, spare, legacy_other) and _row(put_instead) == ("m", None)   # any approved one
    assert len(bot.sends_to(-801)) == 1 and "ремонт" not in str(bot.sends_to(-801))


def test_a_new_exclusion_takes_back_what_only_the_phrase_let_in():
    sea = _post(ROSTOV, "Азовское море штормит", says="region")
    town = _post(ROSTOV, "В Азове открыли школу", says="region")
    done = _words(ROSTOV, AI_EXCLUDE, ["азовское море"], True)
    assert done["revoked"] == 1 and _row(sea)[1] and _row(town) == ("m", None)


def test_a_post_being_sent_and_a_sent_post_are_not_touched():
    sending = _post(ROSTOV, "Азов: новость", says="region")
    sid = db.add_scheduled_post(sending, ["-1"], clock.utc_now(), text="x", folder_id=ROSTOV)
    _sql("UPDATE scheduled_posts SET status = 'sending' WHERE id = ?", (sid,))
    sent = _post(ROSTOV, "Азов: другая новость", says="region")
    _sql("UPDATE posts SET is_posted = 1 WHERE id = ?", (sent,))
    _words(ROSTOV, AI_MARKER, ["азов"], False)
    assert _row(sending) == ("m", None) and _row(sent) == ("m", None)
    _, reset = db.set_ai_city(ROSTOV, ADMIN, city="Ростов-на-Дону!")
    assert reset == 0 and _row(sending)[0] and _row(sent)[0]


def test_a_new_mode_resets_every_unsent_verdict_in_the_same_change():
    fresh = _post(KAZAN, "Новость Казани", reason="[фон] чужой регион: тест")
    passed = _post(KAZAN, "Ещё новость Казани")
    old = _post(KAZAN, "Старая новость", hours_ago=30)
    planned = _post(KAZAN, "Новость в плане")
    db.add_scheduled_post(planned, ["-1"], clock.utc_now() + timedelta(hours=1), text="x", folder_id=KAZAN)
    other_city = _post(ROSTOV, "Новость Ростова")
    previous, reset = db.set_ai_city(KAZAN, ADMIN, mode="ad_only")      # nothing else needs to run
    assert previous["mode"] == "region" and reset == 4
    for post in (fresh, passed, old, planned):
        assert _row(post) == (None, None), post
    assert _row(other_city)[0]
    assert '"reset": 4' in db.ai_settings_log(1)[0]["new"]


def test_region_and_name_are_not_asked_in_the_ad_only_mode():
    db.set_ai_city(KAZAN, ADMIN, mode="ad_only")
    checked = _post(KAZAN, "Новость Казани")
    _, reset = db.set_ai_city(KAZAN, ADMIN, city="Казань-2", region_id=_region_id(ROSTOV))
    assert reset == 0 and _row(checked)[0]
    _, reset = db.set_ai_city(KAZAN, ADMIN, mode="region")               # now they are asked
    assert reset == 1 and _row(checked) == (None, None)


def test_two_changes_in_one_second_are_two_versions(monkeypatch):
    """A verdict the model gave between two quick changes is not saved."""
    frozen = clock.utc_now()
    monkeypatch.setattr(clock, "utc_now", lambda: frozen)
    post = _post(ROSTOV, "Суворовский рынок", model=None)
    seen = db.ai_settings(ROSTOV)
    _words(ROSTOV, AI_MARKER, ["темерник"], True)
    assert db.ai_settings(ROSTOV).version != seen.version
    assert not db.save_ai_verdict(post, seen, {"passed": False, "reason": "чужой регион: тест", "model": "m",
                                               "says": ("region",)})


def test_switching_the_filter_off_switches_urgent_posts_off():
    db.set_urgent_mode([KAZAN, ROSTOV], "manual")
    previous, reset = db.set_ai_city(KAZAN, ADMIN, mode="off")
    ai_settings.after_city_change(KAZAN, previous, reset)
    assert db.urgent_modes() == {KAZAN: "off", ROSTOV: "manual"}


# --- the rule at send time ---------------------------------------------------------------------

def _plan_slot(post_id, folder_id, **extra):
    return db.add_scheduled_post(post_id, ["-801"], clock.utc_now() - timedelta(minutes=1),
                                 text=db.get_post_by_id(post_id)["text"], folder_id=folder_id, **extra)


def _send(monkeypatch, bot):
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    delivery._process_started = None
    asyncio.run(jobs.check_scheduled_posts())


TEXT = "Новость про жизнь города — подробности о том, что произошло сегодня"


def test_an_unchecked_plan_post_does_not_go_out(monkeypatch, caplog):
    _city(KAZAN, "Казань")
    unchecked = _post(KAZAN, f"{TEXT} 1", model=None)
    checked = _post(KAZAN, f"{TEXT} 2")
    sid = _plan_slot(unchecked, KAZAN)
    bot = FakeBot()
    _send(monkeypatch, bot)
    [(_, chat, text, _att, _mid)] = [c for c in bot.calls if c[0] == "send"]
    assert chat == -801 and f"{TEXT} 2" in str(text)
    assert db.get_scheduled_by_id(sid)["post_id"] == checked
    assert f"пост {unchecked} не одобрен ИИ-фильтром - в слот поставлен одобренный {checked}" in caplog.text


def test_a_slot_waits_for_the_verdict_of_its_post_then_gives_up(monkeypatch):
    """A settings change reset the verdict of a planned post and the pool is
    empty: the slot waits for the refill instead of failing at once."""
    _city(KAZAN, "Казань")
    db.save_autopilot_settings(KAZAN, is_enabled=1, posts_per_day=2, slots=["10:00"])
    pid = _post(KAZAN, f"{TEXT} 1", model=None)
    sid = _plan_slot(pid, KAZAN)
    bot = FakeBot()
    for _ in range(4):                                               # waits do not spend the send retries
        _send(monkeypatch, bot)
        _sql("UPDATE scheduled_posts SET next_try_at = NULL WHERE id = ?", (sid,))
    slot = db.get_scheduled_by_id(sid)
    assert bot.sends_to(-801) == [] and (slot["status"], slot["outcome"], slot["attempts"]) == (
        "pending", "unchecked: waiting for a verdict", 0)
    db.set_ai_model(pid, "m")                                         # the refill checked it: approved
    _sql("UPDATE scheduled_posts SET next_try_at = NULL WHERE id = ?", (sid,))
    _send(monkeypatch, bot)
    assert db.get_scheduled_by_id(sid)["status"] == "sent" and len(bot.sends_to(-801)) == 1
    late = _plan_slot(_post(KAZAN, f"{TEXT} 2", model=None), KAZAN)
    _sql("UPDATE scheduled_posts SET scheduled_at = ? WHERE id = ?",
         ((clock.utc_now() - delivery.UNCHECKED_WAIT - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"), late))
    delivery._process_started = clock.utc_now() - timedelta(hours=2)     # not "late after downtime"
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    asyncio.run(jobs.check_scheduled_posts())
    assert (db.get_scheduled_by_id(late)["status"], db.get_scheduled_by_id(late)["outcome"]) == (
        "failed", "unchecked: no checked post to put instead")


def test_a_refused_plan_post_fails_at_once_without_a_replacement(monkeypatch):
    _city(KAZAN, "Казань")
    sid = _plan_slot(_post(KAZAN, f"{TEXT} 1", reason="чужой регион: тест"), KAZAN)
    bot = FakeBot()
    _send(monkeypatch, bot)
    slot = db.get_scheduled_by_id(sid)
    assert bot.sends_to(-801) == [] and (slot["status"], slot["outcome"]) == (
        "failed", "unchecked: no checked post to put instead")


@pytest.mark.parametrize("case", ["admin_edit", "no_filter"])
def test_admins_text_and_cities_without_the_filter_go_as_they_are(monkeypatch, case):
    folder = KAZAN if case == "admin_edit" else CITY_WITHOUT
    _city(folder, "Город")
    unchecked = _post(folder, f"{TEXT} 1", model=None)
    _post(folder, f"{TEXT} 2")
    sid = _plan_slot(unchecked, folder)
    if case == "admin_edit":
        db.update_scheduled_text(sid, "Админ поправил текст и решил сам", None)
    bot = FakeBot()
    _send(monkeypatch, bot)
    assert db.get_scheduled_by_id(sid)["post_id"] == unchecked and len(bot.sends_to(-801)) == 1


# --- the autopilot needs the filter, or a confirmation -------------------------------------------

def _autopilot(folder_id):
    _city(folder_id, "Город")
    db.save_autopilot_settings(folder_id, is_enabled=0, posts_per_day=2, slots=["10:00"])


def test_autopilot_without_the_filter_asks_first():
    _autopilot(CITY_WITHOUT)
    a = Admin(FakeBot(), build=main._build_dispatcher)
    a.press(f"ap_enable|{CITY_WITHOUT}")
    text, buttons = a.bot.last_screen()
    assert "выключен ИИ-фильтр" in str(text) and payloads(buttons)[0] == f"ap_enable|{CITY_WITHOUT}|yes"
    assert not db.get_autopilot_settings(CITY_WITHOUT)["is_enabled"]
    a.press(f"ap_enable|{CITY_WITHOUT}|yes")
    assert db.get_autopilot_settings(CITY_WITHOUT)["is_enabled"]
    assert "ИИ-фильтр: выключен" in str(a.bot.last_screen()[0])


def test_autopilot_with_the_filter_starts_at_once():
    _autopilot(KAZAN)
    a = Admin(FakeBot(), build=main._build_dispatcher)
    a.press(f"ap_enable|{KAZAN}")
    assert db.get_autopilot_settings(KAZAN)["is_enabled"]
    assert "ИИ-фильтр: реклама и регион" in str(a.bot.last_screen()[0])


# --- the screens -------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _no_input_left():
    """The screens keep input in module dicts: no test sees another's."""
    for d in (state.user_state, state.user_ai_input, state.user_ai_pending):
        d.clear()
    yield
    for d in (state.user_state, state.user_ai_input, state.user_ai_pending):
        d.clear()


@pytest.fixture
def owner(monkeypatch):
    import handlers._kb as kb
    monkeypatch.setattr(kb, "OWNER_IDS", [ADMIN])
    _city(KAZAN, "Казань")
    _city(ROSTOV, "Ростов")
    _city(ROSTOV_2, "Ростов-на-Дону")
    _city(CITY_WITHOUT, "Вологда 35")
    return Admin(FakeBot(), build=main._build_dispatcher)


def screen(a):
    text, buttons = a.bot.last_screen()
    return str(text), buttons


def test_the_city_screen_opens_from_the_city_and_admins_only_look(monkeypatch):
    _city(KAZAN, "Казань")
    a = Admin(FakeBot(), build=main._build_dispatcher)                # an admin, not the owner
    a.press(f"city_{KAZAN}")
    assert f"aif|city|{KAZAN}" in payloads(screen(a)[1])
    a.press(f"aif|city|{KAZAN}")
    text, buttons = screen(a)
    assert "Регион: Республика Татарстан (слов: 20)" in text and "может только владелец" in text
    assert labels(buttons) == ["Слова региона", "Назад", "Главное меню"]
    for forged in (f"aif|mode|{KAZAN}|off", f"aif|setreg|{KAZAN}|1", f"aif|words|1|{KAZAN}|marker|add"):
        a.press(forged)                                             # an old owner screen, or forged
        assert db.ai_city(KAZAN)["mode"] == "region"
        assert a.bot.answers()[-1] == "Менять настройки ИИ-фильтра может только владелец"


def test_owner_sets_up_a_new_city_from_a_known_region(owner):
    owner.press(f"aif|city|{CITY_WITHOUT}")
    assert "Режим: выключен" in screen(owner)[0]
    owner.press(f"aif|mode|{CITY_WITHOUT}|region")                  # not yet: no region, no name
    assert "Сначала выберите регион и название" in screen(owner)[0]
    owner.press(f"aif|regions|{CITY_WITHOUT}")
    vologda = next(r["id"] for r in db.ai_regions() if r["name"] == "Вологодская область")
    assert f"aif|setreg|{CITY_WITHOUT}|{vologda}" in payloads(screen(owner)[1])
    owner.press(f"aif|setreg|{CITY_WITHOUT}|{vologda}")
    owner.press(f"aif|cityname|{CITY_WITHOUT}")
    owner.say("Вологда")
    owner.press(f"aif|mode|{CITY_WITHOUT}|region")
    st = db.ai_settings(CITY_WITHOUT)
    assert (st.city, st.region, st.markers) == ("Вологда", "Вологодская область", S(19).markers)
    assert "Действует для: " in _region_text(owner, vologda, CITY_WITHOUT) and "Вологда 35" in _region_text(
        owner, vologda, CITY_WITHOUT)


def _region_text(a, region_id, folder_id):
    a.press(f"aif|reg|{region_id}|{folder_id}")
    return screen(a)[0]


def test_switching_off_under_a_running_autopilot_asks_first(owner):
    db.save_autopilot_settings(KAZAN, is_enabled=1, posts_per_day=2, slots=["10:00"])
    owner.press(f"aif|mode|{KAZAN}|off")
    assert db.ai_city(KAZAN)["mode"] == "region" and "Выключить фильтр?" in screen(owner)[0]
    owner.press(f"aif|mode|{KAZAN}|off|yes")
    assert db.ai_city(KAZAN)["mode"] == "off"


def test_a_new_region_by_name(owner):
    owner.press(f"aif|newreg|{CITY_WITHOUT}")
    owner.say("Ленинградская область")
    region = next(r for r in db.ai_regions() if r["name"] == "Ленинградская область")
    # not bound yet: a word-less region would reset the city's verdicts at once
    assert region["folders"] == [] and "Регион создан" in screen(owner)[0]
    assert f"aif|setreg|{CITY_WITHOUT}|{region['id']}" in payloads(screen(owner)[1])
    owner.press(f"aif|setreg|{CITY_WITHOUT}|{region['id']}")
    assert db.ai_city(CITY_WITHOUT)["region_id"] == region["id"]
    owner.press(f"aif|reg|{region['id']}|{CITY_WITHOUT}")
    assert f"aif|setreg|{CITY_WITHOUT}|{region['id']}" not in payloads(screen(owner)[1])
    owner.press(f"aif|newreg|{CITY_WITHOUT}")
    owner.say("Ленинградская область")
    assert "уже есть" in screen(owner)[0]


def test_new_words_are_measured_before_they_are_saved(owner):
    region = _region_id(ROSTOV)
    for i in range(3):
        _post(ROSTOV_2, f"Суворовский район: новость {i}")
    _post(KAZAN, "В Суворовском районе Казани снег")                   # another city has it too
    for i in range(5):
        _post(KAZAN, f"Ленинский район Казани, новость {i}")
    owner.press(f"aif|words|{region}|{ROSTOV}|marker|add")
    owner.say("Суворовск, Ленинск;  азов\nухт")
    text, buttons = screen(owner)
    assert "суворовск - за 7 дн. нашлось бы в своих городах 3, в чужих 1" in text
    assert "ленинск - за 7 дн. нашлось бы в своих городах 0, в чужих 5 (осторожно" in text
    assert "азов - уже есть" in text and "ухт - короче 4 букв" in text
    assert "суворовск" not in db.ai_settings(ROSTOV).markers                    # not saved yet
    owner.press(payloads(buttons)[0])                                         # Сохранить
    assert {"суворовск", "ленинск"} <= set(db.ai_settings(ROSTOV_2).markers)
    assert "Сохранено: 2" in screen(owner)[0]


def test_a_preview_left_open_while_words_changed_is_not_saved(owner):
    region = _region_id(ROSTOV)
    owner.press(f"aif|words|{region}|{ROSTOV}|marker|add")
    owner.say("суворовск")
    save = payloads(screen(owner)[1])[0]
    db.set_ai_region_words(region, AI_MARKER, ["темерник"], True, by=ADMIN)   # another change meanwhile
    owner.press(save)
    assert "суворовск" not in db.ai_settings(ROSTOV).markers and "Настройки изменились" in screen(owner)[0]
    owner.press(save)                                                         # the same old button again
    assert owner.bot.answers()[-1].startswith("Настройки изменились")


def test_words_and_exclusions_are_removed_and_added(owner):
    region = _region_id(ROSTOV)
    owner.press(f"aif|words|{region}|{ROSTOV}|marker|del")
    owner.say("азов, нет-такого")
    text, buttons = screen(owner)
    assert "✗ нет-такого - такого нет" in text
    owner.press(payloads(buttons)[0])
    assert "азов" not in db.ai_settings(ROSTOV).markers
    owner.press(f"aif|words|{region}|{ROSTOV}|exclude|add")
    owner.say("Азовское море")
    owner.press(payloads(screen(owner)[1])[0])
    assert "азовское море" in db.ai_settings(ROSTOV_2).excludes
    assert db.ai_settings_log(1)[0]["action"] == f"add_{AI_EXCLUDE}"


def test_a_typed_city_name_is_saved_and_resets_verdicts(owner):
    post = _post(KAZAN, "Новость Казани")
    owner.press(f"aif|cityname|{KAZAN}")
    owner.say("  Казань  ")
    assert db.ai_settings(KAZAN).city == "Казань"
    owner.press(f"aif|cityname|{KAZAN}")
    owner.say("Город Казань")
    assert db.ai_settings(KAZAN).city == "Город Казань" and _row(post) == (None, None)
    assert "на перепроверку: 1 постов" in screen(owner)[0]


def test_the_seed_is_what_the_code_had():
    """The seed is history: 23 regions and 28 cities with the filter on 04.11."""
    assert len(seed.REGIONS) == 23 and len(seed.FOLDERS) == 28
    assert sum(mode == "ad_only" for mode, _, _ in seed.FOLDERS.values()) == 1          # ИЗБА


def test_a_word_already_there_changes_nothing_and_logs_nothing():
    region = _region_id(ROSTOV)
    before = len(db.ai_settings_log(100))
    version = db.ai_region(region)["version"]
    assert db.set_ai_region_words(region, AI_MARKER, ["азов"], True, by=ADMIN)["changed"] == []
    assert db.set_ai_region_words(region, AI_MARKER, ["нет-такого"], False, by=ADMIN)["changed"] == []
    assert len(db.ai_settings_log(100)) == before and db.ai_region(region)["version"] == version


def test_only_the_latest_preview_can_be_saved(owner):
    region = _region_id(ROSTOV)
    owner.press(f"aif|words|{region}|{ROSTOV}|marker|add")
    owner.say("суворовск")
    first = payloads(screen(owner)[1])[0]
    owner.press(f"aif|words|{region}|{ROSTOV}|marker|add")
    owner.say("темерник")
    owner.press(first)                                                        # the older screen's button
    assert owner.bot.answers()[-1].startswith("Настройки изменились")
    assert not {"суворовск", "темерник"} & set(db.ai_settings(ROSTOV).markers)


def test_the_pool_refill_skips_a_city_whose_filter_was_switched_off(monkeypatch):
    import scheduler.autopilot_jobs as aj
    calls = []

    async def classify(text, *, settings, source="", post_id=None, background=False):
        calls.append(post_id)
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}
    monkeypatch.setattr(aj, "classify_post", classify)
    _city(KAZAN, "Казань")
    db.save_autopilot_settings(KAZAN, is_enabled=1, posts_per_day=2, slots=["10:00"])
    _post(KAZAN, TEXT, model=None)
    db.set_ai_city(KAZAN, ADMIN, mode="off")                                 # while the queue went round
    assert asyncio.run(aj._refill_batch(db.get_autopilot_settings(KAZAN))) == (0, False)
    assert calls == []


def test_an_urgent_post_waits_when_its_filter_was_switched_off(monkeypatch):
    from scheduler import urgent
    calls = []

    async def classify(text, *, settings, source="", post_id=None, background=False):
        calls.append(post_id)
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}
    monkeypatch.setattr(af, "classify_post", classify)
    monkeypatch.setattr(urgent, "get_bot", lambda: None)
    _city(KAZAN, "Казань")
    db.set_urgent_mode([KAZAN], "manual")
    pid = _post(KAZAN, "ДТП на перекрёстке", model=None)
    assert db.queue_urgent(pid, "дтп")
    db.set_ai_city(KAZAN, ADMIN, mode="off")
    asyncio.run(urgent.urgent_pass())
    assert calls == [] and db.get_urgent(pid)["urgent_status"] == "check"
    # switched off after the pass picked the city: the check itself gives no verdict
    assert asyncio.run(urgent._verdict(db.get_urgent(pid))) == (None, False) and calls == []


# --- every button: input cancelled, payload and objects checked -----------------------------

def test_any_filter_button_cancels_a_started_input(owner):
    """The owner asked to add words to Rostov, then went to another screen:
    his next message is not words for Rostov any more."""
    region = _region_id(ROSTOV)
    before = db.ai_region(region)["markers"]
    owner.press(f"aif|words|{region}|{ROSTOV}|marker|add")
    owner.press(f"aif|city|{KAZAN}")
    owner.say("суворовск")
    assert db.ai_region(region)["markers"] == before and not state.user_ai_input and not state.user_ai_pending
    for button in (f"aif|modes|{KAZAN}", f"aif|regions|{KAZAN}", f"aif|reg|{region}|{ROSTOV}",
                   f"aif|mode|{KAZAN}|bogus", f"aif|setreg|{KAZAN}|{_region_id(KAZAN)}"):
        owner.press(f"aif|cityname|{KAZAN}")
        owner.press(button)
        assert not state.user_ai_input, button
        owner.say("Не название")
        assert db.ai_city(KAZAN)["city"] != "Не название", button


def test_a_preview_dies_with_any_other_button(owner):
    region = _region_id(ROSTOV)
    owner.press(f"aif|words|{region}|{ROSTOV}|marker|add")
    owner.say("суворовск")
    token = state.user_ai_pending[ADMIN]["token"]
    owner.press(f"aif|city|{ROSTOV}")                               # walked away from the preview
    owner.press(f"aif|save|{token}")
    assert "суворовск" not in db.ai_region(region)["markers"]
    assert owner.bot.answers()[-1].startswith("Настройки изменились")


@pytest.mark.parametrize("payload", [
    "aif|city|", "aif|city|abc", "aif|mode|x|off", "aif|setreg|6", "aif|setreg|6|y", "aif|reg|1",
    "aif|words|1", "aif|words|q|6|marker|add", "aif|save|", "aif|modes|-",
])
def test_broken_buttons_change_nothing(owner, payload, caplog):
    log_before = len(db.ai_settings_log())
    owner.press(payload)
    assert len(db.ai_settings_log()) == log_before and not state.user_ai_input
    # refused on purpose, not by a crash the dispatcher swallowed
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR or r.exc_info]


def test_buttons_of_a_deleted_city(owner):
    db.delete_folder(CITY_WITHOUT)
    for button in (f"aif|city|{CITY_WITHOUT}", f"aif|mode|{CITY_WITHOUT}|ad_only", f"aif|cityname|{CITY_WITHOUT}",
                   f"aif|setreg|{CITY_WITHOUT}|{_region_id(KAZAN)}", f"aif|newreg|{CITY_WITHOUT}"):
        owner.press(button)
        assert "Город не найден" in screen(owner)[0], button
        assert "back_to_cities_main" in payloads(screen(owner)[1])
    assert db.ai_city(CITY_WITHOUT)["mode"] == "off" and not state.user_ai_input
    assert not any(e["target"] == f"city:{CITY_WITHOUT}" for e in db.ai_settings_log())


def test_a_city_deleted_while_its_name_is_typed(owner):
    owner.press(f"aif|cityname|{CITY_WITHOUT}")
    db.delete_folder(CITY_WITHOUT)
    owner.say("Вологда")
    assert "Город не найден" in screen(owner)[0]
    assert db.ai_city(CITY_WITHOUT)["city"] == ""                   # no orphan settings row


def test_a_missing_region(owner):
    for button in (f"aif|setreg|{KAZAN}|9999", f"aif|reg|9999|{KAZAN}", f"aif|words|9999|{KAZAN}|marker|add"):
        owner.press(button)
        assert "Регион не найден" in screen(owner)[0], button
    assert db.ai_city(KAZAN)["region_id"] == _region_id(KAZAN) and not state.user_ai_input


def test_new_region_name_rules(owner):
    owner.press(f"aif|newreg|{KAZAN}")
    owner.say("я" * 81)
    text = screen(owner)[0]
    assert "до 80 знаков" in text and "Регион города" in text       # back on the regions list
    assert not any(r["name"] == "я" * 81 for r in db.ai_regions())


def test_leaving_the_filter_screens_by_another_button_cancels_the_input(owner):
    """Words asked, then the main menu: the next message is about something
    else and must not rename the city or become region words."""
    region = _region_id(ROSTOV)
    owner.press(f"aif|cityname|{KAZAN}")
    owner.press("back_to_cities_main")
    owner.say("Привет")
    assert db.ai_city(KAZAN)["city"] == "Казань" and not state.user_ai_input
    owner.press(f"aif|words|{region}|{ROSTOV}|marker|add")
    owner.say("суворовск")
    token = state.user_ai_pending[ADMIN]["token"]
    owner.press(f"city_{ROSTOV}")
    owner.press(f"aif|save|{token}")
    assert "суворовск" not in db.ai_region(region)["markers"]


def test_another_features_input_survives_a_press(owner):
    state.user_state[ADMIN] = "some_other_feature"
    owner.press("back_to_cities_main")
    assert state.user_state.get(ADMIN) == "some_other_feature"


def test_the_plan_build_stops_asking_by_old_settings(monkeypatch):
    """The settings changed while the plan was built: the rest is checked by
    the new ones, not sent to the model for verdicts that are thrown away."""
    import scheduler.autopilot_jobs as aj
    seen = []

    async def classify(text, *, settings, source="", post_id=None, background=False):
        seen.append(settings.city)
        if len(seen) == 1:
            db.set_ai_city(KAZAN, ADMIN, city="Казань-новая")
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}
    monkeypatch.setattr(aj, "classify_post", classify)
    _city(KAZAN, "Казань")
    for i in range(4):
        _post(KAZAN, f"{TEXT} {i}", model=None)
    asyncio.run(aj._build_plan(KAZAN, 2, ["10:00", "11:00"], "Казань"))
    assert seen[0] == "Казань" and set(seen[1:]) == {"Казань-новая"}


def test_the_refill_stops_its_batch_when_the_settings_change(monkeypatch):
    import scheduler.autopilot_jobs as aj
    calls = []

    async def classify(text, *, settings, source="", post_id=None, background=False):
        calls.append(post_id)
        db.set_ai_city(KAZAN, ADMIN, city=f"Казань {len(calls)}")
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}
    monkeypatch.setattr(aj, "classify_post", classify)
    _city(KAZAN, "Казань")
    db.save_autopilot_settings(KAZAN, is_enabled=1, posts_per_day=2, slots=["10:00"])
    for i in range(4):
        _post(KAZAN, f"{TEXT} {i}", model=None)
    assert asyncio.run(aj._refill_batch(db.get_autopilot_settings(KAZAN))) == (0, True)
    assert len(calls) == 1


def test_a_saved_verdict_keeps_what_the_model_said():
    """A verdict written by the bot itself carries the model's answer, so a
    later word change is decided without the model."""
    post = _post(ROSTOV, "В Азове ремонт моста", model=None)
    result = {"passed": True, "reason": "ок", "model": "m", "says": ("region",)}   # let in by "азов"
    assert db.save_ai_verdict(post, db.ai_settings(ROSTOV), result)
    assert db.get_post_by_id(post)["ai_model_says"] == "region"
    assert _words(ROSTOV, AI_MARKER, ["азов"], False)["revoked"] == 1 and _row(post)[1]


def test_a_verdict_saved_during_the_recount_is_recounted_too(monkeypatch):
    """The slow part runs without the lock: a post the model checked meanwhile
    is decided in the short write, not left with a decision by the old words."""
    region = _region_id(ROSTOV)
    meanwhile = _post(ROSTOV, "В Азове ремонт", model=None)
    real, calls = db.connect, []

    def connect():
        calls.append(1)
        if len(calls) == 2:                                          # the write begins
            _sql("UPDATE posts SET ai_model = 'm', ai_model_says = 'region' WHERE id = ?", (meanwhile,))
        return real()
    monkeypatch.setattr(db, "connect", connect)
    done = db.set_ai_region_words(region, AI_MARKER, ["азов"], False, by=ADMIN)
    assert done["revoked"] == 1 and _row(meanwhile)[1]


def test_a_change_during_the_recount_wins_and_this_one_is_refused(monkeypatch):
    region = _region_id(ROSTOV)
    real, calls = db.connect, []

    def connect():
        calls.append(1)
        if len(calls) == 2:
            _sql("UPDATE ai_regions SET version = version + 1 WHERE id = ?", (region,))
        return real()
    monkeypatch.setattr(db, "connect", connect)
    assert db.set_ai_region_words(region, AI_MARKER, ["азов"], False, by=ADMIN) is None
    monkeypatch.setattr(db, "connect", real)
    assert "азов" in db.ai_region(region)["markers"]


def test_an_urgent_post_goes_back_to_the_check_when_its_verdict_changes():
    _city(KAZAN, "Казань")
    db.set_urgent_mode([KAZAN], "manual")
    pid = _post(KAZAN, "ДТП на перекрёстке", says="")
    assert db.queue_urgent(pid, "дтп")
    db.set_urgent_approved(pid, needs_media=False, at=clock.utc_now())
    assert db.get_urgent(pid)["urgent_status"] == "ready"
    db.set_ai_city(KAZAN, ADMIN, city="Казань-2")
    assert db.get_urgent(pid)["urgent_status"] == "check" and _row(pid) == (None, None)


def test_the_plan_build_does_not_trust_its_old_list(monkeypatch):
    """A word change revoked an approved candidate while the build waited for
    the model on another one: the revoked post is not planned."""
    import scheduler.autopilot_jobs as aj
    _city(ROSTOV, "Ростов")
    first = _post(ROSTOV, f"{TEXT}: Ростов", hours_ago=1, model=None)
    revoked = _post(ROSTOV, f"{TEXT}: Азов", hours_ago=2, says="region")
    kept = _post(ROSTOV, f"{TEXT}: Ростов, вечер", hours_ago=3, says="")

    async def classify(text, *, settings, source="", post_id=None, background=False):
        _words(ROSTOV, AI_MARKER, ["азов"], False)
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}
    monkeypatch.setattr(aj, "classify_post", classify)
    planned = asyncio.run(aj._build_plan(ROSTOV, 2, ["10:00", "11:00"], "Ростов"))
    # the first one's verdict came under the old words: not saved, not planned
    assert [p["id"] for p in planned] == [kept] and _row(revoked)[1] and _row(first) == (None, None)


def test_review_rule_for_posts_checked_before_the_change():
    from utils.filter_settings import RECHECK, review_verdict
    before, after = S(ROSTOV), af.FilterSettings(**{**S(ROSTOV).__dict__, "markers": ()})
    assert review_verdict("Азов: новость", False, None, before, after) == RECHECK      # held by a word
    assert review_verdict("Сочи: новость", False, None, before, after) is None         # no word ever matched
    assert review_verdict("Азов: новость", True, None, before, after) is None          # a refusal stays


def test_an_urgent_post_goes_back_to_the_check_after_a_word_change():
    _city(ROSTOV, "Ростов")
    db.set_urgent_mode([ROSTOV], "manual")
    pid = _post(ROSTOV, "ДТП в Азове", says="region")
    assert db.queue_urgent(pid, "дтп")
    db.set_urgent_approved(pid, needs_media=False, at=clock.utc_now())
    _words(ROSTOV, AI_MARKER, ["азов"], False)
    assert db.get_urgent(pid)["urgent_status"] == "check" and _row(pid)[1]


def test_old_refusals_get_the_models_answer_on_any_start(tmp_path):
    """A start stopped between adding the column and filling it: the next one
    fills it."""
    path = tmp_path / "news.db"
    first = Database(str(path))
    _city_in = sqlite3.connect(path)
    _city_in.execute("INSERT INTO posts (post_id, source, title, text, folder_id, ai_model, ai_reject_reason) "
                     "VALUES ('vk_1', 'vk', 't', 'x', 1, 'm', '[фон] чужой регион: тест')")
    _city_in.commit()
    _city_in.close()
    assert first.get_post_by_source_id("vk_1")["ai_model_says"] is None
    Database._migrated_paths.discard(str(path.resolve()))
    again = Database(str(path))
    assert again.get_post_by_source_id("vk_1")["ai_model_says"] == "region"


def test_the_plan_build_checks_a_post_whose_verdict_was_reset_meanwhile(monkeypatch):
    import scheduler.autopilot_jobs as aj
    _city(KAZAN, "Казань")
    first = _post(KAZAN, f"{TEXT} 1", hours_ago=1, model=None)
    reset = _post(KAZAN, f"{TEXT} 2", hours_ago=2, says="")
    # The plan reads the newest first (parsed_at); both came in the same second:
    # "reset" is made a second older, or the order was random (1 in ~40 runs).
    (raw,) = _sql("SELECT parsed_at FROM posts WHERE id = ?", (reset,))[0]
    older = datetime.fromisoformat(str(raw)) - timedelta(seconds=1)
    _sql("UPDATE posts SET parsed_at = ? WHERE id = ?", (str(older) if " " in str(raw) else older.isoformat(), reset))
    asked = []

    async def classify(text, *, settings, source="", post_id=None, background=False):
        asked.append(post_id)
        if post_id == first:
            db.set_ai_city(KAZAN, ADMIN, city="Казань-2")                 # resets every verdict
        return {"passed": True, "reason": "ок", "model": "m", "says": ()}
    monkeypatch.setattr(aj, "classify_post", classify)
    planned = asyncio.run(aj._build_plan(KAZAN, 2, ["10:00", "11:00"], "Казань"))
    assert reset in asked and [p["id"] for p in planned] == [reset]


def test_a_change_during_the_recount_of_a_region_without_cities(monkeypatch):
    region = db.add_ai_region("Ленинградская область", ADMIN)
    real, calls = db.connect, []

    def connect():
        calls.append(1)
        if len(calls) == 2:
            _sql("UPDATE ai_regions SET version = version + 1 WHERE id = ?", (region,))
        return real()
    monkeypatch.setattr(db, "connect", connect)
    assert db.set_ai_region_words(region, AI_MARKER, ["гатчин"], True, by=ADMIN) is None


def test_without_the_autopilot_nothing_would_check_it_so_the_slot_does_not_wait(monkeypatch):
    _city(KAZAN, "Казань")
    db.save_autopilot_settings(KAZAN, is_enabled=0, posts_per_day=2, slots=["10:00"])
    sid = _plan_slot(_post(KAZAN, f"{TEXT} 1", model=None), KAZAN)
    _send(monkeypatch, FakeBot())
    assert db.get_scheduled_by_id(sid)["status"] == "failed"
