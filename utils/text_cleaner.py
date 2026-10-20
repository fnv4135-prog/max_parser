"""
utils/text_cleaner.py - the text cleaner now lives in bots-core
(bots_core.cleaner, shared with news_parser; docs/bots_core.md).

This module only keeps the old import path for the parsers. Rules and their
tests are changed in bots-core, never here.
"""
from bots_core.cleaner import Source, clean_text, is_ad_post

__all__ = ["Source", "clean_text", "is_ad_post"]
