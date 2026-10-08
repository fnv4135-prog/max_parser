"""
utils/max_markup.py - MAX message markup -> HTML (#28).

An admin formats text in the MAX editor; MAX delivers plain `text` plus a
`markup` list: {"type", "from", "length"[, "url" | "user_id"]}. The bot sends
messages with format="html", so a signature typed in MAX is turned into HTML
here.

Checked on 07.10 against real data (#28):
- `from`/`length` count UTF-16 code units, not Python characters: in
  "🟢 Москва 77" MAX put the link on 0-2 (the emoji is 2 units).
- type names are strong, emphasized, underline, strikethrough, monospaced,
  highlighted, heading, link, user_mention (quote/blockquote per the docs).
  The old code waited for "bold"/"italic", which MAX never sends.
- shown in MAX (iPhone): all of them except `highlighted` and two styles on
  the same range; we still convert them - the admin chose them.

Text and URLs are escaped; tags are always properly nested (a range that
crosses another one is closed and reopened). An unknown type keeps its text
and is logged, so a new MAX style is seen instead of silently lost.
"""
import bisect
import html
import logging

from markupsafe import Markup

log = logging.getLogger(__name__)

# type -> (opening tag, closing tag). Order of this dict = nesting order for
# ranges that start and end together: blocks outermost, then the link (one
# <a> even when styles inside it change), then styles.
_TAGS = {
    "blockquote": ("<blockquote>", "</blockquote>"),
    "quote": ("<blockquote>", "</blockquote>"),
    "heading": ("<h1>", "</h1>"),
    "link": None,           # <a href="..."> built from the element
    "user_mention": None,   # <a href="max://user/ID">
    "strong": ("<b>", "</b>"),
    "emphasized": ("<i>", "</i>"),
    "underline": ("<u>", "</u>"),
    "strikethrough": ("<s>", "</s>"),
    "monospaced": ("<code>", "</code>"),
    "highlighted": ("<mark>", "</mark>"),
}
_RANK = {name: i for i, name in enumerate(_TAGS)}


def _utf16_starts(text: str) -> list[int]:
    """UTF-16 offset where each Python character starts, plus the total."""
    starts, unit = [], 0
    for ch in text:
        starts.append(unit)
        unit += 2 if ord(ch) > 0xFFFF else 1
    starts.append(unit)
    return starts


def _py_index(starts: list[int], unit: int) -> int:
    """First character that starts at or after this UTF-16 offset (starts is
    sorted: a binary search, so long texts with many ranges stay fast)."""
    return min(bisect.bisect_left(starts, unit), len(starts) - 1)


def _tags_for(element: dict) -> tuple[str, str] | None:
    kind = element.get("type")
    if kind == "link":
        url = element.get("url")
        return (f'<a href="{html.escape(url, quote=True)}">', "</a>") if url else None
    if kind == "user_mention":
        user_id = element.get("user_id")
        return (f'<a href="max://user/{int(user_id)}">', "</a>") if user_id else None
    return _TAGS.get(kind)


def markup_to_html(text: str, markup: list | None) -> Markup:
    """HTML for MAX format="html" from MAX's plain text and markup list."""
    text = text or ""
    starts = _utf16_starts(text)
    spans, seen = [], set()
    for element in markup or []:
        kind = element.get("type")
        if kind not in _TAGS:
            log.warning(f"[MARKUP] unknown type={kind!r}, text kept without it")
            continue
        tags = _tags_for(element)
        if tags is None:
            continue
        begin = _py_index(starts, int(element.get("from", 0)))
        end = _py_index(starts, int(element.get("from", 0)) + int(element.get("length", 0)))
        key = (begin, end, tags)
        if begin >= end or key in seen:
            continue
        seen.add(key)
        spans.append((begin, end, _RANK[kind], tags))

    # Outer ranges first: earlier start, then longer, then the nesting order.
    spans.sort(key=lambda s: (s[0], -s[1], s[2]))
    bounds = sorted({0, len(text)} | {s[0] for s in spans} | {s[1] for s in spans})
    out, stack, pending = [], [], list(spans)
    for pos, nxt in zip(bounds, bounds[1:] + [None]):
        # Close every range that ends here; ranges opened inside it but still
        # going on are closed too and reopened, so tags never cross.
        ending = [i for i, s in enumerate(stack) if s[1] == pos]
        if ending:
            closed = stack[ending[0]:]
            del stack[ending[0]:]
            out.extend(s[3][1] for s in reversed(closed))
            for s in closed:
                if s[1] > pos:
                    stack.append(s)
                    out.append(s[3][0])
        while pending and pending[0][0] == pos:
            s = pending.pop(0)
            stack.append(s)
            out.append(s[3][0])
        if nxt is not None:
            out.append(html.escape(text[pos:nxt], quote=False))
    return Markup("".join(out))      # every piece of text and every URL above is escaped
