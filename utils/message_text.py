"""
utils/message_text.py - the text of a post as a MAX message (#91, #92).

A post is stored as plain text plus, when an admin formatted it, MAX's markup
list (posts.text_markup / scheduled_posts.text_markup, JSON). HTML is made only
here, at the moment a message is sent or shown:

    render(text, markup, before="header", after="\\n\\n" + signature)

- plain text is always escaped, so "a<b>c" or "дети & взрослые" arrive as
  written (#91); the admin's formatting is applied from the markup (#92);
- the result always fits MAX: checked on 07.10, MAX measures `text` in UTF-16
  units of the string it receives, tags and entities included ("🟢" is 2,
  "&amp;" is 5), at most 4000, for sending and editing alike;
- a long text is cut as plain text and the HTML is built again, so a tag is
  never cut in half; the cut ends with "…".

`before` and `after` (a screen header, a signature) are never cut: a Markup
is kept as HTML, a plain str is escaped. The result is a Markup, so the client
sends it as HTML (max_api/text.py).
"""
import json
import logging

from max_api import Markup, Update, escape
from max_api.text import HTML_TAG
from utils.max_markup import markup_to_html

log = logging.getLogger(__name__)

LIMIT = 4000          # MAX: UTF-16 units of `text`, HTML included (07.10)
SIGNATURE_LIMIT = 1000   # a signature's HTML; leaves the post at least 3000 units
ELLIPSIS = "…"


def size(s: str) -> int:
    """Length as MAX counts it: UTF-16 code units."""
    return len(s.encode("utf-16-le")) // 2


def load_markup(raw) -> list | None:
    """Markup from a database column (JSON) or as is; broken JSON -> None."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, list):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        log.warning(f"[MARKUP] stored markup is not JSON, text sent without it: {str(raw)[:80]!r}")
        return None
    return value if isinstance(value, list) and value else None


def dump_markup(markup: list | None) -> str | None:
    """Markup for a database column: None when there is nothing to keep."""
    return json.dumps(markup, ensure_ascii=False) if markup else None


def strip_with_markup(text: str, markup: list | None) -> tuple[str, list | None]:
    """text.strip() that keeps the markup on the same letters.

    Handlers strip what the admin typed; MAX counts `from` from the start of
    the unstripped text, so leading spaces would shift every range."""
    text = text or ""
    lead = len(text) - len(text.lstrip())
    stripped = text.strip()
    if not markup:
        return stripped, None
    shift = lead                   # whitespace is never outside the BMP: 1 char = 1 UTF-16 unit
    end = size(stripped)
    kept = []
    for element in markup:
        start = int(element.get("from", 0)) - shift
        stop = start + int(element.get("length", 0))
        start, stop = max(start, 0), min(stop, end)
        if stop > start:
            kept.append({**element, "from": start, "length": stop - start})
    return stripped, kept or None


def signature_too_long(signature: str) -> str | None:
    """Why a signature cannot be saved, or None. Its HTML (links included) is
    sent whole with every post, so it must leave room for the post itself."""
    if size(signature) <= SIGNATURE_LIMIT:
        return None
    return (f"❌ Подпись слишком длинная: {size(signature)} знаков вместе со ссылками, "
            f"можно до {SIGNATURE_LIMIT}. Сократите её и отправьте ещё раз:")


def admin_text(update: Update) -> tuple[str, list | None]:
    """What the admin typed: stripped plain text and its MAX markup."""
    return strip_with_markup(update.text, update.markup)


def signature_after(signature: str | None) -> Markup:
    """A stored signature as the end of a post. Signatures are stored as HTML
    made by markup_to_html (#28), so they are taken as Markup, not escaped."""
    return Markup("\n\n") + Markup(signature) if signature else Markup("")


def signature_preview(signature: str, length: int = 50) -> str:
    """The start of a stored signature as plain text, for a one-line menu:
    cutting the HTML itself could split a tag."""
    plain = Markup(signature).striptags()
    return plain[:length] + ("..." if len(plain) > length else "")


def admin_html(update: Update) -> Markup:
    """What the admin typed as HTML with their formatting (signatures, #28):
    MAX's offsets in UTF-16, every MAX type, text and links escaped."""
    return markup_to_html(*admin_text(update))


def render(text: str | None, markup=None, *, before: str | Markup = "", after: str | Markup = "",
           limit: int = LIMIT, max_visible: int | None = None) -> Markup:
    """HTML for a MAX message: before + text (escaped, formatted, cut) + after.

    max_visible caps how much of the text a screen shows (previews); the
    whole result never exceeds `limit` UTF-16 units."""
    text = text or ""
    for part in (before, after):
        if not isinstance(part, Markup) and HTML_TAG.search(part):
            log.warning(f"[MAX_TEXT] HTML tags in a plain header or footer, escaped (build it as Markup): {part[:80]!r}")
    before, after = escape(before), escape(after)
    markup = load_markup(markup)
    room = limit - size(before) - size(after)
    if room < 0:
        raise ValueError(f"header and footer alone exceed the limit ({limit})")

    def build(chars: int) -> Markup:
        body = markup_to_html(text[:chars], markup)
        return body + ELLIPSIS if chars < len(text) else body

    cap = len(text) if max_visible is None else min(len(text), max_visible)
    if size(build(cap)) <= room:
        cut = cap
    else:
        # Longest prefix that fits. The HTML of a longer prefix is never
        # shorter, so a binary search finds it.
        low, high = 0, cap
        while low < high:
            mid = (low + high + 1) // 2
            if size(build(mid)) <= room:
                low = mid
            else:
                high = mid - 1
        cut = low
    if cut < len(text):
        # End on a word boundary when one is near, not in the middle of a word.
        space = max(text.rfind(" ", 0, cut), text.rfind("\n", 0, cut))
        if space > 0 and cut - space <= 50 and not text[cut].isspace():
            cut = space
        while cut > 0 and text[cut - 1].isspace():
            cut -= 1
    body = build(cut)
    if size(body) > room:          # not even "…" fits: the header and footer only
        body = Markup("")
    return before + body + after
