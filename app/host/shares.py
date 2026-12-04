"""Freigaben: Ordner unter DATA_DIR, die Clients sehen dürfen.

Die App liest hier nur. Auf die Host-Daten wird nie geschrieben.
"""

import sqlite3
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_NAME_LENGTH = 60


class ShareError(ValueError):
    """Fehler mit einer Meldung, die dem Benutzer direkt angezeigt werden darf."""


@dataclass(frozen=True)
class Share:
    id: int
    name: str
    path: str  # relativ zu DATA_DIR, mit "/" als Trenner
    created_at: str


def normalize_path(raw: str) -> str:
    """Macht aus Benutzereingabe einen sauberen relativen Pfad ("" = Wurzel)."""
    raw = (raw or "").replace("\\", "/").strip()
    if raw.startswith("/"):
        raise ShareError("Der Pfad muss relativ zum Datenordner sein.")
    parts = [p for p in PurePosixPath(raw).parts if p not in ("", ".")]
    if ".." in parts:
        raise ShareError("Der Pfad darf nicht aus dem Datenordner herausführen.")
    return "/".join(parts)


def resolve_dir(data_dir: Path, rel: str) -> Path:
    """Gibt den echten Ordner zurück oder wirft ShareError.

    Symlinks werden aufgelöst. Zeigen sie aus DATA_DIR heraus, wird abgelehnt.
    """
    rel = normalize_path(rel)
    root = data_dir.resolve()
    target = (root / rel).resolve()
    if not target.is_relative_to(root):
        raise ShareError("Der Pfad darf nicht aus dem Datenordner herausführen.")
    if not target.is_dir():
        raise ShareError("Dieser Ordner existiert nicht.")
    return target


def list_subdirs(data_dir: Path, rel: str) -> list[str]:
    """Namen der Unterordner (ohne versteckte), sortiert ohne Beachtung der Schreibweise."""
    folder = resolve_dir(data_dir, rel)
    root = data_dir.resolve()
    names: list[str] = []
    try:
        for entry in folder.iterdir():
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir() and entry.resolve().is_relative_to(root):
                    names.append(entry.name)
            except OSError:
                continue
    except PermissionError as exc:
        raise ShareError("Keine Berechtigung, diesen Ordner zu lesen.") from exc
    return sorted(names, key=str.casefold)


def _row_to_share(row: sqlite3.Row) -> Share:
    return Share(
        id=row["id"], name=row["name"], path=row["path"], created_at=row["created_at"]
    )


def list_shares(conn: sqlite3.Connection) -> list[Share]:
    rows = conn.execute("SELECT * FROM shares ORDER BY name COLLATE NOCASE").fetchall()
    return [_row_to_share(r) for r in rows]


def add_share(conn: sqlite3.Connection, data_dir: Path, name: str, rel: str) -> Share:
    name = (name or "").strip()
    if not name:
        raise ShareError("Bitte einen Namen eingeben.")
    if len(name) > MAX_NAME_LENGTH:
        raise ShareError(f"Der Name darf höchstens {MAX_NAME_LENGTH} Zeichen lang sein.")
    rel = normalize_path(rel)
    if not rel:
        raise ShareError("Bitte einen Ordner auswählen.")
    resolve_dir(data_dir, rel)

    if conn.execute("SELECT 1 FROM shares WHERE name = ?", (name,)).fetchone():
        raise ShareError("Eine Freigabe mit diesem Namen gibt es schon.")
    if conn.execute("SELECT 1 FROM shares WHERE path = ?", (rel,)).fetchone():
        raise ShareError("Dieser Ordner ist schon freigegeben.")

    cur = conn.execute("INSERT INTO shares (name, path) VALUES (?, ?)", (name, rel))
    conn.commit()
    row = conn.execute("SELECT * FROM shares WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_share(row)


def delete_share(conn: sqlite3.Connection, share_id: int) -> bool:
    """Löscht nur den Eintrag. Die Dateien selbst bleiben unberührt."""
    cur = conn.execute("DELETE FROM shares WHERE id = ?", (share_id,))
    conn.commit()
    return cur.rowcount > 0
