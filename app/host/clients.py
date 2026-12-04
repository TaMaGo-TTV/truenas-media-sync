"""Clients: wer darf mit welchem Token welche Freigaben sehen."""

import hashlib
import secrets
import sqlite3
from dataclasses import dataclass

from app.host.shares import MAX_NAME_LENGTH, Share

TOKEN_PREFIX = "tms_"


class ClientError(ValueError):
    """Fehler mit einer Meldung, die dem Benutzer direkt angezeigt werden darf."""


@dataclass(frozen=True)
class Client:
    id: int
    name: str
    token_hint: str  # letzte Zeichen des Tokens, nur zum Wiedererkennen
    created_at: str
    token_created_at: str
    revoked_at: str | None
    last_seen_at: str | None
    share_count: int = 0

    @property
    def active(self) -> bool:
        return self.revoked_at is None


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _hint(token: str) -> str:
    return token[-4:]


def _from_row(row: sqlite3.Row) -> Client:
    keys = row.keys()
    return Client(
        id=row["id"],
        name=row["name"],
        token_hint=row["token_hint"],
        created_at=row["created_at"],
        token_created_at=row["token_created_at"],
        revoked_at=row["revoked_at"],
        last_seen_at=row["last_seen_at"],
        share_count=row["share_count"] if "share_count" in keys else 0,
    )


_SELECT = (
    "SELECT c.*, (SELECT COUNT(*) FROM client_shares cs WHERE cs.client_id = c.id) AS share_count "
    "FROM clients c"
)


def list_clients(conn: sqlite3.Connection) -> list[Client]:
    rows = conn.execute(f"{_SELECT} ORDER BY c.name COLLATE NOCASE").fetchall()
    return [_from_row(r) for r in rows]


def get_client(conn: sqlite3.Connection, client_id: int) -> Client | None:
    row = conn.execute(f"{_SELECT} WHERE c.id = ?", (client_id,)).fetchone()
    return _from_row(row) if row else None


def assigned_share_ids(conn: sqlite3.Connection, client_id: int) -> set[int]:
    rows = conn.execute("SELECT share_id FROM client_shares WHERE client_id = ?", (client_id,))
    return {r["share_id"] for r in rows}


def shares_of(conn: sqlite3.Connection, client_id: int) -> list[Share]:
    rows = conn.execute(
        "SELECT s.* FROM shares s JOIN client_shares cs ON cs.share_id = s.id "
        "WHERE cs.client_id = ? ORDER BY s.name COLLATE NOCASE",
        (client_id,),
    ).fetchall()
    return [
        Share(id=r["id"], name=r["name"], path=r["path"], created_at=r["created_at"]) for r in rows
    ]


def _check_share_ids(conn: sqlite3.Connection, share_ids: set[int]) -> None:
    if not share_ids:
        return
    marks = ",".join("?" * len(share_ids))
    found = conn.execute(f"SELECT COUNT(*) FROM shares WHERE id IN ({marks})", list(share_ids)).fetchone()[0]
    if found != len(share_ids):
        raise ClientError("Mindestens eine ausgewählte Freigabe gibt es nicht mehr.")


def create_client(
    conn: sqlite3.Connection, name: str, share_ids: set[int] | list[int] = ()
) -> tuple[Client, str]:
    """Legt einen Client an. Gibt ihn und den Token zurück (der Token wird nur jetzt sichtbar)."""
    name = (name or "").strip()
    if not name:
        raise ClientError("Bitte einen Namen eingeben.")
    if len(name) > MAX_NAME_LENGTH:
        raise ClientError(f"Der Name darf höchstens {MAX_NAME_LENGTH} Zeichen lang sein.")
    share_ids = set(share_ids)
    _check_share_ids(conn, share_ids)
    if conn.execute("SELECT 1 FROM clients WHERE name = ?", (name,)).fetchone():
        raise ClientError("Einen Client mit diesem Namen gibt es schon.")

    token = new_token()
    cur = conn.execute(
        "INSERT INTO clients (name, token_hash, token_hint) VALUES (?, ?, ?)",
        (name, hash_token(token), _hint(token)),
    )
    client_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO client_shares (client_id, share_id) VALUES (?, ?)",
        [(client_id, share_id) for share_id in share_ids],
    )
    conn.commit()
    return get_client(conn, client_id), token


def set_shares(conn: sqlite3.Connection, client_id: int, share_ids: set[int] | list[int]) -> None:
    share_ids = set(share_ids)
    _check_share_ids(conn, share_ids)
    conn.execute("DELETE FROM client_shares WHERE client_id = ?", (client_id,))
    conn.executemany(
        "INSERT INTO client_shares (client_id, share_id) VALUES (?, ?)",
        [(client_id, share_id) for share_id in share_ids],
    )
    conn.commit()


def rotate_token(conn: sqlite3.Connection, client_id: int) -> str | None:
    """Neuer Token; der alte gilt sofort nicht mehr. Hebt auch einen Widerruf auf."""
    if get_client(conn, client_id) is None:
        return None
    token = new_token()
    conn.execute(
        "UPDATE clients SET token_hash = ?, token_hint = ?, token_created_at = datetime('now'), "
        "revoked_at = NULL WHERE id = ?",
        (hash_token(token), _hint(token), client_id),
    )
    conn.commit()
    return token


def revoke_token(conn: sqlite3.Connection, client_id: int) -> bool:
    cur = conn.execute(
        "UPDATE clients SET revoked_at = datetime('now') WHERE id = ? AND revoked_at IS NULL",
        (client_id,),
    )
    conn.commit()
    return cur.rowcount > 0


def delete_client(conn: sqlite3.Connection, client_id: int) -> bool:
    cur = conn.execute("DELETE FROM clients WHERE id = ?", (client_id,))
    conn.commit()
    return cur.rowcount > 0


def authenticate(conn: sqlite3.Connection, token: str | None) -> Client | None:
    """Gibt den Client zu einem gültigen, nicht widerrufenen Token zurück, sonst None."""
    token = (token or "").strip()
    if not token:
        return None
    row = conn.execute(
        f"{_SELECT} WHERE c.token_hash = ? AND c.revoked_at IS NULL", (hash_token(token),)
    ).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE clients SET last_seen_at = datetime('now') WHERE id = ?", (row["id"],))
    conn.commit()
    return get_client(conn, row["id"])
