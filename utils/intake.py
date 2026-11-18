"""
utils/intake.py - which posts of a source are taken, and in what order (#88).

Measured 07.10: every cycle re-read the freshest posts of every source; a post
dropped for a stop word, as a repeat or for its length was not remembered, so
next hour it was checked again - and in Telegram its photos were downloaded and
uploaded to MAX and its videos downloaded before the text was even looked at.
A post deleted by the cleanup (over the 150 limit) came back as new.

The order now (owner, 07.10):
0. age    - a post published more than POST_MEMORY_DAYS ago is not taken:
            the memory below forgets it after that time, so without this an
            old post (a pinned VK post, a slow channel) came back every month;
            free, no database;
1. seen   - a post in the database, deleted within POST_MEMORY_DAYS or
            rejected before in this folder is skipped: no checks, no media;
2. text   - advertising, stop words, a repeat of a post in the folder (the
            same text or a retelling: post prints, bots_core.prints, 18.11.2026),
            length;
            a rejected post is remembered (rejected_posts; removing a stop
            word forgets the posts rejected for it);
3. media  - only now: videos (a video that does not attach drops the post,
            utils/video_rule.py), then photos;
4. empty  - nothing to show: rejected. Not when a photo failed to upload -
            that is MAX's trouble, the post is tried again next cycle.

One Intake per cycle of one source type; the job sets folder_id before each
source. line() is the cycle summary: each post counted once, by its outcome;
"повторы" are real repeats of another post's text, not posts seen before.
"""
import logging
from collections import Counter
from datetime import datetime, timedelta

from database import POST_MEMORY_DAYS, db, log_repeat
from utils import clock

log = logging.getLogger(__name__)

TEXT_LIMIT = 4000         # MAX: a post longer than this cannot be sent whole

# outcome -> word in the summary line, in the line's order
LABELS = {
    "added": "добавлено",
    "stored": "уже_есть",
    "deleted": "удалены_раньше",
    "rejected": "отвергнуты_раньше",
    "too_old": "старые",
    "ad": "реклама",
    "stop_word": "стоп-слова",
    "duplicate": "повторы",
    "too_long": "длинные",
    "video": "видео",
    "empty": "пустые",
    "add_failed": "не_записаны",
    "source_errors": "ошибки_источников",
}


class Intake:
    def __init__(self, label: str):
        self.label = label
        self.folder_id = 0      # the job sets the folder of each source; 0 - a channel read outside a cycle
        self.counts = Counter()
        self.stop_hits = Counter()
        # Докуда вход проверил отпечатки папки у прошедшего поста: запись
        # (add_post) сравнивает только с более поздними (Database.find_repeat).
        self.checked: dict = {}

    def note(self, outcome: str) -> None:
        self.counts[outcome] += 1

    def too_old(self, published_at: datetime | None) -> bool:
        """Published more than POST_MEMORY_DAYS ago (UTC): not taken, not
        remembered - the date alone decides it every time."""
        if published_at is None or published_at >= clock.utc_now() - timedelta(days=POST_MEMORY_DAYS):
            return False
        self.note("too_old")
        return True

    def seen(self, key: str) -> str | None:
        """How the post was seen before - 'stored', 'deleted', 'rejected' -
        or None for a new one. A seen post is skipped."""
        state = db.post_seen(key, self.folder_id)
        if state:
            self.note(state)
        return state

    def reject(self, key: str, reason: str, detail: str = "") -> None:
        """A post not taken for good; remembered so it is never checked again."""
        db.reject_post(key, self.folder_id, f"{reason}:{detail}" if detail else reason, final=True)
        self.note(reason)

    def admit_text(self, key: str, text: str) -> bool:
        """Stop words, repeat, length - all before any media is touched. The
        repeat check reads the city's prints (tens of ms): call it in a thread,
        not on the event loop."""
        word = db.post_has_stop_words(text)
        if word:
            self.stop_hits[word] += 1
            self.reject(key, "stop_word", word)
            return False
        check = db.find_repeat(self.folder_id, text)
        if check.match:
            log_repeat(self.folder_id, key, check.match, text, "вход")
            self.reject(key, "duplicate")
            return False
        if len(text or "") > TEXT_LIMIT:
            self.reject(key, "too_long", str(len(text)))
            return False
        self.checked[key] = check.checked_to
        return True

    def not_added(self, key: str) -> None:
        """The database did not take a post that passed every check: a repeat
        caught when it was written (a retelling of the same news came in the
        same minute from the other collection) or a failed write."""
        self.note("duplicate" if db.post_seen(key, self.folder_id) == "rejected" else "add_failed")

    def line(self) -> str:
        parts = [f"{word}={self.counts[key]}" for key, word in LABELS.items()
                 if self.counts[key] or key == "added"]
        return f"{self.label} готово. " + " ".join(parts)
