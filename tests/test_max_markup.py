"""MAX markup -> HTML for signatures (#28, utils/max_markup.py).

Checked on 07.10: MAX counts `from`/`length` in UTF-16 units and names the
styles strong/emphasized/underline/...; the old code counted Python characters
and knew only "bold"/"italic", so every underline from the admins was lost and
the link of "🟢 Москва 77" was shifted by one character. The real messages
below are from the log ([SIG] raw body) and from MAX's answer to a test
message the bot sent with every tag.
"""
import html
import logging
import random
import sys
import types
from html.parser import HTMLParser

import pytest

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import db  # noqa: E402
from fakes import ADMIN, Admin, FakeBot  # noqa: E402
from max_api import Update  # noqa: E402
from utils.max_markup import markup_to_html  # noqa: E402
from utils.message_text import admin_html  # noqa: E402

JOIN = "https://max.ru/join/QyJ8shxqOD3jqBHq69g55ahURB_KcuV4M4tPbqvzjoc"


def sig(length, text):
    """A signature as the admins make it: the whole line underlined and a link."""
    return text, [{"from": 0, "length": length, "type": "underline"},
                  {"url": JOIN, "from": 0, "length": length, "type": "link"}]


@pytest.mark.parametrize("text, markup", [
    sig(25, "• Тюмень 72. Подписаться!"),
    sig(25, "• Ярославль. Подписаться!"),
    sig(27, "• Калининград. Подписаться!"),
])
def test_real_signatures_keep_the_underline(text, markup):
    assert markup_to_html(text, markup) == f'<a href="{JOIN}"><u>{text}</u></a>'


def test_emoji_counts_two_utf16_units():
    """04.10, Москва 77: the link is 0-2 (the emoji) and 2-26 (the rest)."""
    text = "🟢 Москва 77. Подписаться!"
    markup = [{"from": 0, "length": 2, "type": "underline"}, {"url": JOIN, "from": 0, "length": 2, "type": "link"},
              {"from": 2, "length": 24, "type": "underline"}, {"url": JOIN, "from": 2, "length": 24, "type": "link"}]
    assert markup_to_html(text, markup) == (f'<a href="{JOIN}"><u>🟢</u></a>'
                                            f'<a href="{JOIN}"><u> Москва 77. Подписаться!</u></a>')


def test_maxs_answer_turns_back_into_the_html_that_was_sent():
    """07.10: the bot sent every tag; MAX answered with this text and markup.
    (The blockquote did not come back in the markup, so it stays plain.)"""
    text = ("🟢 жирный курсив подчёркнутый зачёркнутый код выделение ссылка жирный курсив\n"
            "Заголовок\nЦитата\nЭкранировано: 5 < 7 & 3 > 1")
    markup = [{"from": 3, "length": 6, "type": "strong"}, {"from": 10, "length": 6, "type": "emphasized"},
              {"from": 17, "length": 12, "type": "underline"}, {"from": 30, "length": 11, "type": "strikethrough"},
              {"from": 42, "length": 3, "type": "monospaced"}, {"from": 46, "length": 9, "type": "highlighted"},
              {"url": "https://max.ru", "from": 56, "length": 6, "type": "link"},
              {"from": 63, "length": 13, "type": "emphasized"}, {"from": 63, "length": 13, "type": "strong"},
              {"from": 77, "length": 9, "type": "heading"}]
    assert markup_to_html(text, markup) == (
        "🟢 <b>жирный</b> <i>курсив</i> <u>подчёркнутый</u> <s>зачёркнутый</s> <code>код</code> "
        "<mark>выделение</mark> <a href=\"https://max.ru\">ссылка</a> <b><i>жирный курсив</i></b>\n"
        "<h1>Заголовок</h1>\nЦитата\nЭкранировано: 5 &lt; 7 &amp; 3 &gt; 1")


def test_text_and_url_are_escaped():
    text = 'Скидки "до" <b>50%</b> & больше'
    url = 'https://e.com/?q="1"&a=<b>'
    assert markup_to_html(text, [{"type": "link", "url": url, "from": 0, "length": 6}]) == (
        '<a href="https://e.com/?q=&quot;1&quot;&amp;a=&lt;b&gt;">Скидки</a>'
        ' "до" &lt;b&gt;50%&lt;/b&gt; &amp; больше')


def test_no_markup_is_escaped_text():
    assert markup_to_html("a<b>c & d", None) == "a&lt;b&gt;c &amp; d"
    assert markup_to_html("", [{"type": "strong", "from": 0, "length": 3}]) == ""


def test_crossing_ranges_are_closed_and_reopened():
    markup = [{"type": "strong", "from": 0, "length": 4}, {"type": "emphasized", "from": 2, "length": 4}]
    assert markup_to_html("abcdef", markup) == "<b>ab<i>cd</i></b><i>ef</i>"


def test_longer_range_starting_together_is_the_outer_one():
    markup = [{"type": "strong", "from": 0, "length": 3}, {"type": "emphasized", "from": 0, "length": 6}]
    assert markup_to_html("abcdef", markup) == "<i><b>abc</b>def</i>"      # not <b><i>abc</i></b><i>def</i>


