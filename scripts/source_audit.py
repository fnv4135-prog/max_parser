"""Проверка источников: каждый - жив ли и что с ним делать (раз в месяц,
docs/operations.md «Проверка источников»; первая - 17.11.2026).

Только чтение: база (mode=ro); VK - groups.getById по каждой группе ключом
бота (ключ из .env не печатается); Telegram не опрашивается - берётся то, что
бот уже записал (tg_invite_peers). Около 400 запросов к VK, 3 в секунду - пара
минут; запускать с :05 до :25, пока сбор VK не идёт тем же ключом.

    cd /root/bots/max_parser && venv/bin/python scripts/source_audit.py > /tmp/source_audit.txt

Что печатается - источники по действиям (город, номер в списке бота, ссылка,
причина, id):
  УДАЛИТЬ      - группы VK нет или она заблокирована;
  ЗАМЕНИТЬ     - группа закрыта или стена выключена: ключ бота её не прочтёт
                 (стена «закрытая», wall=3, читается - только писать нельзя);
  ИСПРАВИТЬ    - ссылка другой площадки или не адрес;
  ПОДПИСАТЬСЯ  - аккаунт бота не в канале по приглашению;
  НОВАЯ ССЫЛКА - приглашение истекло;
  ВКЛЮЧИТЬ     - выключенная группа сейчас открыта;
  РЕШИТЬ       - выключен по другой причине: включить или удалить в боте
                 (Источники -> город -> ⛔ Выключенные);
  МОЛЧИТ       - ни одного поста SILENT_DAYS дней (бот помнит MEMORY_DAYS);
  ПРОВЕРИТЬ    - площадка ответила непонятно;
  RSS          - сбор RSS выключен с 14.08.2026 по решению заказчика.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import daily_check as dc  # noqa: E402  (ROOT в sys.path, база только чтением)
from bots_core import sources  # noqa: E402
from utils import clock  # noqa: E402

SILENT_DAYS = 14          # нет ни одного поста столько дней - «молчит»
MEMORY_DAYS = 30          # столько бот помнит отвергнутые и удалённые посты (POST_MEMORY_DAYS)
ORDER = ("УДАЛИТЬ", "ЗАМЕНИТЬ", "ИСПРАВИТЬ", "ПОДПИСАТЬСЯ", "НОВАЯ ССЫЛКА", "ЖДАТЬ", "ВКЛЮЧИТЬ", "РЕШИТЬ",
         "МОЛЧИТ", "ПРОВЕРИТЬ", "RSS")
NOT_FOUND = {}            # ответ VK «группы нет» (ошибка 100)


def env_token(path: Path):
    try:
        for line in open(path, encoding="utf-8"):
            if line.startswith("VK_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return os.getenv("VK_TOKEN")


def vk_groups(names, token, ask=None, pause=0.4):
    """Ключ VK -> сведения группы (NOT_FOUND - группы нет, {"_error": код} -
    VK не ответил по ней) и дошла ли проверка. По одной группе: в пачке VK
    молча пропускает ненайденные, а сменившая адрес отвечает новым - не
    сопоставить. Ключ не годен (5) или квота (29) - проверка VK прерывается."""
    ask = ask or _ask_vk
    out = {}
    if not token:
        return out, False
    for name in sorted(set(names)):
        for _ in range(3):
            data = ask(name, token)
            code = data.get("error", {}).get("error_code")
            if code not in (6, "network"):
                break
            time.sleep(2)
        if data.get("response"):
            out[name] = data["response"][0]
        elif code == 100:
            out[name] = NOT_FOUND
        elif code in (5, 29):
            return {}, False
        else:
            out[name] = {"_error": code}
        time.sleep(pause)
    return out, True


def _ask_vk(name, token):
    query = urllib.parse.urlencode({"group_id": name, "fields": "wall", "access_token": token, "v": "5.131"})
    try:
        with urllib.request.urlopen(f"https://api.vk.ru/method/groups.getById?{query}", timeout=20) as r:
            return json.load(r)
    except Exception:
        return {"error": {"error_code": "network"}}


class Data:
    """Всё, что нужно из базы: источники, города, приглашения, следы постов."""

    def __init__(self, conn, now: datetime):
        self.now = now
        self.names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM folders")}
        self.rows = [dict(r) for r in conn.execute("SELECT * FROM sources ORDER BY id")]
        self.invites = {r["invite_hash"]: dict(r) for r in conn.execute("SELECT * FROM tg_invite_peers")}
        self.place = {}                    # id -> номер в списке города (только включённые, как в боте)
        for fid in {r["folder_id"] for r in self.rows}:
            city = [r for r in self.rows if r["folder_id"] == fid and r["is_active"]]
            self.place.update({r["id"]: i for i, r in enumerate(city, 1)})
        since = (now - timedelta(days=MEMORY_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        # Следы постов за MEMORY_DAYS: в базе, удалённые и отвергнутые на входе
        self.seen = defaultdict(list)      # (город, начало номера поста без регистра) -> времена
        for key, fid, at in [
                *conn.execute("SELECT post_id, folder_id, parsed_at FROM posts WHERE parsed_at >= ?", (since,)),
                *conn.execute("SELECT source_key, folder_id, deleted_at FROM post_deletions WHERE deleted_at >= ?",
                              (since,)),
                *conn.execute("SELECT source_key, folder_id, rejected_at FROM rejected_posts WHERE rejected_at >= ?",
                              (since,))]:
            if key and at:
                self.seen[(fid, key.rsplit("_", 1)[0].lower())].append(str(at)[:19])
        self.titles = defaultdict(list)    # (город, название канала) -> времена: каналы по приглашению
        for fid, title, at in conn.execute("SELECT folder_id, source_name, parsed_at FROM posts "
                                           "WHERE source = 'telegram' AND parsed_at >= ?", (since,)):
            self.titles[(fid, (title or "").lower())].append(str(at)[:19])

    def vk_keys(self):
        return [sources.parse("vk", r["value"]).key for r in self.rows
                if r["type"] == "vk" and not sources.problem("vk", r["value"])]

    def activity(self, r, groups):
        address = sources.parse(r["type"], r["value"])
        fid = r["folder_id"]
        if r["type"] == "telegram":
            if not address.match.startswith("invite:"):
                return self.seen.get((fid, f"tg_{address.key}".lower()), [])
            peer = self.invites.get(address.match[7:]) or {}
            found = list(self.seen.get((fid, f"tg_{peer.get('peer_id')}"), []))
            if peer.get("title"):
                found += self.titles.get((fid, peer["title"].lower()), [])
            return found
        group = groups.get(address.key)
        return self.seen.get((fid, f"vk_-{group['id']}"), []) if group and group.get("id") else []


def verdict(r, data: Data, groups: dict, vk_ok: bool):
    """(действие, причина) или None - всё в порядке."""
    kind, value = r["type"], r["value"]
    if kind == "rss":
        return "RSS", "сбор RSS выключен с 14.08.2026"
    address = sources.parse(kind, value)
    trouble = sources.problem(kind, value)
    if trouble and trouble.startswith("wrong_platform"):
        return "ИСПРАВИТЬ", f"ссылка {trouble.split(':')[1]}, а тип {kind}: удалить и добавить с верным типом"
    if trouble:
        return "ИСПРАВИТЬ", "это не адрес канала или группы"
    if kind == "telegram" and address.match.startswith("invite:"):
        peer = data.invites.get(address.match[7:])
        if peer and peer.get("error"):
            err, when = peer["error"], str(peer.get("failed_at"))[:10]
            if "not part" in err or "Join the group" in err:
                return "ПОДПИСАТЬСЯ", f"аккаунт бота не в канале: вступить по ссылке ({when})"
            if "expired" in err.lower() or "INVITE_HASH" in err:
                return "НОВАЯ ССЫЛКА", f"приглашение истекло, нужна новая ссылка ({when})"
            if "requested" in err.lower():
                return "ЖДАТЬ", "заявка на вступление ждёт одобрения админа канала"
            return "ПРОВЕРИТЬ", f"Telegram: {err[:90]}"
    if kind == "vk" and vk_ok:
        group = groups.get(address.key)
        if group is None or group.get("_error"):
            return "ПРОВЕРИТЬ", f"VK не ответил по группе: {(group or {}).get('_error')}"
        if group is NOT_FOUND:
            return "УДАЛИТЬ", "VK: такой группы нет (адрес сменили или группу удалили)"
        if group.get("deactivated"):
            return "УДАЛИТЬ", f"VK: группа {'удалена' if group['deactivated'] == 'deleted' else 'заблокирована'}"
        if group.get("is_closed"):
            return "ЗАМЕНИТЬ", "VK: закрытая группа, ключ бота её не читает - найти открытую замену или удалить"
        if group.get("wall") == 0:
            # 3 («закрытая») - писать на стену могут только участники, читать
            # её ключ бота может (проверено 17.11.2026 на шести группах)
            return "ЗАМЕНИТЬ", "VK: стена выключена - читать нечего"
        if not r["is_active"]:
            return "ВКЛЮЧИТЬ", f"VK: группа сейчас открыта (выключена: {r.get('disabled_reason') or 'давно'})"
    if not r["is_active"]:
        return "РЕШИТЬ", f"выключен: {r.get('disabled_reason') or 'причина не записана'}"
    if kind == "vk" and not vk_ok:
        return "НЕ ПРОВЕРЕН", ""                     # номер группы не узнали - тишину не по чему мерить
    if r.get("created_at") and (data.now - datetime.fromisoformat(str(r["created_at"])[:19])).days < SILENT_DAYS:
        return None                                  # добавлен недавно: молчать ему ещё рано
    times = data.activity(r, groups)
    if not times:
        return "МОЛЧИТ", f"ни одного поста за {MEMORY_DAYS} дней - жив ли канал?"
    last = max(times)
    days = (data.now - datetime.fromisoformat(last)).days
    if days >= SILENT_DAYS:
        return "МОЛЧИТ", f"последний пост {last[:10]} ({days} дн. назад)"
    return None


def report(data: Data, groups: dict, vk_ok: bool) -> list:
    found = defaultdict(list)
    fine = 0
    for r in data.rows:
        v = verdict(r, data, groups, vk_ok)
        if v is None:
            fine += 1
            continue
        number = f"№{data.place[r['id']]}" if r["id"] in data.place else "выключен"
        found[v[0]].append((data.names.get(r["folder_id"], str(r["folder_id"])), number, r["type"],
                            sources.parse(r["type"], r["value"]).url, v[1], r["id"]))
    unchecked = len(found.pop("НЕ ПРОВЕРЕН", []))
    out = [f"Источников {len(data.rows)}: в порядке {fine}, требуют действия "
           f"{sum(len(v) for k, v in found.items() if k != 'RSS')}"
           + ("" if vk_ok else f" (VK не проверен: ключ или квота; групп VK без проверки {unchecked})")]
    for action in ORDER:
        if found[action]:
            out += ["", f"=== {action}: {len(found[action])}"]
            out += [f"  {city} | {number} | {kind} | {url} | {why} | id={sid}"
                    for city, number, kind, url, why, sid in sorted(found[action])]
    return out


def main() -> int:
    conn = dc._ro(dc.DB_PATH)
    try:
        data = Data(conn, clock.utc_now())
    finally:
        conn.close()
    groups, vk_ok = vk_groups(data.vk_keys(), env_token(dc.ROOT / ".env"))
    print("\n".join(report(data, groups, vk_ok)))
    return 0


if __name__ == "__main__":
    os.chdir(dc.ROOT)
    sys.exit(main())
