"""Renders every stored post and plan slot the way the bot sends them now
(utils/message_text.py) and compares with the old way. Read-only.

Run from the bot folder, before restarting on new code (#91, #92):
    cd /root/bots/max_parser && venv/bin/python scripts/render_check.py

Prints how many texts change and why (escaping, cutting), the largest message
size, and examples. Any error or a message over the limit is a stop sign.
"""
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils.message_text import LIMIT, render, size  # noqa: E402

OLD_LIMIT = 4000


def old_way(text: str, signature: str | None) -> str:
    """utils/post_sender.send_post before #91/#92: no escaping, cut by Python characters."""
    sig_part = f"\n\n{signature}" if signature else ""
    text = text[: OLD_LIMIT - len(sig_part)]
    return (text + sig_part)[:OLD_LIMIT]


def main() -> int:
    conn = sqlite3.connect("file:data/news.db?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    signature = max((r[0] for r in conn.execute(
        "SELECT signature FROM publish_channels WHERE signature IS NOT NULL")), key=len, default=None)
    # Before the first start on new code the column does not exist yet: no markup anywhere.
    has_markup = "text_markup" in {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
    markup_col = "text_markup" if has_markup else "NULL AS text_markup"
    rows = [("post", r["id"], r["text"], r["text_markup"]) for r in conn.execute(
        f"SELECT id, text, {markup_col} FROM posts WHERE text IS NOT NULL AND text != ''")]
    rows += [("slot", r["id"], r["text"], r["text_markup"]) for r in conn.execute(
        f"SELECT id, text, {markup_col} FROM scheduled_posts "
        "WHERE status='pending' AND text IS NOT NULL AND text != ''")]
    pending_ads = conn.execute("SELECT COUNT(*) FROM scheduled_posts WHERE is_ad=1 AND status='pending'").fetchone()[0]

    # Entities MAX used to decode itself; escaped now, they would show as typed (&#8212;, &laquo;).
    entity = re.compile(r"&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);")
    with_entities = [(kind, rid) for kind, rid, text, _ in rows if entity.search(text)]
    print(f"texts with HTML entities (would now show literally): {len(with_entities)} {with_entities[:10]}")

    same = escaped = cut = errors = over = old_over = 0
    biggest = 0
    examples = []
    for kind, rid, text, markup in rows:
        try:
            new = render(text, markup, after=f"\n\n{signature}" if signature else "")
        except Exception as e:                       # noqa: BLE001 - every failure is reported
            errors += 1
            examples.append(f"ERROR {kind} {rid}: {type(e).__name__}: {e}")
            continue
        old = old_way(text, signature)
        whole = render(text, markup, after=f"\n\n{signature}" if signature else "", limit=10 ** 9)
        biggest = max(biggest, size(new))
        over += size(new) > LIMIT
        old_over += size(old) > LIMIT
        if new == old:
            same += 1
        elif new != whole:
            cut += 1
            if len(examples) < 12:
                examples.append(f"cut {kind} {rid}: {len(text)} chars, old size {size(old)}, new size {size(new)}")
        else:
            escaped += 1
            if len(examples) < 12:
                where = next((i for i, (a, b) in enumerate(zip(old, new)) if a != b), 0)
                examples.append(f"escaped {kind} {rid}: old {old[max(0, where - 20):where + 25]!r} "
                                f"new {new[max(0, where - 20):where + 40]!r}")

    print(f"rows={len(rows)} same={same} escaped={escaped} cut={cut} errors={errors}")
    print(f"over the limit: old way={old_over} (refused by MAX), new way={over}; biggest new={biggest}")
    print(f"pending ads (stored as HTML before #92, must be 0): {pending_ads}")
    print(f"longest signature used: {size(signature or '')} units")
    for line in examples:
        print("  " + line)
    return 1 if errors or over or pending_ads or with_entities else 0


if __name__ == "__main__":
    sys.exit(main())
