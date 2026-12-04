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
"""


def connect(config_dir: Path) -> sqlite3.Connection:
    config_dir.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: FastAPI darf Abhängigkeit und Route in
    # verschiedenen Threads ausführen; pro Anfrage gibt es nur eine Verbindung.
    conn = sqlite3.connect(config_dir / DB_FILE, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    conn = connect(request.app.state.settings.config_dir)
    try:
        yield conn
    finally:
        conn.close()
