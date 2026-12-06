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

-- Clients, die vom Host Dateien holen dürfen. Der Token selbst wird nie gespeichert,
-- nur sein SHA-256-Wert (der Token ist ein langer Zufallswert, Salz ist nicht nötig).
CREATE TABLE IF NOT EXISTS clients (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL UNIQUE COLLATE NOCASE,
    token_hash       TEXT NOT NULL UNIQUE,
    token_hint       TEXT NOT NULL,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    token_created_at TEXT NOT NULL DEFAULT (datetime('now')),
    revoked_at       TEXT,
    last_seen_at     TEXT
);

-- Von wo ein Client sich melden darf: einzelne Adressen, Netze (CIDR) oder Namen (z. B. DDNS).
-- Ohne Eintrag gibt es keine Einschränkung; mit mindestens einem Eintrag gilt nur noch die Liste.
CREATE TABLE IF NOT EXISTS client_locations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id  INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    entry      TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (client_id, entry)
);

-- Host: einfache Einstellungen (Schlüssel/Wert), z. B. das Standard-Bandbreitenlimit.
CREATE TABLE IF NOT EXISTS host_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Host: Zeitfenster mit eigenem Bandbreitenlimit. days = Wochentage "0,1,…" (0 = Montag),
-- Minuten ab Mitternacht, limit_bps in Byte/s (0 = unbegrenzt). Bei Überschneidung gilt das früheste.
CREATE TABLE IF NOT EXISTS bandwidth_windows (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    days       TEXT NOT NULL,
    start_min  INTEGER NOT NULL,
    end_min    INTEGER NOT NULL,
    limit_bps  INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Host: Protokoll der Zugriffe (Downloads, Dateilisten, abgewiesene Versuche). Es werden nur die letzten Einträge
-- behalten. count > 1: dieselbe Sache mehrfach kurz hintereinander (z. B. falscher Token), zusammengefasst.
CREATE TABLE IF NOT EXISTS access_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL DEFAULT (datetime('now')),
    kind        TEXT NOT NULL,
    client_name TEXT,
    ip          TEXT,
    share_name  TEXT,
    path        TEXT,
    bytes       INTEGER NOT NULL DEFAULT 0,
    status      INTEGER,
    note        TEXT,
    count       INTEGER NOT NULL DEFAULT 1
);

-- Host: wie viel ein Client an einem Tag geladen hat (Ortszeit-Datum), 90 Tage lang.
CREATE TABLE IF NOT EXISTS traffic_daily (
    day         TEXT NOT NULL,
    client_name TEXT NOT NULL,
    bytes       INTEGER NOT NULL DEFAULT 0,
    files       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, client_name)
);

-- Benachrichtigungen (ntfy/Telegram): Einstellungen für Host und Client (gemeinsam, falls ROLE=both).
CREATE TABLE IF NOT EXISTS notify_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Welche Freigaben ein Client sehen darf.
CREATE TABLE IF NOT EXISTS client_shares (
    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    share_id  INTEGER NOT NULL REFERENCES shares(id) ON DELETE CASCADE,
    PRIMARY KEY (client_id, share_id)
);

-- Client: die Verbindung zum Host. Der Token muss im Klartext liegen, weil der Client ihn
-- bei jeder Anfrage mitschicken muss; er steht nur in /config und wird nie angezeigt.
-- (Eine Tabelle mit Nummer, damit später mehrere Hosts möglich sind.)
CREATE TABLE IF NOT EXISTS host_connections (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    url          TEXT NOT NULL,
    token        TEXT NOT NULL,
    updated_at   TEXT NOT NULL DEFAULT (datetime('now')),
    tested_at    TEXT,
    test_ok      INTEGER,
    test_message TEXT,
    test_info    TEXT,
    proxy        TEXT
);

-- Client: Ordner, die synchronisiert werden sollen (path relativ zur Freigabe, "" = ganze Freigabe).
-- Bewusst nicht an die Verbindung gebunden: Wer die Adresse wechselt (z. B. Heimnetz -> VPN),
-- behält seine Auswahl.
CREATE TABLE IF NOT EXISTS selections (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    share_id   INTEGER NOT NULL,
    share_name TEXT NOT NULL,
    path       TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (share_id, path)
);

-- Client: Filterregeln (Ausschließen schlägt Einschließen).
CREATE TABLE IF NOT EXISTS rules (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL CHECK (kind IN ('include', 'exclude')),
    pattern    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (kind, pattern)
);

-- Client: einfache Einstellungen (Dateitypen, maximale Größe).
CREATE TABLE IF NOT EXISTS client_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Client: was schon lokal geladen wurde (Stand des Hosts zum Zeitpunkt des Ladens).
CREATE TABLE IF NOT EXISTS local_files (
    share_id  INTEGER NOT NULL,
    path      TEXT NOT NULL,
    size      INTEGER NOT NULL,
    mtime_ns  INTEGER NOT NULL,
    hash      TEXT,
    synced_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (share_id, path)
);

