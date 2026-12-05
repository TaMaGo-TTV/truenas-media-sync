"""Host: Protokoll der Zugriffe (wer hat was geladen, wer wurde abgewiesen) und Tagesmengen je Client."""

import sqlite3
from datetime import datetime, timedelta

KEEP_ENTRIES = 5000
KEEP_DAYS = 90
DEDUPE_SECONDS = 600  # gleiche abgewiesene Versuche in dieser Zeit werden zu einem Eintrag mit Zähler

KIND_LABELS = {"datei": "Download", "liste": "Dateiliste abgerufen", "abgewiesen": "Abgewiesen", "gesperrt": "Gesperrt"}
VIEWS = [("alle", "Alles"), ("downloads", "Downloads"), ("abgewiesen", "Abgewiesen")]
_FILTERS = {
    "alle": "1 = 1",
    "downloads": "kind = 'datei'",
    "abgewiesen": "kind IN ('abgewiesen', 'gesperrt')",
}


def _cut(value, length: int):
    return value[:length] if isinstance(value, str) else value


def log(conn: sqlite3.Connection, kind: str, ip: str | None, client_name: str | None = None, *, path: str | None = None,
        share_name: str | None = None, nbytes: int = 0, status: int | None = None, note: str | None = None,
        dedupe: bool = False) -> bool:
    """Schreibt einen Eintrag. Mit `dedupe` wird ein gleicher Eintrag aus den letzten Minuten hochgezählt.
    Gibt True zurück, wenn ein neuer Eintrag entstanden ist (False: nur hochgezählt)."""
    ip, client_name, note = _cut(ip, 64), _cut(client_name, 100), _cut(note, 200)
    path, share_name = _cut(path, 500), _cut(share_name, 100)
    if dedupe:
        row = conn.execute(
            "SELECT id FROM access_log WHERE kind = ? AND ip IS ? AND client_name IS ? AND note IS ? "
            "AND at >= datetime('now', ?) ORDER BY id DESC LIMIT 1",
            (kind, ip, client_name, note, f"-{DEDUPE_SECONDS} seconds"),
        ).fetchone()
        if row is not None:
            conn.execute("UPDATE access_log SET count = count + 1, at = datetime('now') WHERE id = ?", (row["id"],))
            conn.commit()
            return False
    conn.execute(
        "INSERT INTO access_log (kind, client_name, ip, share_name, path, bytes, status, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (kind, client_name, ip, share_name, path, nbytes, status, note),
    )
    conn.execute("DELETE FROM access_log WHERE id <= (SELECT MAX(id) FROM access_log) - ?", (KEEP_ENTRIES,))
    conn.commit()
    return True


def add_traffic(conn: sqlite3.Connection, day: str, client_name: str, nbytes: int, completed: bool) -> None:
    """Zählt geladene Bytes (und bei fertigen Dateien die Datei) für den Tag."""
    conn.execute(
        "INSERT INTO traffic_daily (day, client_name, bytes, files) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(day, client_name) DO UPDATE SET bytes = bytes + excluded.bytes, files = files + excluded.files",
        (day, _cut(client_name, 100), nbytes, 1 if completed else 0),
    )
    oldest = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    conn.execute("DELETE FROM traffic_daily WHERE day < ?", (oldest,))
    conn.commit()


def recent(conn: sqlite3.Connection, view: str = "alle", limit: int = 100) -> list[sqlite3.Row]:
    where = _FILTERS.get(view, _FILTERS["alle"])
    return conn.execute(f"SELECT * FROM access_log WHERE {where} ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def traffic(conn: sqlite3.Connection, today: str) -> dict[str, dict]:
    """Je Client: heute und in den letzten 7 Tagen (heute eingeschlossen) geladene Bytes und Dateien."""
    week_start = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=6)).strftime("%Y-%m-%d")
    result: dict[str, dict] = {}
    for row in conn.execute(
        "SELECT client_name, "
        "SUM(CASE WHEN day = ? THEN bytes ELSE 0 END) AS today_bytes, SUM(CASE WHEN day = ? THEN files ELSE 0 END) AS today_files, "
        "SUM(bytes) AS week_bytes, SUM(files) AS week_files FROM traffic_daily WHERE day >= ? AND day <= ? "
        "GROUP BY client_name",
        (today, today, week_start, today),
    ):
        result[row["client_name"]] = dict(row)
    return result


def recent_scans(conn: sqlite3.Connection, limit: int = 8) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM scan_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
