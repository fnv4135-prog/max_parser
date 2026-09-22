"""
init_sources.py — начальное заполнение базы данных.

Запустить ОДИН РАЗ после первого запуска бота:
    cd /root/bots/max_news_parser
    python init_sources.py

Скрипт идемпотентный: повторный запуск не создаёт дублей
(при ошибке UNIQUE — просто пропускает).

ВАЖНО: запускать после того как бот хотя бы раз стартовал
и создал структуру БД (таблицы создаются в Database.init_db()).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from database import Database

db = Database()


def add_folder_if_missing(name: str) -> int:
    """Возвращает id папки — существующей или новой."""
    folders = db.get_folders()
    existing = next((f for f in folders if f['name'] == name), None)
    if existing:
        print(f"  → папка '{name}' уже есть (ID: {existing['id']})")
        return existing['id']
    folder_id = db.add_folder(name)
    print(f"  ✅ создана папка '{name}' (ID: {folder_id})")
    return folder_id


def add_source_safe(folder_id: int, source_type: str, value: str, name: str) -> bool:
    """Добавляет источник, пропускает дубли. Возвращает True если добавлен."""
    try:
        db.add_source(folder_id, source_type, value, name)
        return True
    except Exception as e:
        if "UNIQUE" in str(e):
            return False  # уже есть — не считаем ошибкой
        print(f"    ✗ {name}: {e}")
        return False


# def fill_folder(folder_name: str, vk_sources: list,
#                 tg_sources: list, rss_sources: list) -> None:
#     """Заполняет одну папку (город) источниками."""
#     print(f"\n{'=' * 50}")
#     print(f"🏙  {folder_name}")
#     print(f"{'=' * 50}")
#
#     folder_id = add_folder_if_missing(folder_name)
#
#     # VK
#     if vk_sources:
#         added = skipped = 0
#         print(f"\n🔵 VK ({len(vk_sources)} источников):")
#         for name, value in vk_sources:
#             if add_source_safe(folder_id, "vk", value, name):
#                 print(f"    ✓ {name}")
#                 added += 1
#             else:
#                 skipped += 1
#         print(f"    Добавлено: {added}, уже было: {skipped}")
#
#     # Telegram
#     if tg_sources:
#         added = skipped = 0
#         print(f"\n📱 Telegram ({len(tg_sources)} источников):")
#         for name, value in tg_sources:
#             if add_source_safe(folder_id, "telegram", value, name):
#                 print(f"    ✓ {name}")
#                 added += 1
#             else:
#                 skipped += 1
#         print(f"    Добавлено: {added}, уже было: {skipped}")
#
#     # RSS
#     if rss_sources:
#         added = skipped = 0
#         print(f"\n🌐 RSS ({len(rss_sources)} источников):")
#         for name, value in rss_sources:
#             if add_source_safe(folder_id, "rss", value, name):
#                 print(f"    ✓ {name}")
#                 added += 1
#             else:
#                 skipped += 1
#         print(f"    Добавлено: {added}, уже было: {skipped}")
#
#     # Итог по папке
#     all_sources = db.get_sources_by_folder(folder_id, active_only=False)
#     vk_cnt  = sum(1 for s in all_sources if s['type'] == 'vk')
#     tg_cnt  = sum(1 for s in all_sources if s['type'] == 'telegram')
#     rss_cnt = sum(1 for s in all_sources if s['type'] == 'rss')
#     print(f"\n📊 Итого в '{folder_name}': "
#           f"VK={vk_cnt}, TG={tg_cnt}, RSS={rss_cnt}, всего={vk_cnt+tg_cnt+rss_cnt}")

def fill_folder(folder_name: str, vk_sources: list,
                tg_sources: list, rss_sources: list = None) -> None:
    """Заполняет одну папку (город) источниками."""
    if rss_sources is None:
        rss_sources = []

    print(f"\n{'=' * 50}")
    print(f"🏙  {folder_name}")
    print(f"{'=' * 50}")

    folder_id = add_folder_if_missing(folder_name)

    # VK
    if vk_sources:
        added = skipped = 0
        print(f"\n🔵 VK ({len(vk_sources)} источников):")
        for name, value in vk_sources:
            if add_source_safe(folder_id, "vk", value, name):
                print(f"    ✓ {name}")
                added += 1
            else:
                skipped += 1
        print(f"    Добавлено: {added}, уже было: {skipped}")

    # Telegram
    if tg_sources:
        added = skipped = 0
        print(f"\n📱 Telegram ({len(tg_sources)} источников):")
        for name, value in tg_sources:
            if add_source_safe(folder_id, "telegram", value, name):
                print(f"    ✓ {name}")
                added += 1
            else:
                skipped += 1
        print(f"    Добавлено: {added}, уже было: {skipped}")

    # RSS
    if rss_sources:
        added = skipped = 0
        print(f"\n🌐 RSS ({len(rss_sources)} источников):")
        for name, value in rss_sources:
            if add_source_safe(folder_id, "rss", value, name):
                print(f"    ✓ {name}")
                added += 1
            else:
                skipped += 1
        print(f"    Добавлено: {added}, уже было: {skipped}")
    else:
        print("\n🌐 RSS источники: не добавлены (добавьте вручную или в коде)")

    # Итог по папке
    all_sources = db.get_sources_by_folder(folder_id, active_only=False)
    vk_cnt  = sum(1 for s in all_sources if s['type'] == 'vk')
    tg_cnt  = sum(1 for s in all_sources if s['type'] == 'telegram')
    rss_cnt = sum(1 for s in all_sources if s['type'] == 'rss')
    print(f"\n📊 Итого в '{folder_name}': "
          f"VK={vk_cnt}, TG={tg_cnt}, RSS={rss_cnt}, всего={vk_cnt+tg_cnt+rss_cnt}")

# ---------------------------------------------------------------------------
# Данные источников
# ---------------------------------------------------------------------------

VELIKIY_NOVGOROD_VK = [
    ("club215921691",                   "club215921691"),
    ("otzyvy_chp_velikiynovgorod",      "otzyvy_chp_velikiynovgorod"),
    ("pro_velikiy",                     "pro_velikiy"),
    ("novru",                           "novru"),
    ("blacklist_53",                    "blacklist_53"),
    ("novgorod_life",                   "novgorod_life"),
    ("region53",                        "region53"),
    ("club225447769",                   "club225447769"),
    ("club82399590",                    "club82399590"),
    ("harmony_of_the_forest",           "harmony_of_the_forest"),
    ("silva23111978",                   "silva23111978"),
    ("vnpfoto",                         "vnpfoto"),
    ("ilovenov",                        "ilovenov"),
    ("53gor53",                         "53gor53"),
    ("gorod_53",                        "gorod_53"),
    ("club83371885",                    "club83371885"),
]

VELIKIY_NOVGOROD_TG = [
    ("joinchat/FTJ_0RXjQAYyNWEy",      "https://t.me/joinchat/FTJ_0RXjQAYyNWEy"),
    ("novgorodtop",                     "https://t.me/novgorodtop"),
    ("joinchat/df2R9aEpe2RhYTNi",      "https://t.me/joinchat/df2R9aEpe2RhYTNi"),
    ("novgorod_smi",                    "https://t.me/novgorod_smi"),
    ("joinchat/jBuvpIB7qf4xYjUy",      "https://t.me/joinchat/jBuvpIB7qf4xYjUy"),
    ("joinchat/EJaquHVEoapkODJi",      "https://t.me/joinchat/EJaquHVEoapkODJi"),
    ("joinchat/jASlMSsGoi0wZDEy",      "https://t.me/joinchat/jASlMSsGoi0wZDEy"),
    ("news53_53",                       "https://t.me/news53_53"),
    ("joinchat/skfxZoKy-INmNjhi",      "https://t.me/joinchat/skfxZoKy-INmNjhi"),
    ("freeportalvn",                    "https://t.me/freeportalvn"),
    ("NovgorodchinaNEWS",              "https://t.me/NovgorodchinaNEWS"),
    ("womanvn",                         "https://t.me/womanvn"),
    ("pvn53",                           "https://t.me/pvn53"),
    ("regionvn53",                      "https://t.me/regionvn53"),
    ("chudomamacom",                    "https://t.me/chudomamacom"),
    ("novgorodproc",                    "https://t.me/novgorodproc"),
    ("joinchat/2W9lC7SEhPQ5ZDEy",      "https://t.me/joinchat/2W9lC7SEhPQ5ZDEy"),
]

# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------

def main() -> None:
    print("📦 Инициализация базы данных MAX News Parser")
    print("Запуск только на свежей БД или для добавления новых источников.\n")

    fill_folder(
        folder_name="Великий Новгород",
        vk_sources=VELIKIY_NOVGOROD_VK,
        tg_sources=VELIKIY_NOVGOROD_TG,
        rss_sources=[],   # добавляйте вручную через /sources в боте
    )

    # Другие города — добавьте по аналогии:
    #
    # fill_folder(
    #     folder_name="Медногорск Кувандык",
    #     vk_sources=[...],
    #     tg_sources=[...],
    #     rss_sources=[],
    # )

    print(f"\n{'=' * 50}")
    print("✅ Готово!")
    print(f"{'=' * 50}")
    print("\n💡 Следующие шаги:")
    print("   1. Добавьте каналы публикации через /channels в боте")
    print("   2. RSS-ленты добавьте через /sources (нужен точный URL)")
    print("   3. Запустите парсинг через /parse_now")


if __name__ == "__main__":
    main()
