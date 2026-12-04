"""Einstellungen aus Umgebungsvariablen."""

import os
from dataclasses import dataclass
from pathlib import Path

VALID_ROLES = ("host", "client")


@dataclass(frozen=True)
class Settings:
    role: str
    config_dir: Path
    data_dir: Path
    # Passwort für die Weboberfläche. Ohne Passwort ist keine Anmeldung möglich.
    admin_password: str | None = None
    # Schlüssel zum Signieren der Login-Cookies. Leer = wird in /config erzeugt.
    secret_key: str | None = None


def load_settings() -> Settings:
    """Liest die Einstellungen aus der Umgebung und prüft ROLE."""
    role = os.environ.get("ROLE", "").strip().lower()
    if role not in VALID_ROLES:
        raise RuntimeError(
            f"Umgebungsvariable ROLE muss 'host' oder 'client' sein, ist aber: {role!r}"
        )
    return Settings(
        role=role,
        config_dir=Path(os.environ.get("CONFIG_DIR", "/config")),
        data_dir=Path(os.environ.get("DATA_DIR", "/data")),
        admin_password=os.environ.get("ADMIN_PASSWORD") or None,
        secret_key=os.environ.get("SECRET_KEY") or None,
    )
