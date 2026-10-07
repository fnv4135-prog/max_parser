"""Opening a post from the list never leaves an empty screen (#89).

06.10 15:36: the admin opened a post from /posts; the bot had already removed
the list, then MAX refused the preview with "[400] proto.payload: Failed to
upload image" (a photo sent by link that MAX could not download). The
exception went up the handler and nothing was left on the screen. The plan and
urgent screens already showed the post without media in this case.
"""
import logging
import sys
import types

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
from database import db  # noqa: E402
from fakes import CHAT, Admin, FakeBot  # noqa: E402
from max_api import MaxAPIError  # noqa: E402


class MaxRefusingImages(FakeBot):
    """MAX that cannot download the photo of this post."""

    async def send_message(self, chat_id, text, attachments=None, format="html", **kwargs):
        if any(a.get("type") == "image" for a in attachments or []):
            self.calls.append(("refused", chat_id, text, attachments))
            raise MaxAPIError("proto.payload", "Failed to upload image.", 400)
        return await super().send_message(chat_id, text, attachments, format, **kwargs)


def _post_with_photo():
    db.add_post(post_id="vk_-1_1", source="vk", title="t", text="Открыли сквер на Ленина", url="u",
                author="a", folder_id=1, media_urls=["https://sun9-1.userapi.com/gone.jpg"])
    return db.get_post_by_source_id("vk_-1_1")


def test_refused_photo_shows_the_post_without_media(caplog):
    bot = MaxRefusingImages()
    admin = Admin(bot, build=main._build_dispatcher)
    post = _post_with_photo()
    with caplog.at_level(logging.WARNING):
        admin.press(f"post|{post['id']}")
    assert [c for c in bot.calls if c[0] == "refused"]                      # MAX did refuse the photo
    text, buttons = bot.last_screen()
    assert "Открыли сквер на Ленина" in text and buttons                   # the post and its buttons are there
    assert f"[POST_PREVIEW] post={post['id']} показываю без медиа: MaxAPIError" in caplog.text


def test_accepted_photo_is_shown_with_it():
    bot = FakeBot()
    admin = Admin(bot, build=main._build_dispatcher)
    post = _post_with_photo()
    admin.press(f"post|{post['id']}")
    [shown] = [c for c in bot.sends_to(CHAT) if c[3] and c[3][0]["type"] == "image"]
    assert "Открыли сквер на Ленина" in shown[2]
