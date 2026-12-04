"""Client: Filterregeln, Dateitypen und maximale Größe.

Eine Datei in einem gewählten Ordner wird nur geladen, wenn
1. keine Ausschluss-Regel passt (Ausschließen gewinnt immer),
2. ihr Dateityp erlaubt ist (falls eine Liste eingetragen ist),
3. sie nicht größer als das Limit ist (falls eines eingetragen ist),
4. mindestens eine Einschluss-Regel passt (falls es welche gibt).

Muster: * = beliebig viele Zeichen (auch über Ordner hinweg), ? = ein Zeichen, [abc] = eines davon.
Groß-/Kleinschreibung zählt nicht.
- Ohne „/“ passt das Muster auf den Namen der Datei oder eines Ordners im Pfad: *.mkv, Extras, *sample*
- Mit „/“ passt es auf den ganzen Pfad ab der Freigabe: Serien/*/Extras/*, */Extras/*
  (mit * am Anfang an beliebiger Stelle, ein führendes / hält es am Anfang)
"""

import sqlite3
from dataclasses import dataclass
from fnmatch import fnmatchcase

MAX_PATTERN = 200
MAX_TYPES = 50
KINDS = {"include": "Einschließen", "exclude": "Ausschließen"}


class RuleError(ValueError):
    """Fehler mit einer Meldung, die dem Benutzer direkt angezeigt werden darf."""


@dataclass(frozen=True)
class Rule:
    id: int
    kind: str
    pattern: str

    @property
    def kind_label(self) -> str:
        return KINDS[self.kind]


def matches(pattern: str, rel_path: str) -> bool:
    p = pattern.lower()
    r = rel_path.lower()
    if "/" in p:
        return fnmatchcase(r, p) or fnmatchcase("/" + r, p)
    return any(fnmatchcase(segment, p) for segment in r.split("/"))


# --- Dateitypen und Größe ---------------------------------------------------------------

def parse_types(raw: str | None) -> list[str]:
    """„MKV, .mp4 srt“ -> ["mkv", "mp4", "srt"]"""
    items = []
    for part in (raw or "").replace(";", ",").replace("\n", ",").replace(" ", ",").split(","):
        part = part.strip().lstrip(".").lower()
        if not part:
            continue
        if not all(ch.isalnum() or ch in "_-+" for ch in part) or len(part) > 20:
            raise RuleError(f"„{part}“ ist kein gültiger Dateityp. Beispiel: mkv, mp4, srt")
        if part not in items:
            items.append(part)
    if len(items) > MAX_TYPES:
        raise RuleError(f"Bitte höchstens {MAX_TYPES} Dateitypen angeben.")
    return items


def parse_max_size_gb(raw: str | None) -> int | None:
    """„2,5“ (GB) -> Bytes; leer = kein Limit."""
    text = (raw or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        gigabytes = float(text)
    except ValueError:
        raise RuleError("Die maximale Größe muss eine Zahl in GB sein, zum Beispiel 20 oder 2,5.") from None
    if gigabytes <= 0 or gigabytes > 100_000:
        raise RuleError("Die maximale Größe muss größer als 0 sein (oder leer für „kein Limit“).")
    return int(gigabytes * 1024**3)


@dataclass(frozen=True)
class Filter:
    includes: tuple[str, ...] = ()
    excludes: tuple[str, ...] = ()
    types: tuple[str, ...] = ()
    max_size: int | None = None

    def check(self, rel_path: str, size: int) -> tuple[bool, str | None, str | None]:
        """(angenommen?, Grund-Art, Meldung). Arten: exclude, type, size, include."""
        for pattern in self.excludes:
            if matches(pattern, rel_path):
                return False, "exclude", f"Ausgeschlossen durch die Regel „{pattern}“"
        if self.types:
            name = rel_path.rsplit("/", 1)[-1]
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext not in self.types:
                return False, "type", f"Dateityp „{ext or 'ohne Endung'}“ ist nicht in der Liste"
        if self.max_size is not None and size > self.max_size:
            return False, "size", "Größer als die erlaubte Dateigröße"
        if self.includes and not any(matches(p, rel_path) for p in self.includes):
            return False, "include", "Keine Einschluss-Regel passt"
        return True, None, None


# --- Speichern -----------------------------------------------------------------------

def list_rules(conn: sqlite3.Connection) -> list[Rule]:
    rows = conn.execute("SELECT * FROM rules ORDER BY kind DESC, pattern COLLATE NOCASE").fetchall()
    return [Rule(r["id"], r["kind"], r["pattern"]) for r in rows]


def add_rule(conn: sqlite3.Connection, kind: str, pattern: str) -> Rule:
    if kind not in KINDS:
        raise RuleError("Bitte „Einschließen“ oder „Ausschließen“ wählen.")
    pattern = (pattern or "").strip().replace("\\", "/")
    if not pattern:
        raise RuleError("Bitte ein Muster eingeben, zum Beispiel *.mkv oder */Extras/*")
    if len(pattern) > MAX_PATTERN or any(ch in pattern for ch in "\n\r\t"):
        raise RuleError("Das Muster ist ungültig oder zu lang.")
    if conn.execute("SELECT 1 FROM rules WHERE kind = ? AND pattern = ? COLLATE NOCASE", (kind, pattern)).fetchone():
        raise RuleError("Diese Regel gibt es schon.")
    cur = conn.execute("INSERT INTO rules (kind, pattern) VALUES (?, ?)", (kind, pattern))
    conn.commit()
    return Rule(cur.lastrowid, kind, pattern)


def delete_rule(conn: sqlite3.Connection, rule_id: int) -> bool:
    cur = conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
    conn.commit()
    return cur.rowcount > 0


def _get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM client_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _set_setting(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM client_settings WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT INTO client_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def get_types(conn: sqlite3.Connection) -> list[str]:
    return parse_types(_get_setting(conn, "file_types"))


def get_max_size(conn: sqlite3.Connection) -> int | None:
    value = _get_setting(conn, "max_size_bytes")
    return int(value) if value else None


def save_limits(conn: sqlite3.Connection, types_raw: str, max_gb_raw: str) -> None:
    types = parse_types(types_raw)
    max_size = parse_max_size_gb(max_gb_raw)
    _set_setting(conn, "file_types", ",".join(types) if types else None)
    _set_setting(conn, "max_size_bytes", str(max_size) if max_size else None)
    conn.commit()


def current_filter(conn: sqlite3.Connection) -> Filter:
    rules = list_rules(conn)
    return Filter(
        includes=tuple(r.pattern for r in rules if r.kind == "include"),
        excludes=tuple(r.pattern for r in rules if r.kind == "exclude"),
        types=tuple(get_types(conn)),
        max_size=get_max_size(conn),
    )
