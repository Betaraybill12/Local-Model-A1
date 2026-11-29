"""SQLite storage: connection helper, schema creation and migrations."""
from __future__ import annotations

import contextlib
import sqlite3

from . import config


@contextlib.contextmanager
def connect():
    """Open the library database, commit on success, roll back on error, always close."""
    db = sqlite3.connect(config.settings.database, timeout=15)
    try:
        db.execute("PRAGMA busy_timeout = 15000")
        with db:
            yield db
    finally:
        db.close()


def _columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def init_schema() -> None:
    """Create tables and apply upgrades. Safe to run on every start."""
    config.settings.database.parent.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        # WAL lets the UI read while background scans write.
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("CREATE TABLE IF NOT EXISTS provider_shortcuts (provider TEXT PRIMARY KEY)")
        db.execute("BEGIN IMMEDIATE")
        legacy = "adult" in _columns(db, "links")
        if legacy:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for name in ("links", "auto_sources", "portal_sections", "sitemap_visits", "catalog_setup"):
                if name in tables:
                    db.execute(f"ALTER TABLE {name} RENAME TO legacy_{name}")
        db.execute("CREATE TABLE IF NOT EXISTS sitemap_visits (url TEXT PRIMARY KEY, checked REAL NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS links (id INTEGER PRIMARY KEY, title TEXT, provider TEXT, url TEXT, "
                   "private_library INTEGER, free INTEGER, preview TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS portal_sections (home TEXT, section TEXT, label TEXT, url TEXT, "
                   "PRIMARY KEY(home,section,url))")
        db.execute("CREATE TABLE IF NOT EXISTS auto_sources (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT UNIQUE "
                   "NOT NULL, prefix TEXT NOT NULL, next_run REAL NOT NULL DEFAULT 0, "
                   "status TEXT NOT NULL DEFAULT 'Queued')")
        if "listing_cursor" not in _columns(db, "auto_sources"):
            db.execute("ALTER TABLE auto_sources ADD COLUMN listing_cursor TEXT")
            db.execute("ALTER TABLE auto_sources ADD COLUMN listing_offset INTEGER NOT NULL DEFAULT 0")
        columns = _columns(db, "links")
        for name in ("overview", "duration", "embed", "poster"):
            if name not in columns:
                db.execute(f"ALTER TABLE links ADD COLUMN {name} TEXT")
        if "verified_video" not in columns:
            db.execute("ALTER TABLE links ADD COLUMN verified_video INTEGER NOT NULL DEFAULT 0")
        if "added" not in columns:
            db.execute("ALTER TABLE links ADD COLUMN added REAL")
        db.execute("CREATE INDEX IF NOT EXISTS links_lookup ON links (private_library, provider, url)")
        if legacy:
            previous = _columns(db, "legacy_links")
            shared = [row[1] for row in db.execute("PRAGMA table_info(links)") if row[1] in previous]
            fields = ",".join(shared)
            db.execute(f"INSERT INTO links ({fields},private_library) SELECT {fields},0 FROM legacy_links WHERE adult=0")