def test_the_same_style_twice_is_applied_once():
    markup = [{"type": "underline", "from": 0, "length": 3}, {"type": "underline", "from": 0, "length": 3}]
    assert markup_to_html("abc", markup) == "<u>abc</u>"


def test_link_is_outside_the_styles_of_the_same_range():
    markup = [{"type": "strong", "from": 0, "length": 3}, {"type": "link", "url": "https://a.ru", "from": 0, "length": 3}]
    assert markup_to_html("abc", markup) == '<a href="https://a.ru"><b>abc</b></a>'


def test_unknown_type_keeps_the_text_and_is_logged(caplog):
    with caplog.at_level(logging.WARNING):
        assert markup_to_html("abc", [{"type": "sparkle", "from": 0, "length": 3}]) == "abc"
    assert "[MARKUP] unknown type='sparkle'" in caplog.text


def test_mention_link_without_url_and_bad_ranges():
    markup = [{"type": "user_mention", "user_id": 42, "from": 0, "length": 4},
              {"type": "link", "from": 5, "length": 3},                      # no url: plain text
              {"type": "strong", "from": 5, "length": 0},                    # empty
              {"type": "emphasized", "from": 7, "length": 50}]               # past the end: cut
    assert markup_to_html("Иван тут ok", markup) == '<a href="max://user/42">Иван</a> ту<i>т ok</i>'


def test_emoji_in_the_middle_does_not_shift_later_ranges():
    text = "Мы 👍🏻 в MAX"           # 👍 and the skin tone are 2 units each: "MAX" starts at 10, not 8
    assert markup_to_html(text, [{"type": "strong", "from": 10, "length": 3}]) == "Мы 👍🏻 в <b>MAX</b>"


class _Nesting(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.text, self.ok = [], [], True

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)

    def handle_endtag(self, tag):
        self.ok = self.ok and bool(self.stack) and self.stack.pop() == tag

    def handle_data(self, data):
        self.text.append(data)


def test_any_markup_gives_well_nested_html_with_the_same_text():
    rng = random.Random(28)
    alphabet = "аб <&>\"x🟢👍🏻\n"
    kinds = ["strong", "emphasized", "underline", "strikethrough", "monospaced", "highlighted", "heading", "link"]
    for _ in range(500):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 25)))
        units = len(text.encode("utf-16-le")) // 2
        markup = []
        for _ in range(rng.randint(0, 6)):
            start = rng.randint(0, units + 2)
            item = {"type": rng.choice(kinds), "from": start, "length": rng.randint(0, units + 2)}
            if item["type"] == "link":
                item["url"] = "https://a.ru/?x=<1>&y=\"2\""
            markup.append(item)
        out = markup_to_html(text, markup)
        parser = _Nesting()
        parser.feed(out)
        parser.close()
        assert parser.ok and not parser.stack, (text, markup, out)
        assert "".join(parser.text) == text, (text, markup, out)
        assert html.unescape(out).count("<") >= text.count("<")


# --- the two places where an admin types a signature --------------------------------

def test_admin_html_reads_markup_from_the_update():
    def update(text, markup):
        return Update.parse({"update_type": "message_created", "message": {"body": {"text": text, "markup": markup}}})
    assert admin_html(update("abc", [{"type": "underline", "from": 0, "length": 3}])) == "<u>abc</u>"
    padded = update("  abc \n", [{"type": "underline", "from": 2, "length": 3}])
    assert admin_html(padded) == "<u>abc</u>"     # stripped, the range kept on "abc"


@pytest.fixture
def admin():
    return Admin(FakeBot(), build=main._build_dispatcher)


def test_channel_signature_keeps_the_admins_formatting(admin):
    text, markup = sig(25, "• Тюмень 72. Подписаться!")
    channel = db.add_publish_channel(1, "-100500", "Тюмень 72")
    admin.press(f"ch_sig_{channel}")
    admin.say(text, markup=markup)
    expected = f'<a href="{JOIN}"><u>{text}</u></a>'
    assert db.get_publish_channel(channel)["signature"] == expected
    shown = admin.bot.calls[-1][2]                     # the channel's screen, the result on top (07.11)
    assert shown.startswith("✅ Подпись сохранена.") and shown.endswith(f"📝 Подпись:\n{expected}")   # whole


def test_post_signature_keeps_links_and_formatting(admin):
    from handlers.post_edit import PostEditStates
    from state import set_state, user_custom_signature
    set_state(ADMIN, PostEditStates.waiting_signature)
    admin.say("Читайте нас", markup=[{"type": "link", "url": "https://max.ru/x", "from": 0, "length": 7},
                                     {"type": "strong", "from": 8, "length": 3}])
    assert user_custom_signature[ADMIN] == '<a href="https://max.ru/x">Читайте</a> <b>нас</b>'
    assert "📝 Читайте нас" in admin.bot.calls[-1][2]          # the preview is plain text
