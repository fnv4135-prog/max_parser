"""Shared test setup.

The bot's modules read their settings at import time: `config` reads ADMIN_ID
from the environment and `handlers.ad` opens the SQLite database at the
relative path data/news.db. So the environment and the working directory are
set up here, before any project module is imported: every test run works on
its own temporary database and never touches data/news.db of a real bot.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["ADMIN_ID"] = "1"
_workdir = tempfile.mkdtemp(prefix="max_parser_tests_")
os.chdir(_workdir)
