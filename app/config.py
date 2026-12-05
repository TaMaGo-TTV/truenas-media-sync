"""Einstellungen aus Umgebungsvariablen."""

import os
from dataclasses import dataclass
from pathlib import Path

VALID_ROLES = ("host", "client", "both")


@dataclass(frozen=True)
class Settings:
    role: str
    config_dir: Path
    data_dir: Path
    # Passwort für die Weboberfläche. Ohne Passwort ist keine Anmeldung möglich.
    admin_password: str | None = None
    # Schlüssel zum Signieren der Login-Cookies. Leer = wird in /config erzeugt.
    secret_key: str | None = None
    # Indexer: Pause zwischen automatischen Scans (0 = nur manuell) und ob
    # Prüfsummen (xxhash) berechnet werden.
    scan_interval_hours: float = 24.0
    hash_files: bool = True
    # Änderungserkennung: bei neuen Dateien automatisch scannen, sobald so viele
    # Sekunden Ruhe war (damit ein laufender Upload erst fertig wird).
    watch_changes: bool = True
    watch_settle_seconds: float = 60.0
    # Prüfsummen parallel berechnen: 0 = automatisch (ein Arbeiter je Datenträger/Pool),
    # 1 = alles nacheinander, N = höchstens N gleichzeitig.
    hash_workers: int = 0
    # Client: so viel Platz (GB) muss auf dem Ziel nach einem Download noch frei bleiben.
    min_free_gb: float = 1.0
    # Host: Adresse, unter der Clients (z. B. über das VPN) den Host erreichen. Wird beim neuen Token
    # angezeigt, statt der Adresse aus der Browserzeile.
    public_url: str | None = None
    # Weboberfläche auch aus dem Internet erlauben. Standard: nein, nur Heimnetz/VPN (Schnittstelle /api/ immer).
    ui_allow_public: bool = False
    # Nur bei ROLE=both: Ziel des Clients (der Host liest aus data_dir, der Client schreibt nach target_dir).
    target_dir: Path = Path("/target")
    # True in den beiden Teil-Apps von ROLE=both: zeigt in der Oberfläche den Umschalter Host/Client.
    combined: bool = False


def _parse_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "ja", "on"):
        return True
    if raw in ("0", "false", "no", "nein", "off"):
        return False
    raise RuntimeError(f"Umgebungsvariable {name} muss 1 oder 0 sein, ist aber: {raw!r}")


def _parse_number(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip().replace(",", ".")
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise RuntimeError(f"Umgebungsvariable {name} muss eine Zahl sein, ist aber: {raw!r}") from None
    if value < 0:
        raise RuntimeError(f"Umgebungsvariable {name} darf nicht negativ sein.")
    return value


def load_settings() -> Settings:
    """Liest die Einstellungen aus der Umgebung und prüft ROLE."""
    role = os.environ.get("ROLE", "").strip().lower()
    if role not in VALID_ROLES:
        raise RuntimeError(
            f"Umgebungsvariable ROLE muss 'host', 'client' oder 'both' sein, ist aber: {role!r}"
        )
    return Settings(
        role=role,
        config_dir=Path(os.environ.get("CONFIG_DIR", "/config")),
        data_dir=Path(os.environ.get("DATA_DIR", "/data")),
        admin_password=os.environ.get("ADMIN_PASSWORD") or None,
        secret_key=os.environ.get("SECRET_KEY") or None,
        scan_interval_hours=_parse_number("SCAN_INTERVAL_HOURS", 24.0),
        hash_files=_parse_bool("HASH_FILES", True),
        watch_changes=_parse_bool("WATCH_CHANGES", True),
        watch_settle_seconds=_parse_number("WATCH_SETTLE_SECONDS", 60.0),
        hash_workers=int(_parse_number("HASH_WORKERS", 0)),
        min_free_gb=_parse_number("MIN_FREE_GB", 1.0),
        public_url=(os.environ.get("PUBLIC_URL", "").strip().rstrip("/") or None),
        ui_allow_public=_parse_bool("UI_ALLOW_PUBLIC", False),
        target_dir=Path(os.environ.get("TARGET_DIR", "/target")),
    )
