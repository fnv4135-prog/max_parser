"""A post's text as a MAX message (#91, #92, utils/message_text.py).

Checked on 07.10 against MAX itself: `text` is measured in UTF-16 units of the
string MAX receives, tags and entities included ("🟢" is 2, "&amp;" is 5),
at most 4000, for sending and editing alike; a message over the limit is
refused with 400 and the post is not published. Plain text sent with
format="html" was not escaped: "a<b>c" came out as "ac" with the rest in bold.
"""
import json
import logging
import random
import types
from html.parser import HTMLParser

import pytest

from max_api import MAX_TEXT_LIMIT, Markup, Update, fit_text
from utils.message_text import (
    ELLIPSIS, LIMIT, admin_text, dump_markup, load_markup, render, signature_after, size, strip_with_markup,
)

BOLD_MAX = [{"type": "strong", "from": 5, "length": 3}]   # "MAX" in "Мы в MAX"


class _Html(HTMLParser):
    """Checks nesting and gives the visible text back."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.text, self.ok = [], [], True

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)

    def handle_endtag(self, tag):
        self.ok = self.ok and bool(self.stack) and self.stack.pop() == tag

    def handle_data(self, data):
        self.text.append(data)


def visible(out: str) -> tuple[bool, str]:
    parser = _Html()
    parser.feed(out)
    parser.close()
    return parser.ok and not parser.stack, "".join(parser.text)


# --- what MAX measures -----------------------------------------------------------------

def test_size_is_utf16_units_of_the_sent_string():
    assert size("я" * 4000) == 4000
    assert size("🟢") == 2                               # MAX: 🟢*2100 + a*1000 = 5200
    assert size("&amp;") == 5                            # MAX: &amp;*900 = 4500
    assert LIMIT == MAX_TEXT_LIMIT == 4000


# --- escaping and formatting ------------------------------------------------------------

def test_plain_text_is_escaped():
    assert render("a<b>c, дети & взрослые, 3 > 2") == "a&lt;b&gt;c, дети &amp; взрослые, 3 &gt; 2"


def test_admins_formatting_is_applied():
    assert render("Мы в MAX", BOLD_MAX) == "Мы в <b>MAX</b>"


def test_markup_from_the_database_column():
    assert render("Мы в MAX", json.dumps(BOLD_MAX)) == "Мы в <b>MAX</b>"


def test_before_and_after_are_kept_as_html():
    out = render("x < y", before=Markup("<b>Город</b>\n\n"),
                 after=signature_after('<a href="https://max.ru/join/a">Подпись</a>'))
    assert isinstance(out, Markup)
    assert out == '<b>Город</b>\n\nx &lt; y\n\n<a href="https://max.ru/join/a">Подпись</a>'


def test_a_plain_header_is_text_not_markup(caplog):
    """A city named "A<1>" stays "A<1>": a header is HTML only if built as Markup."""
    assert render("x", before="A<1> & Co\n") == "A&lt;1&gt; &amp; Co\nx"
    assert render("x", before=Markup("<b>{}</b>\n").format("A<b>")) == "<b>A&lt;b&gt;</b>\nx"
    assert not caplog.records
    render("x", before="<b>Город</b>\n")                     # the tags meant as HTML: a bug, logged
    assert "[MAX_TEXT]" in caplog.text
    caplog.clear()                                           # provoked on purpose (conftest)


def test_signature_after_is_empty_without_a_signature():
    assert signature_after(None) == "" and signature_after("") == ""
    assert signature_after("<u>ВН</u>") == Markup("\n\n<u>ВН</u>")


# --- the limit --------------------------------------------------------------------------

def test_text_exactly_at_the_limit_is_not_cut():
    text = "я" * LIMIT
    assert render(text) == text


def test_long_text_is_cut_and_the_signature_kept_whole():
    signature = '<a href="https://max.ru/join/X89bifNBp_ETHEMwf0OA_NdmEjveY-gyMLSQ1GqrPfw"><u>ВН. Подписаться!</u></a>'
    out = render("слово " * 1000, after=signature_after(signature))
    assert size(out) <= LIMIT
    assert out.endswith(ELLIPSIS + "\n\n" + signature)
    assert not out[: -len(signature) - 3].endswith(" ")          # no space before the "…"


@pytest.mark.parametrize("text", [
    "🟢" * 3000,                     # 6000 units: the old check counted 3000 and MAX refused it
    "&" * 3000,                      # 15000 units once escaped
    "<" * 1000 + "я" * 3000,
])
def test_texts_that_grow_when_sent_still_fit(text):
    out = render(text, after="\n\nПодпись")
    assert size(out) <= LIMIT
    ok, seen = visible(out)
    assert ok and seen.endswith(ELLIPSIS + "\n\nПодпись")
    assert text.startswith(seen[: -len(ELLIPSIS + "\n\nПодпись")])


def test_formatting_near_the_cut_never_breaks_a_tag():
    text = "слово " * 900
    markup = [{"type": "strong", "from": i, "length": 5} for i in range(0, 5400, 6)]   # every word bold
    out = render(text, markup, after="\n\nПодпись")
    assert size(out) <= LIMIT
    ok, seen = visible(out)
    assert ok
    assert seen.endswith(ELLIPSIS + "\n\nПодпись")


def test_cut_ends_on_a_word_when_one_is_near():
    assert render("один два три четыре", max_visible=10) == "один два" + ELLIPSIS     # not "один два т…"
    assert render("один два три четыре", max_visible=12) == "один два три" + ELLIPSIS


def test_no_spaces_before_the_cut_mark():
    assert render("один   два", max_visible=5) == "один" + ELLIPSIS
    assert render("один\n\nдва", max_visible=6) == "один" + ELLIPSIS


def test_cut_also_ends_at_a_line_break():
    assert render("первая строка\nвтораястрокабезпробелов", max_visible=20) == "первая строка" + ELLIPSIS


def test_long_text_with_many_ranges_is_fast():
    import time
    text = "слово " * 700
    markup = [{"type": "strong", "from": i, "length": 5} for i in range(0, 4200, 6)]
    started = time.monotonic()
    out = render(text, markup, after="\n\nПодпись")
    assert size(out) <= LIMIT
    assert time.monotonic() - started < 0.5                 # ~1 s with a linear index lookup


def test_signature_limit():
    from utils.message_text import SIGNATURE_LIMIT, signature_too_long
    assert signature_too_long("я" * SIGNATURE_LIMIT) is None
    assert "можно до 1000" in signature_too_long("я" * (SIGNATURE_LIMIT + 1))


def test_nothing_of_the_text_fits_gives_header_and_footer_only():
    assert render("текст", before="я" * 3000, after="я" * 1000) == "я" * 4000


def test_preview_shows_at_most_max_visible_characters():
    out = render("я" * 2000, max_visible=800)
    assert out == "я" * 800 + ELLIPSIS
    assert render("короткий", max_visible=800) == "короткий"


def test_header_and_footer_over_the_limit_is_a_bug_not_a_silent_cut():
    with pytest.raises(ValueError):
        render("x", before="я" * 3000, after="я" * 1001)


def test_any_text_and_markup_fit_and_stay_well_formed():
    rng = random.Random(92)
    alphabet = "аб <&>\"x🟢👍🏻\n"
    kinds = ["strong", "emphasized", "underline", "strikethrough", "monospaced", "link"]
    for _ in range(300):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 900)))
        units = size(text)
        markup = []
        for _ in range(rng.randint(0, 8)):
            item = {"type": rng.choice(kinds), "from": rng.randint(0, units), "length": rng.randint(0, units)}
            if item["type"] == "link":
                item["url"] = "https://a.ru/?x=<1>&y=\"2\""
            markup.append(item)
        limit = rng.randint(40, 1500)
        after = signature_after(rng.choice(["", "Подпись", '<a href="https://max.ru">🟢 Подпись</a>']))
        out = render(text, markup, after=after, limit=limit, max_visible=rng.choice([None, 300]))
        assert size(out) <= limit, (text, markup, limit)
        ok, seen = visible(out)
        assert ok, out
        tail = visible(after)[1]
        assert seen.endswith(tail)
        body = seen[: len(seen) - len(tail)]
        if body.endswith(ELLIPSIS):                          # no "…" in the alphabet: it is the cut mark
            body = body[:-1]
        assert text.startswith(body), (text, out)


# --- markup storage and what the admin typed --------------------------------------------

def test_markup_column_round_trip():
    assert dump_markup(None) is None and dump_markup([]) is None
    assert load_markup(dump_markup(BOLD_MAX)) == BOLD_MAX
    assert load_markup(None) is None and load_markup("") is None and load_markup("[]") is None


def test_broken_markup_column_sends_the_text_without_it(caplog):
    with caplog.at_level(logging.WARNING):
        assert render("Мы в MAX", "{oops") == "Мы в MAX"
    assert "[MARKUP] stored markup is not JSON" in caplog.text


def test_strip_keeps_formatting_on_the_same_letters():
    """Handlers strip what the admin typed; MAX counted from the unstripped start."""
    text, markup = strip_with_markup("  \n🟢 Мы в MAX  \n", [{"type": "strong", "from": 11, "length": 3},
                                                             {"type": "underline", "from": 0, "length": 3}])
    assert text == "🟢 Мы в MAX"
    assert render(text, markup) == "🟢 Мы в <b>MAX</b>"          # underline was only on the spaces: dropped


def test_strip_without_markup_and_blank_text():
    assert strip_with_markup("  x  ", None) == ("x", None)
    assert strip_with_markup("   ", [{"type": "strong", "from": 0, "length": 3}]) == ("", None)


def test_admin_text_reads_the_update():
    update = Update.parse({"update_type": "message_created", "message": {"body": {
        "text": " Мы в MAX", "markup": [{"type": "strong", "from": 4, "length": 1}]}}})
    assert admin_text(update) == ("Мы в MAX", [{"type": "strong", "from": 3, "length": 1}])
    assert admin_text(Update.parse({})) == ("", None)


# --- the last line of defence in the MAX client -----------------------------------------

def test_client_cuts_by_utf16_and_logs_the_callers_bug(caplog):
    with caplog.at_level(logging.ERROR):
        out = fit_text("🟢" * 2100)
    assert out == "🟢" * 2000 and size(out) == 4000
    assert "[MAX] text over 4000 UTF-16 units (4200)" in caplog.text


def test_every_send_and_edit_goes_through_the_guard():
    """The real MaxBot methods (the fakes in other tests replace them)."""
    import asyncio
    from max_api import MaxBot
    bodies = []

    async def request(self, method, path, params=None, json_body=None, timeout=None):
        bodies.append(json_body["text"])
        return {"message": {"body": {"mid": "m"}}}

    bot = MaxBot("token")
    bot._http.request = types.MethodType(request, bot._http)
    long_text = "🟢" * 2100
    asyncio.run(bot.send_message(chat_id=1, text=long_text))
    asyncio.run(bot.send_message_to_user(user_id=1, text=long_text))
    asyncio.run(bot.edit_message("m", long_text))
    assert [size(b) for b in bodies] == [4000, 4000, 4000]


def test_client_leaves_fitting_text_alone(caplog):
    with caplog.at_level(logging.ERROR):
        assert fit_text("я" * 4000) == "я" * 4000
    assert caplog.text == ""
