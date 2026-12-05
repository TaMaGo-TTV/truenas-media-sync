"""Client: Ablage des Sync-Zustands in der Datenbank (geladene Dateien, laufende Downloads, Protokoll)."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"  # immer UTC
KEEP_EVENTS = 3000

# Status eines Laufs
RUNNING = "running"
OK = "ok"
ERROR = "fehler"
CANCELLED = "abgebrochen"  # vom Benutzer gestoppt
INTERRUPTED = "unterbrochen"  # Neustart/Update mitten im Lauf
PAUSED = "pausiert"  # das Sync-Zeitfenster ist zu Ende; geht im nächsten Zeitfenster weiter


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime(TIME_FORMAT)


def parse_time(text: str) -> datetime:
    return datetime.strptime(text, TIME_FORMAT).replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class FileState:
    size: int
    mtime_ns: int
    hash: str | None


def _state(row: sqlite3.Row | None) -> FileState | None:
    return FileState(row["size"], row["mtime_ns"], row["hash"]) if row else None


def get_local(conn: sqlite3.Connection, share_id: int, path: str) -> FileState | None:
    return _state(conn.execute("SELECT * FROM local_files WHERE share_id = ? AND path = ?", (share_id, path)).fetchone())


def put_local(conn: sqlite3.Connection, share_id: int, path: str, state: FileState) -> None:
    conn.execute(
        "INSERT INTO local_files (share_id, path, size, mtime_ns, hash) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(share_id, path) DO UPDATE SET size = excluded.size, mtime_ns = excluded.mtime_ns, "
        "hash = excluded.hash, synced_at = datetime('now')",
        (share_id, path, state.size, state.mtime_ns, state.hash),
    )
    conn.commit()


@dataclass(frozen=True)
class LocalFile:
    path: str
    state: FileState


def list_local(conn: sqlite3.Connection, share_id: int) -> list[LocalFile]:
    """Alles, was der Client für diese Freigabe geladen (oder übernommen) hat."""
    rows = conn.execute("SELECT * FROM local_files WHERE share_id = ? ORDER BY path", (share_id,)).fetchall()
    return [LocalFile(r["path"], _state(r)) for r in rows]


def count_local(conn: sqlite3.Connection, share_id: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM local_files WHERE share_id = ?", (share_id,)).fetchone()[0]


def delete_local(conn: sqlite3.Connection, share_id: int, path: str) -> None:
    conn.execute("DELETE FROM local_files WHERE share_id = ? AND path = ?", (share_id, path))
    conn.commit()


def get_download(conn: sqlite3.Connection, share_id: int, path: str) -> FileState | None:
    return _state(conn.execute("SELECT * FROM downloads WHERE share_id = ? AND path = ?", (share_id, path)).fetchone())


def put_download(conn: sqlite3.Connection, share_id: int, path: str, state: FileState) -> None:
    conn.execute(
        "INSERT INTO downloads (share_id, path, size, mtime_ns, hash) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(share_id, path) DO UPDATE SET size = excluded.size, mtime_ns = excluded.mtime_ns, hash = excluded.hash",
        (share_id, path, state.size, state.mtime_ns, state.hash),
    )
    conn.commit()


def delete_download(conn: sqlite3.Connection, share_id: int, path: str) -> None:
    conn.execute("DELETE FROM downloads WHERE share_id = ? AND path = ?", (share_id, path))
    conn.commit()


# --- Läufe ----------------------------------------------------------------------------

def start_run(conn: sqlite3.Connection, started_at: str, reason: str) -> int:
    run_id = conn.execute(
        "INSERT INTO sync_runs (started_at, status, reason) VALUES (?, ?, ?)", (started_at, RUNNING, reason)
    ).lastrowid
    conn.commit()
    return run_id


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, totals: dict, error: str | None) -> None:
    conn.execute(
        "UPDATE sync_runs SET finished_at = ?, status = ?, planned_files = ?, planned_bytes = ?, "
        "downloaded_files = ?, downloaded_bytes = ?, adopted_files = ?, conflicts = ?, skipped_files = ?, "
        "failed_files = ?, moved_files = ?, removed_files = ?, paused_files = ?, error = ? WHERE id = ?",
        (
            format_time(utc_now()), status, totals["planned_files"], totals["planned_bytes"],
            totals["downloaded_files"], totals["downloaded_bytes"], totals["adopted_files"],
            totals["conflicts"], totals["skipped_files"], totals["failed_files"],
            totals.get("moved_files", 0), totals.get("removed_files", 0), totals.get("paused_files", 0), error, run_id,
        ),
    )
    conn.commit()
    prune_events(conn)


def last_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()


def recent_runs(conn: sqlite3.Connection, limit: int = 15) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def mark_interrupted(conn: sqlite3.Connection) -> None:
    conn.execute(
        "UPDATE sync_runs SET status = ?, finished_at = ? WHERE status = ?",
        (INTERRUPTED, format_time(utc_now()), RUNNING),
    )
    conn.commit()


# --- Ereignisse (Protokoll) ---------------------------------------------------------------

def add_event(
    conn: sqlite3.Connection, run_id: int, level: str, kind: str, path: str | None, message: str, nbytes: int = 0
) -> None:
    conn.execute(
        "INSERT INTO sync_events (run_id, level, kind, path, message, bytes) VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, level, kind, path, message, nbytes),
    )
    conn.commit()


FILTERS = {
    "alle": "1 = 1",
    "probleme": "level IN ('warn', 'error')",
    "geladen": "kind = 'geladen'",
}


def recent_events(conn: sqlite3.Connection, view: str = "alle", limit: int = 100) -> list[sqlite3.Row]:
    where = FILTERS.get(view, FILTERS["alle"])
    return conn.execute(f"SELECT * FROM sync_events WHERE {where} ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def prune_events(conn: sqlite3.Connection, keep: int = KEEP_EVENTS) -> None:
    conn.execute(
        "DELETE FROM sync_events WHERE id <= (SELECT COALESCE(MAX(id), 0) FROM sync_events) - ?", (keep,)
    )
    conn.commit()
