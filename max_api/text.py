"""The text of a MAX message: its limit.

Checked against MAX on 07.10 (#91): `text` is measured in UTF-16 units of the
string MAX receives, tags and entities included ("🟢" is 2, "&amp;" is 5), at
most 4000, for sending and editing alike; a caption is the same field.
Post texts are fitted before they get here (utils/message_text.render).
"""
import logging

log = logging.getLogger("max_api")

MAX_TEXT_LIMIT = 4000


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def fit_text(text: str) -> str:
    """Last line of defence: an over-long text here is a bug in the caller. It
    is logged and cut by UTF-16 units (MAX's unit), not by Python characters,
    which let texts with emoji through the old check and MAX refused them."""
    if len(text) * 2 <= MAX_TEXT_LIMIT or utf16_len(text) <= MAX_TEXT_LIMIT:
        return text
    units, cut = 0, 0
    for i, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > MAX_TEXT_LIMIT:
            cut = i
            break
    log.error(f"[MAX] text over {MAX_TEXT_LIMIT} UTF-16 units ({utf16_len(text)}), "
              f"cut; the caller should fit it: {text[:60]!r}")
    return text[:cut]
