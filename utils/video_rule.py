"""
utils/video_rule.py - one rule for videos from VK and Telegram (#96).

The rule (decision 03.10 for VK, extended to Telegram 07.10):
- a video up to MAX_SECONDS is attached to its post;
- a post that has a video which could not be attached (too long, too big,
  failed to download) is not taken at all, even with text and photos: the text
  often refers to the video, and the admin would have to catch it by eye;
- such a post is not looked at again for RETRY_AFTER_SECONDS (it is not in the
  database, so every cycle it looks new);
- VIDEO_FOLDERS in .env switches videos per folder ("1,3", "*", empty). In a
  folder where videos are off, a post is taken without its video.

Before 07.10 Telegram kept the post and dropped the video (90 s / 50 MB),
re-downloaded a broken video every hour, and was not switchable.

Size: VK videos are downloaded in 480p (3 min ~ 24 MB), Telegram videos as the
channel posted them (often HD); MAX accepts up to 250 MB. On 06.10 Telegram
had 202 videos of 91-180 s, 31 of 51-100 MB, 1 over 100 MB, 40 over 180 s.
"""
import logging
import os
import time
from collections import Counter

import config

log = logging.getLogger(__name__)

MAX_SECONDS = 180               # longer: the post is not taken
VK_MAX_MB = 50                  # 480p
TG_MAX_MB = 100                 # original quality; MAX takes up to 250 MB
RETRY_AFTER_SECONDS = 24 * 3600

SWITCH = "VIDEO_FOLDERS"
OLD_SWITCH = "VK_VIDEO_FOLDERS"     # before #96, VK only; read when VIDEO_FOLDERS is not set

# post_id -> when the post was dropped because of its video. Lives in memory;
# a restart forgets it (the post is then tried once more).
_failed_at: dict = {}
_old_switch_warned = False


def enabled_for(folder_id: int) -> bool:
    """Are videos on for this folder (both sources)."""
    global _old_switch_warned
    if os.getenv(SWITCH) is None and os.getenv(OLD_SWITCH) is not None:
        if not _old_switch_warned:
            _old_switch_warned = True
            log.warning(f"[VIDEO] {OLD_SWITCH} is read because {SWITCH} is not set; rename it in .env")
        return config.folder_enabled(OLD_SWITCH, folder_id)
    return config.folder_enabled(SWITCH, folder_id)


def failed_recently(post_id: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    for key in [k for k, t in _failed_at.items() if now - t > RETRY_AFTER_SECONDS]:
        del _failed_at[key]
    return post_id in _failed_at


def remember_failed(post_id: str, now: float | None = None) -> None:
    _failed_at[post_id] = time.time() if now is None else now


class VideoStats:
    """One cycle of one source in one line: [VK_VIDEO] / [TG_VIDEO]
    dropped=.. failed=.. avg=.. ok=.. long=.. ...

    dropped - posts not taken in this cycle for the first time (each has its
    own log line); posts dropped earlier and still remembered are counted in
    failed_before only."""

    NOT_FAILURES = ("ok", "cached", "disabled", "long", "failed_before")

    def __init__(self, tag: str = "VK_VIDEO"):
        self.tag = tag
        self.reasons = Counter()
        self.seconds = []
        self.dropped = 0

    def add(self, reason: str, seconds: float | None = None) -> None:
        key = "error" if reason.startswith("error") else reason
        self.reasons[key] += 1
        if seconds is not None:
            self.seconds.append(seconds)

    def line(self) -> str | None:
        if not self.reasons:
            return None
        failed = sum(n for r, n in self.reasons.items() if r not in self.NOT_FAILURES)
        avg = f"{sum(self.seconds) / len(self.seconds):.1f}s" if self.seconds else "-"
        details = " ".join(f"{r}={n}" for r, n in sorted(self.reasons.items()))
        return f"[{self.tag}] dropped={self.dropped} failed={failed} avg={avg} {details}"
