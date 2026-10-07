"""bots-core is a pinned dependency (docs/bots_core.md).

The cleaner's own tests live in bots-core. Here: the bot really uses the
package, and the installed version is the one requirements.txt pins - a server
that did `git pull` but not `pip install -r requirements.txt` fails this check
instead of running an old cleaner quietly.
"""
import re
from importlib.metadata import version
from pathlib import Path

import bots_core.cleaner
import utils.text_cleaner

REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements.txt"


def pinned_version() -> str:
    text = REQUIREMENTS.read_text(encoding="utf-8")
    found = re.findall(r"^bots-core @ git\+ssh://\S+\.git@v(\d+\.\d+\.\d+)$", text, re.M)
    assert len(found) == 1, "requirements.txt must pin bots-core by one vX.Y.Z tag"
    return found[0]


def test_installed_version_is_the_pinned_one():
    assert version("bots-core") == pinned_version()


def test_parsers_get_the_cleaner_from_bots_core():
    assert utils.text_cleaner.clean_text is bots_core.cleaner.clean_text
    assert utils.text_cleaner.is_ad_post is bots_core.cleaner.is_ad_post


def test_cleaner_works_through_the_old_path():
    news = "Во дворе на улице Ленина выросла детская площадка."
    assert utils.text_cleaner.clean_text(news + "\n\nПодпишитесь на наш канал") == news
