"""Client: Angaben zu Titeln (Poster, Name, Jahr, Beschreibung, 18+, Ecchi), die der Host liefert.

Fehlt der Host-Teil (älterer Host, keine Quelle eingestellt), geht alles ohne Angaben weiter: Titel zeigen dann ihren
Ordnernamen und einen Platzhalter statt des Posters.
"""

import sqlite3

from app.client import kv
from app.client.hostapi import HostClient, HostError

HIDE_KEYS = {"adult": "hide_adult", "ecchi": "hide_ecchi"}


def load_meta(host: HostClient, share_ids: list[int]) -> dict[tuple[int, str], dict]:
    """{(Freigabe, Ordner): Angaben}. Fehler bei einer Freigabe lassen nur diese ohne Angaben."""
    out: dict[tuple[int, str], dict] = {}
    for share_id in share_ids:
        try:
            data = host.meta(share_id)
        except HostError:
            continue
        for t in data.get("titles", []):
            if isinstance(t, dict) and isinstance(t.get("folder"), str):
                out[(share_id, t["folder"])] = t
    return out


def hidden(conn: sqlite3.Connection) -> dict[str, bool]:
    return {name: kv.get_setting(conn, key) == "1" for name, key in HIDE_KEYS.items()}


def set_hidden(conn: sqlite3.Connection, which: str, value: bool) -> bool:
    if which not in HIDE_KEYS:
        return False
    kv.set_setting(conn, HIDE_KEYS[which], "1" if value else None)
    conn.commit()
    return True


def is_hidden(meta: dict | None, hide: dict[str, bool]) -> bool:
    return bool(meta) and ((hide["adult"] and meta.get("adult")) or (hide["ecchi"] and meta.get("ecchi")))
