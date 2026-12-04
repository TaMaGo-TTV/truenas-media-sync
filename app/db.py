"""SQLite-Datenbank in /config. Das Schema wird bei jedem Öffnen sichergestellt."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path

from fastapi import Request

DB_FILE = "app.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS shares (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
    path       TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Index der Dateien in den Freigaben (Pfad relativ zur Freigabe).
-- hash = NULL heißt: Prüfsumme noch nicht berechnet oder Datei seit dem letzten Mal geändert.
CREATE TABLE IF NOT EXISTS files (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    share_id INTEGER NOT NULL REFERENCES shares(id) ON DELETE CASCADE,
    path     TEXT NOT NULL,
    size     INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    hash     TEXT,
    seen_run INTEGER NOT NULL,
    UNIQUE (share_id, path)
);
CREATE INDEX IF NOT EXISTS idx_files_unhashed ON files (id) WHERE hash IS NULL;

CREATE TABLE IF NOT EXISTS scan_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL,
    files_seen    INTEGER NOT NULL DEFAULT 0,
    new_files     INTEGER NOT NULL DEFAULT 0,
    changed_files INTEGER NOT NULL DEFAULT 0,
    removed_files INTEGER NOT NULL DEFAULT 0,
    hashed        INTEGER NOT NULL DEFAULT 0,
    error         TEXT
);
"""


def connect(config_dir: Path) -> sqlite3.Connection:
    config_dir.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: FastAPI darf Abhängigkeit und Route in
    # verschiedenen Threads ausführen; pro Anfrage gibt es nur eine Verbindung.
    conn = sqlite3.connect(config_dir / DB_FILE, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL: Die Oberfläche kann lesen, während der Indexer im Hintergrund schreibt.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.executescript(SCHEMA)
    return conn


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    conn = connect(request.app.state.settings.config_dir)
    try:
        yield conn
    finally:
        conn.close()
