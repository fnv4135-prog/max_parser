"""AI filter settings stay consistent (issue #27).

A city folder is filtered only when it is in ENABLED_FOLDER_IDS and has a
region, a clean city name and region marker stems. Missing one of them does
not crash anything: the folder is just filtered worse, silently. These tests
turn that into a CI failure.
"""
import pytest

from utils import ai_filter as af

REGIONAL = af.ENABLED_FOLDER_IDS - af.AD_ONLY_FOLDER_IDS


def test_every_regional_folder_has_region_city_and_markers():
    assert set(af.FOLDER_REGIONS) == REGIONAL
    assert set(af.FOLDER_CITIES) == REGIONAL
    assert set(af.REGION_MARKERS) == REGIONAL


@pytest.mark.parametrize("folder_id", sorted(REGIONAL))
def test_marker_stems_are_clean(folder_id):
    stems = af.REGION_MARKERS[folder_id]
    assert stems, "no stems"
    assert all(s == s.lower() and s.strip() == s for s in stems)
    assert len(stems) == len(set(stems)), "duplicate stems"


def test_both_tyumen_folders_share_one_list():
    assert af.REGION_MARKERS[25] is af.REGION_MARKERS[7]
    assert af.FOLDER_REGIONS[25] == af.FOLDER_REGIONS[7]


@pytest.mark.parametrize("text,stem", [
    ("ДТП в Тюмени на улице Республики", "тюмен"),
    ("Тюменцы вышли на субботник", "тюмен"),
    ("В Тобольске открыли новый мост", "тобольск"),
    ("Ишимские школьники победили на олимпиаде", "ишим"),
])
def test_tyumen_72_finds_its_region(text, stem):
    assert af.find_region_marker(text, 25) == stem


def test_tyumen_72_does_not_take_other_regions():
    assert af.find_region_marker("В Воронеже открыли парк", 25) is None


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
    assert af.find_region_marker(text, 26) == stem


@pytest.mark.parametrize("text", [
    "Ярослав Петров стал чемпионом мира",          # a name, not the city
    "В Ростове-на-Дону открыли парк",              # Rostov-on-Don is folder 6
    "Борисоглебск получил новый мост",             # a Voronezh region town too
    "Любимый парк горожан закрыли на ремонт",
])
def test_yaroslavl_does_not_take_names_and_other_regions(text):
    assert af.find_region_marker(text, 26) is None


def test_yaroslavl_prompt_names_the_city_and_region():
    prompt = af.city_prompt("Пост", 26)
    assert "Ярославль" in prompt and "Ярославская область" in prompt


# --- Москва 77 (folder 27, 05.10) -----------------------------------------------------

def test_both_moscow_folders_share_one_list():
    assert af.REGION_MARKERS[27] is af.REGION_MARKERS[22]
    assert af.FOLDER_REGIONS[27] == af.FOLDER_REGIONS[22]
    assert af.FOLDER_CITIES[27] == af.FOLDER_CITIES[22]


@pytest.mark.parametrize("text,stem", [
    ("В Москве открыли новую станцию метро", "москв"),
    ("Подмосковье накрыл снегопад", "подмосковь"),
    ("Жители Подмосковья получили выплаты", "подмосковь"),
    ("Подмосковная электричка задержалась", "подмосковн"),
    ("В Химках отремонтировали дорогу", "химк"),
])
def test_moscow_77_finds_its_region(text, stem):
    assert af.find_region_marker(text, 27) == stem


def test_moscow_77_does_not_take_other_regions():
    assert af.find_region_marker("В Ярославле открыли новую школу", 27) is None
