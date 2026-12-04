"""Client: einfache Einstellungen (Schlüssel/Wert) in der Datenbank."""

import sqlite3


def get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM client_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    """Speichert (oder bei None löscht) einen Wert. Der Aufrufer ruft commit() auf."""
    if value is None:
        conn.execute("DELETE FROM client_settings WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT INTO client_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
