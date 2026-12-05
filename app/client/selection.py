"""Client: welche Ordner des Hosts synchronisiert werden sollen."""

import sqlite3
from dataclasses import dataclass

from app.host.shares import ShareError, normalize_path

MAX_NAME = 120


@dataclass(frozen=True)
class Selection:
    id: int
    share_id: int
    share_name: str
    path: str  # "" = ganze Freigabe

    @property
    def label(self) -> str:
        return f"{self.share_name}/{self.path}" if self.path else self.share_name


def list_selections(conn: sqlite3.Connection) -> list[Selection]:
    rows = conn.execute("SELECT * FROM selections ORDER BY share_name COLLATE NOCASE, path").fetchall()
    return [Selection(r["id"], r["share_id"], r["share_name"], r["path"]) for r in rows]


def contains(folder: str, path: str) -> bool:
    """Liegt `path` in `folder` (oder ist gleich)? "" ist die Wurzel und enthält alles."""
    return folder == "" or path == folder or path.startswith(folder + "/")


def covers(selections: list[Selection], share_id: int, path: str) -> bool:
    """Wird diese Datei oder dieser Ordner von irgendeiner Auswahl erfasst?"""
    return any(s.share_id == share_id and contains(s.path, path) for s in selections)


def state_for(selections: list[Selection], share_id: int, path: str) -> str:
    """„selected“ (genau dieser Ordner), „inherited“ (ein übergeordneter ist gewählt),
    „partial“ (nur etwas darunter ist gewählt) oder „none“."""
    mine = [s for s in selections if s.share_id == share_id]
    if any(s.path == path for s in mine):
        return "selected"
    if any(s.path != path and contains(s.path, path) for s in mine):
        return "inherited"
    if any(s.path != path and contains(path, s.path) for s in mine):
        return "partial"
    return "none"


def toggle(conn: sqlite3.Connection, share_id: int, share_name: str, path: str) -> str:
    """Wählt den Ordner an oder ab. Gibt zurück, was passiert ist:
    „added“, „removed“ oder „inherited“ (schon durch einen übergeordneten Ordner gewählt)."""
    path = normalize_path(path)
    share_name = (share_name or "").strip()[:MAX_NAME] or f"Freigabe {share_id}"
    existing = list_selections(conn)
    state = state_for(existing, share_id, path)
    if state == "inherited":
        return "inherited"
    if state == "selected":
        conn.execute("DELETE FROM selections WHERE share_id = ? AND path = ?", (share_id, path))
        conn.commit()
        return "removed"
    # Neu: Auswahlen darunter sind jetzt überflüssig und werden entfernt.
    for s in existing:
        if s.share_id == share_id and contains(path, s.path):
            conn.execute("DELETE FROM selections WHERE id = ?", (s.id,))
    conn.execute(
        "INSERT INTO selections (share_id, share_name, path) VALUES (?, ?, ?)", (share_id, share_name, path)
    )
    conn.commit()
    return "added"


def add(conn: sqlite3.Connection, share_id: int, share_name: str, path: str) -> str:
    """Wählt einen Ordner (oder eine einzelne Datei) an, ohne ihn je abzuwählen. „added“, „exists“ (schon genau so
    gewählt) oder „inherited“ (ein übergeordneter Ordner ist schon gewählt)."""
    path = normalize_path(path)
    state = state_for(list_selections(conn), share_id, path)
    if state == "selected":
        return "exists"
    if state == "inherited":
        return "inherited"
    return toggle(conn, share_id, share_name, path)


def remove_path(conn: sqlite3.Connection, share_id: int, path: str) -> bool:
    """Nimmt genau diese Auswahl heraus (nicht die darüber oder darunter)."""
    cur = conn.execute("DELETE FROM selections WHERE share_id = ? AND path = ?", (share_id, normalize_path(path)))
    conn.commit()
    return cur.rowcount > 0


def remove(conn: sqlite3.Connection, selection_id: int) -> bool:
    cur = conn.execute("DELETE FROM selections WHERE id = ?", (selection_id,))
    conn.commit()
    return cur.rowcount > 0


__all__ = ["Selection", "ShareError", "add", "contains", "covers", "list_selections", "remove", "remove_path", "state_for", "toggle"]
