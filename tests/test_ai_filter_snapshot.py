# tests/test_ai_filter_snapshot.py
"""
Перенос настроек ИИ-фильтра из кода в базу (#26) не изменил ни одного
решения: промпт каждого города и его слова региона после переноса - те же,
что давал код до 04.11 (utils/ai_filter.py на 75080d2).

Отпечаток старого кода снят один раз, скриптом над `git show
75080d2:utils/ai_filter.py`: для каждой включённой папки - режим, промпт на
SAMPLE и слова региона так, как их нормализует перенос (строчные, "ё" -> "е",
слова из нескольких слов не переносятся - в тексте они не находились). Тест
считает тот же отпечаток по настройкам после переноса. Разошёлся - перенос
или промпт поменяли решение фильтра: это не рефакторинг, а правка фильтра,
и она проверяется на наборе постов (scripts/ai_filter_check.py).
"""
import hashlib
import json

from filter_fixtures import seed_settings
from utils import ai_filter as af
from utils.filter_settings import stems_in, text_words

SAMPLE = "Тестовый пост: в городе открыли новую школу."
OLD_CODE_DIGEST = "bf395cda141e88a24dfca6bee511a326d780dca2ab8baf4ffbe9272531c33fce"
OLD_CODE_FOLDERS = 28


def test_moving_the_settings_to_the_database_changed_no_decision():
    rows = []
    for folder_id, st in sorted(seed_settings().items()):
        prompt = af.aggregator_prompt(SAMPLE) if st.is_aggregator else af.city_prompt(SAMPLE, st)
        rows.append([folder_id, st.is_aggregator, prompt, sorted(st.markers)])
    blob = json.dumps(rows, ensure_ascii=False, sort_keys=True)
    assert len(rows) == OLD_CODE_FOLDERS
    assert hashlib.sha256(blob.encode()).hexdigest() == OLD_CODE_DIGEST


# Фразы-исключения кода до 04.11 - один список на все города (_MARKER_EXCLUDE).
# Теперь у каждого региона свои; решение то же, если у каждого города есть все
# старые фразы, в которых нашлось бы его слово, и нет новых.
OLD_CODE_EXCLUDES = (
    "владимир путин", "владимира путина", "владимиру путину", "владимиром путиным", "владимире путине",
    "владимир зеленский", "владимира зеленского", "ростов великий", "ростова великого", "нижний новгород",
    "нижнем новгороде", "нижнего новгорода", "нижнему новгороду",
)


def test_exclusions_per_region_decide_as_the_one_list_did():
    for folder_id, st in seed_settings().items():
        needed = {p for p in OLD_CODE_EXCLUDES if stems_in(text_words(p), set(st.markers))}
        assert needed <= set(st.excludes) <= set(OLD_CODE_EXCLUDES), folder_id
