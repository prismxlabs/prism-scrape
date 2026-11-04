"""One SQLite file for the scoreboard, the page cache, and the daily budgets.

Fetchers and chats only share a limit when they share this file. Set
PRISM_SCRAPE_STATE to the same path in both processes.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

_LOCK = threading.Lock()


def state_path() -> Path:
    raw = os.environ.get("PRISM_SCRAPE_STATE")
    if raw:
        return Path(raw)
    return Path.home() / ".local" / "share" / "prism-scrape" / "state.db"


def connect() -> sqlite3.Connection:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS pages (
            url TEXT PRIMARY KEY, fetched_at REAL, provider TEXT, text TEXT);
        CREATE TABLE IF NOT EXISTS html_pages (
            url TEXT PRIMARY KEY, fetched_at REAL, provider TEXT, html TEXT);
        CREATE TABLE IF NOT EXISTS provider_stats (
            domain TEXT, provider TEXT, successes INTEGER DEFAULT 0,
            failures INTEGER DEFAULT 0, total_latency REAL DEFAULT 0,
            last_used REAL, PRIMARY KEY (domain, provider));
        CREATE TABLE IF NOT EXISTS spend (
            day TEXT, lane TEXT, provider TEXT, used INTEGER NOT NULL,
            PRIMARY KEY (day, lane, provider));
        """
    )
    return con


def locked():
    return _LOCK