-- Client: Downloads, die laufen oder unterbrochen wurden. Damit weiß der Client, zu welcher
-- Version der Datei ein vorhandenes .part-Stück gehört (nur dann wird fortgesetzt).
CREATE TABLE IF NOT EXISTS downloads (
    share_id INTEGER NOT NULL,
    path     TEXT NOT NULL,
    size     INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    hash     TEXT,
    PRIMARY KEY (share_id, path)
);

-- Client: Sync-Läufe und ihr Protokoll (Aktivität).
CREATE TABLE IF NOT EXISTS sync_runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at       TEXT NOT NULL,
    finished_at      TEXT,
    status           TEXT NOT NULL,
    reason           TEXT,
    planned_files    INTEGER NOT NULL DEFAULT 0,
    planned_bytes    INTEGER NOT NULL DEFAULT 0,
    downloaded_files INTEGER NOT NULL DEFAULT 0,
    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
    adopted_files    INTEGER NOT NULL DEFAULT 0,
    conflicts        INTEGER NOT NULL DEFAULT 0,
    skipped_files    INTEGER NOT NULL DEFAULT 0,
    failed_files     INTEGER NOT NULL DEFAULT 0,
    error            TEXT
);
CREATE TABLE IF NOT EXISTS sync_events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id  INTEGER NOT NULL,
    at      TEXT NOT NULL DEFAULT (datetime('now')),
    level   TEXT NOT NULL,
    kind    TEXT NOT NULL,
    path    TEXT,
    message TEXT,
    bytes   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sync_events_run ON sync_events (run_id);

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

-- Host: Angaben zu Titeln (oberster Ordner einer Freigabe) von AniList oder TMDB. manual = von Hand gesetzt, wird nie
-- automatisch überschrieben. status: ok (gefunden), none (nichts passendes), error (Dienst nicht erreichbar o. Ä.).
CREATE TABLE IF NOT EXISTS media_titles (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    share_id       INTEGER NOT NULL REFERENCES shares(id) ON DELETE CASCADE,
    folder         TEXT NOT NULL,
    status         TEXT NOT NULL,
    manual         INTEGER NOT NULL DEFAULT 0,
    source         TEXT,
    source_id      TEXT,
    kind           TEXT,
    title          TEXT,
    original_title TEXT,
    year           INTEGER,
    overview       TEXT,
    genres         TEXT,
    rating         TEXT,
    adult          INTEGER NOT NULL DEFAULT 0,
    ecchi          INTEGER NOT NULL DEFAULT 0,
    poster         TEXT,
    error          TEXT,
    checked_at     TEXT NOT NULL,
    UNIQUE (share_id, folder)
);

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
    error         TEXT,
    reason        TEXT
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
    # Im WAL-Modus ist NORMAL sicher gegen Beschädigung (bei einem Stromausfall kann höchstens der
    # allerletzte Schritt fehlen) und deutlich schneller, weil nicht jedes Speichern auf die Platte wartet.
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _add_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    """Ergänzt eine Spalte in einer bereits bestehenden Tabelle (frühere Version der App)."""
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        conn.commit()


def _migrate(conn: sqlite3.Connection) -> None:
    _add_column(conn, "scan_runs", "reason", "TEXT")
    _add_column(conn, "host_connections", "proxy", "TEXT")
    # Sync-Läufe: umbenannt (lokal verschoben statt neu geladen), entfernt (Papierkorb/gelöscht), pausiert (Schutz)
    _add_column(conn, "sync_runs", "moved_files", "INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "sync_runs", "removed_files", "INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "sync_runs", "paused_files", "INTEGER NOT NULL DEFAULT 0")
    # Standort-Bindung: zuletzt gesehene Adresse und zuletzt abgewiesene Adresse eines Clients
    _add_column(conn, "clients", "last_ip", "TEXT")
    _add_column(conn, "clients", "blocked_ip", "TEXT")
    _add_column(conn, "clients", "blocked_at", "TEXT")
    # Host: wann eine Datei zum ersten Mal gesehen wurde (UTC). NULL = schon vor dem Update oder beim ersten Scan der
    # Freigabe da, gilt also nicht als „neu“.
    _add_column(conn, "files", "added_at", "TEXT")
    # Host: Titel mit 18+/Ecchi vor diesem Client verbergen (Sperre, nicht nur Ansicht)
    _add_column(conn, "clients", "block_adult", "INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "clients", "block_ecchi", "INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_added ON files (added_at) WHERE added_at IS NOT NULL")
    conn.commit()


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    conn = connect(request.app.state.settings.config_dir)
    try:
        yield conn
    finally:
        conn.close()
