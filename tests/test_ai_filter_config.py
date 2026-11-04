"""AI filter settings stay consistent (issue #27; in the database since #26).

A city folder is filtered well only with a region, a clean city name and
region words. Missing one of them does not crash anything: the folder is just
filtered worse, silently. These tests check the settings the move from the
code into the database makes (tests/filter_fixtures.py)."""
import pytest

from utils import ai_filter as af
from filter_fixtures import seed_settings, settings as S  # noqa: E402

REGIONAL = {f for f, st in seed_settings().items() if not st.is_aggregator}


@pytest.mark.parametrize("folder_id", sorted(REGIONAL))
def test_every_regional_folder_has_region_city_and_markers(folder_id):
    st = S(folder_id)
    assert st.region and st.city and st.markers


@pytest.mark.parametrize("folder_id", sorted(REGIONAL))
def test_marker_stems_are_clean(folder_id):
    stems = S(folder_id).markers
    assert all(s == s.lower() and s.strip() == s and "ё" not in s and " " not in s for s in stems)
    assert len(stems) == len(set(stems)), "duplicate stems"


def test_both_tyumen_folders_share_one_region():
    assert (S(25).region, S(25).markers) == (S(7).region, S(7).markers)


@pytest.mark.parametrize("text,stem", [
    ("ДТП в Тюмени на улице Республики", "тюмен"),
    ("Тюменцы вышли на субботник", "тюмен"),
    ("В Тобольске открыли новый мост", "тобольск"),
    ("Ишимские школьники победили на олимпиаде", "ишим"),
])
def test_tyumen_72_finds_its_region(text, stem):
    assert af.find_region_marker(text, S(25)) == stem


def test_tyumen_72_does_not_take_other_regions():
    assert af.find_region_marker("В Воронеже открыли парк", S(25)) is None


# --- Ярославль (folder 26, 05.10) ------------------------------------------------------

@pytest.mark.parametrize("text,stem", [
    ("В Ярославле открыли новую школу", "ярославл"),
    ("Ярославский областной суд вынес решение", "ярославск"),
    ("Ярославцы вышли на субботник", "ярославц"),
    ("В Рыбинске отремонтировали мост", "рыбинск"),
    ("Переславль-Залесский принял туристов", "переславл"),
    ("Фестиваль в Угличе собрал тысячи гостей", "углич"),
    ("Тутаевский район получил новые автобусы", "тутаев"),
    ("ДТП в Гаврилов-Яме", "гаврилов-ям"),
    ("Жители Пошехонья ждут новый мост", "пошехонь"),
])
def test_yaroslavl_finds_its_region(text, stem):
    assert af.find_region_marker(text, S(26)) == stem


@pytest.mark.parametrize("text", [
    "Ярослав Петров стал чемпионом мира",          # a name, not the city
    "В Ростове-на-Дону открыли парк",              # Rostov-on-Don is folder 6
    "Борисоглебск получил новый мост",             # a Voronezh region town too
    "Любимый парк горожан закрыли на ремонт",
])
def test_yaroslavl_does_not_take_names_and_other_regions(text):
    assert af.find_region_marker(text, S(26)) is None


def test_yaroslavl_prompt_names_the_city_and_region():
    prompt = af.city_prompt("Пост", S(26))
    assert "Ярославль" in prompt and "Ярославская область" in prompt


# --- Москва 77 (folder 27, 05.10) -----------------------------------------------------

def test_both_moscow_folders_share_one_region():
    assert (S(27).region, S(27).city, S(27).markers) == (S(22).region, S(22).city, S(22).markers)


@pytest.mark.parametrize("text,stem", [
    ("В Москве открыли новую станцию метро", "москв"),
    ("Подмосковье накрыл снегопад", "подмосковь"),
    ("Жители Подмосковья получили выплаты", "подмосковь"),
    ("Подмосковная электричка задержалась", "подмосковн"),
    ("В Химках отремонтировали дорогу", "химк"),
])
def test_moscow_77_finds_its_region(text, stem):
    assert af.find_region_marker(text, S(27)) == stem


def test_moscow_77_does_not_take_other_regions():
    assert af.find_region_marker("В Ярославле открыли новую школу", S(27)) is None
