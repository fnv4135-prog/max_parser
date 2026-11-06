# handlers/media_pick.py
"""
Экран «Ред. медиа» (#81, срочные 1.1, решения владельца 05-06.11) - один на
три места: срочная (handlers/urgent.py), пост плана в /today и автопилоте
(handlers/autopilot.py), пост из /posts (handlers/post_edit.py).

MAX не показывает в кнопках миниатюр, поэтому медиа - номерами: номер -
порядок элемента в посте. Нажатие ставит или снимает галочку и сохраняется
сразу (как галочки городов); «К посту» показывает пост с выбранными медиа.
Снять можно все - тогда уйдёт только текст. Порядок медиа не меняется.

Выбор - номера полного списка медиа (utils/media_items.load_pick), None -
все: «Выбрать все» всегда возвращает исходное. Где хранится - решает место:
у срочной и слота - в базе, у поста /posts - в памяти, как остальные правки
этого пути до публикации.
"""
from handlers._kb import checkbox
from max_api import btn_callback
from utils.media_items import load_pick

PER_ROW = 5
MAIN_MENU = "back_to_main_menu"


def screen(total: int, pick, prefix: str, back: str) -> tuple:
    """(текст, кнопки). Нажатие номера - f"{prefix}|{номер с нуля}", «Выбрать
    все» - f"{prefix}|all", «Снять все» - f"{prefix}|none"; «К посту» - back."""
    footer = [[btn_callback("К посту", back), btn_callback("Главное меню", MAIN_MENU)]]
    if not total:
        return "У поста нет медиа.", footer
    chosen = set(range(total)) if load_pick(pick) is None else set(load_pick(pick))
    count = len(chosen & set(range(total)))
    numbers = [btn_callback(checkbox(str(i + 1), i in chosen), f"{prefix}|{i}") for i in range(total)]
    rows = [numbers[i:i + PER_ROW] for i in range(0, total, PER_ROW)]
    rows.append([btn_callback("Выбрать все", f"{prefix}|all"), btn_callback("Снять все", f"{prefix}|none")])
    return f"Медиа поста: отмечено {count} из {total}. Номер - порядок в посте", rows + footer


def key_of(payload: str):
    """Что нажато: номер (с нуля), "all", "none"; испорченная кнопка - None."""
    raw = payload.rsplit("|", 1)[-1]
    if raw in ("all", "none"):
        return raw
    return int(raw) if raw.isdigit() else None


def note(pick, total: int) -> str:
    """Строка на экране поста, когда медиа выбраны не все; иначе пусто."""
    chosen = load_pick(pick)
    if chosen is None or not total:
        return ""
    count = len([i for i in chosen if i < total])
    return "Медиа: только текст" if not count else f"Медиа: {count} из {total}"
