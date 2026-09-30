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
