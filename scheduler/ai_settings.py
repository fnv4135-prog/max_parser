# scheduler/ai_settings.py
"""
Что происходит после правки настроек ИИ-фильтра (#26). Сами правки - экраны
handlers/ai_filter.py, хранение и пересмотр вердиктов - database.py,
«ИИ-ФИЛЬТР»: вердикты меняются той же транзакцией, что и настройки
(set_ai_city - сброс, когда поменялся вопрос к модели; set_ai_region_words -
пересчёт без модели по её хранимому ответу). Здесь - то, что делают
фоновые части бота после правки города: срочные в городе без фильтра
выключаются, пул города доливается вне очереди. И запись вердикта модели
четырьмя путями проверки (record_verdict).

Пост плана, у которого вердикт сброшен или стал отказом, в канал не уходит:
правило при отправке (scheduler/delivery._swap_unchecked).
"""
import logging

from database import db

log = logging.getLogger(__name__)


def after_city_change(folder_id: int, old: dict, reset: int) -> None:
    """Режим, регион или название города изменились (old - как было, reset -
    сколько вердиктов сбросила правка)."""
    from scheduler.autopilot_jobs import mark_hungry
    from scheduler.urgent import drop_cities_without_filter
    new = db.ai_city(folder_id)
    if all(new[k] == old[k] for k in ("mode", "region_id", "city")):
        return
    drop_cities_without_filter()
    mark_hungry(folder_id)
    log.info(f"[AI_SETTINGS] город {folder_id}: {old['mode']}/{old['region_id']}/{old['city']!r} -> "
             f"{new['mode']}/{new['region_id']}/{new['city']!r}, сброшено вердиктов {reset}")


def record_verdict(post_id: int, settings, result: dict) -> bool | None:
    """Вердикт модели по посту - в базу; возвращает, прошёл ли пост. Если тем
    временем пост проверил другой путь (доливка, "Заменить", срочные), его
    вердикт главный - он и возвращается. None - настройки города поменялись,
    пока модель думала: вердикт по старым настройкам не нужен, пост
    проверится заново (решения нет)."""
    if db.save_ai_verdict(post_id, settings, result):
        return result['passed']
    current = db.get_post_by_id(post_id) or {}
    if current.get('ai_model'):
        return not current.get('ai_reject_reason')
    log.info(f"[AI_SETTINGS] пост {post_id}: настройки города {settings.folder_id} изменились во время "
             f"проверки - вердикт не записан")
    return None
