"""The text of a MAX message: plain or HTML, and its limit.

Plain or HTML is a type, not a flag (#21): a `str` is sent as plain text, a
`Markup` with format="html". Markup comes from markupsafe (as in Jinja and
Flask): `Markup("<b>{}</b>").format(name)` escapes `name`, `Markup + str`
escapes the str. So a city name, an admin's text or an error message can
never turn into markup by mistake (the class of bugs behind #91), and an HTML
screen cannot lose its tags by mistake either: a plain text with tags in it is
logged ([MAX_TEXT]) and refused by the tests.

Checked against MAX on 07.10 (#91): `text` is measured in UTF-16 units of the
string MAX receives, tags and entities included ("🟢" is 2, "&amp;" is 5), at
most 4000, for sending and editing alike; a caption is the same field.
Post texts are fitted before they get here (utils/message_text.render).
"""
import logging
import re

from markupsafe import Markup, escape

log = logging.getLogger("max_api")

MAX_TEXT_LIMIT = 4000

# Tags MAX understands in format="html"; in a plain text they would be shown as is.
HTML_TAG = re.compile(r"</?(?:b|i|u|s|code|pre|a|blockquote|h1|mark|strong|em)(?:\s[^>]*)?>")
ANY_TAG = re.compile(r"<[^>]*>")

__all__ = ["Markup", "escape", "MAX_TEXT_LIMIT", "HTML_TAG", "fit_text", "text_format", "utf16_len"]


def text_format(text) -> str | None:
    """MAX's `format` for this text: "html" for Markup, none for plain text."""
    if isinstance(text, Markup):
        return "html"
    if HTML_TAG.search(text):
        log.warning(f"[MAX_TEXT] HTML tags in a plain text, shown as is (build it as Markup): {text[:80]!r}")
    return None


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def fit_text(text):
    """Last line of defence: an over-long text here is a bug in the caller. It
    is logged and cut by UTF-16 units (MAX's unit), not by Python characters,
    which let texts with emoji through the old check and MAX refused them.
    An over-long Markup becomes plain text first: cutting HTML could split a
    tag, and the cut is measured on the text that is really sent."""
    if len(text) * 2 <= MAX_TEXT_LIMIT or utf16_len(text) <= MAX_TEXT_LIMIT:
        return text
    log.error(f"[MAX] text over {MAX_TEXT_LIMIT} UTF-16 units ({utf16_len(text)}), "
              f"cut; the caller should fit it: {text[:60]!r}")
    if isinstance(text, Markup):
        text = Markup(ANY_TAG.sub("", text)).unescape()     # keeps line breaks, unlike striptags()
        if utf16_len(text) <= MAX_TEXT_LIMIT:
            return text
    units = 0
    for i, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > MAX_TEXT_LIMIT:
            return text[:i]
    return text
