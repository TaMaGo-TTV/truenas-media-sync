"""Client: „Neu auf dem Host“. Gruppiert die neuen Dateien zu Titeln und beschreibt, was man damit tun kann.

Ein Titel ist der oberste Ordner einer Freigabe. Liegt eine Datei direkt in der Freigabe, ist sie ihr eigener Titel.
Darunter ist der zweite Ordner die Staffel. Ausgewählt (also synchronisiert) wird immer so:
  einzelne Dateien   -> Auswahl der Datei (nur diese Folge, einmalig)
  Staffel            -> Auswahl des Staffel-Ordners (Abonnement: neue Folgen kommen von selbst)
  Serie oder Film    -> Auswahl des Titel-Ordners (Abonnement)
Das ist dieselbe Auswahl wie in der Bibliothek, der Sync kennt nichts Neues.
"""

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.client.selection import Selection, covers

SCOPES = ("datei", "staffel", "serie", "film")
SCOPE_LABELS = {"datei": "Nur diese Folge", "dateien": "Diese Folgen", "staffel": "Ganze Staffel", "staffeln": "Diese Staffeln",
                "serie": "Ganze Serie", "film": "Film hinzufügen"}


@dataclass
class Entry:
    share_id: int
    share_name: str
    key: str  # Pfad des Titel-Ordners (oder der Datei, wenn sie direkt in der Freigabe liegt)
    title: str
    kind: str  # "serie" oder "film"
    files: list[dict] = field(default_factory=list)
    seasons: list[str] = field(default_factory=list)  # Pfade der Staffel-Ordner mit neuen Dateien
    newest: str = ""
    status: str = "none"  # none, partial, indirect, datei, staffel, serie, film
    meta: dict | None = None  # Angaben vom Host (Poster, Name, 18+ …), falls vorhanden

    @property
    def name(self) -> str:
        return (self.meta or {}).get("title") or self.title

    @property
    def bytes(self) -> int:
        return sum(f["size"] for f in self.files)

    @property
    def count(self) -> int:
        return len(self.files)

    def options(self) -> list[tuple[str, str]]:
        """[(Bereich, Beschriftung)] in der Reihenfolge der Anzeige. Der erste ist die Voreinstellung."""
        if self.kind == "film":
            return [("film", SCOPE_LABELS["film"])]
        out = [("datei", SCOPE_LABELS["datei" if self.count == 1 else "dateien"])]
        if self.seasons:
            out.append(("staffel", SCOPE_LABELS["staffel" if len(self.seasons) == 1 else "staffeln"]))
        out.append(("serie", SCOPE_LABELS["serie"]))
        return out

    def paths_for(self, scope: str) -> list[str]:
        """Welche Pfade ausgewählt werden. Leer, wenn der Bereich für diesen Titel nicht passt."""
        if scope == "datei" and self.kind == "serie":
            return [f["path"] for f in self.files]
        if scope == "staffel" and self.seasons:
            return list(self.seasons)
        if scope in ("serie", "film"):
            if scope == "film" and self.kind != "film":
                return []
            return [self.key]
        return []

    def all_paths(self) -> list[str]:
        """Alle Pfade, die zu diesem Titel „Neu“-Auswahlen sein können (zum Zurücknehmen)."""
        return list(dict.fromkeys([f["path"] for f in self.files] + self.seasons + [self.key]))

    @property
    def sub(self) -> str:
        if self.count == 1:
            return os.path.basename(self.files[0]["path"])
        return f"{self.count} neue Dateien"


def group_new(files: list[dict]) -> list[Entry]:
    """Neue Dateien (wie von /api/new) zu Titeln. Neueste Titel zuerst."""
    entries: dict[tuple[int, str], Entry] = {}
    for f in files:
        parts = [p for p in f["path"].split("/") if p]
        if not parts:
            continue
        key = parts[0] if len(parts) > 1 else f["path"]
        title = parts[0] if len(parts) > 1 else os.path.splitext(parts[0])[0]
        entry = entries.setdefault((f["share_id"], key), Entry(f["share_id"], f["share_name"], key, title, "serie"))
        entry.files.append(f)
        if len(parts) >= 3:
            season = f"{parts[0]}/{parts[1]}"
            if season not in entry.seasons:
                entry.seasons.append(season)
        if f["added_at"] > entry.newest:
            entry.newest = f["added_at"]
    for entry in entries.values():
        # Ein einzelnes Ding ohne Staffel-Ordner ist ein Film (oder eine Einzeldatei); alles andere eine Serie.
        entry.kind = "film" if entry.count == 1 and not entry.seasons else "serie"
        entry.files.sort(key=lambda x: x["path"].casefold())
    return sorted(entries.values(), key=lambda e: (e.newest, e.title.casefold()), reverse=True)


def set_status(entry: Entry, selections: list[Selection]) -> None:
    """Was ist von diesem Titel schon gewählt? Und wie (damit „Rückgängig“ das Richtige zurücknimmt)?"""
    exact = {s.path for s in selections if s.share_id == entry.share_id}
    covered = [covers(selections, entry.share_id, f["path"]) for f in entry.files]
    if not any(covered):
        entry.status = "none"
    elif not all(covered):
        entry.status = "partial"
    elif entry.key in exact:
        entry.status = entry.kind
    elif entry.seasons and all(s in exact for s in entry.seasons):
        entry.status = "staffel"
    elif all(f["path"] in exact for f in entry.files):
        entry.status = "datei"
    else:
        entry.status = "indirect"  # über einen größeren Ordner oder die ganze Freigabe


def local_day(added_at: str, tz_name: str | None = None) -> datetime:
    """UTC-Zeit des Hosts („2026-12-05 12:04:00“) als Ortszeit."""
    try:
        zone = ZoneInfo(tz_name or os.environ.get("TZ") or "UTC")
    except Exception:
        zone = timezone.utc
    return datetime.strptime(added_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(zone)


def bucket(added_at: str, now: datetime | None = None, tz_name: str | None = None) -> str:
    moment = local_day(added_at, tz_name)
    now = (now or datetime.now(timezone.utc)).astimezone(moment.tzinfo)
    days = (now.date() - moment.date()).days
    if days <= 0:
        return "Heute"
    if days == 1:
        return "Gestern"
    if days < 7:
        return "Diese Woche"
    return "Älter"


BUCKETS = ("Heute", "Gestern", "Diese Woche", "Älter")


def build_groups(entries: list[Entry], now: datetime | None = None, tz_name: str | None = None) -> list[dict]:
    groups = {name: [] for name in BUCKETS}
    for e in entries:
        groups[bucket(e.newest, now, tz_name)].append(e)
    return [{"label": name, "items": groups[name]} for name in BUCKETS if groups[name]]


__all__ = ["BUCKETS", "Entry", "SCOPES", "build_groups", "bucket", "group_new", "set_status"]
