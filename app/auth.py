"""Login für die Weboberfläche (beide Rollen): Admin-Passwort aus der Umgebung."""

import hmac
import logging
import secrets
import time
from collections.abc import Callable

from fastapi import Request

from app.config import Settings

log = logging.getLogger(__name__)

SECRET_FILE = "secret_key"


class NotAuthenticated(Exception):
    """Wird geworfen, wenn eine Seite ohne Anmeldung aufgerufen wird."""


def require_login(request: Request) -> None:
    if not request.session.get("auth"):
        raise NotAuthenticated()


def check_password(settings: Settings, given: str) -> bool:
    """Vergleicht in konstanter Zeit. Ohne gesetztes Passwort immer False."""
    if not settings.admin_password:
        return False
    return hmac.compare_digest(
        given.encode("utf-8"), settings.admin_password.encode("utf-8")
    )


def resolve_secret_key(settings: Settings) -> str:
    """SECRET_KEY aus der Umgebung, sonst aus /config/secret_key (wird erzeugt).

    Lässt sich nichts speichern, gilt ein Schlüssel nur bis zum Neustart.
    """
    if settings.secret_key:
        return settings.secret_key
    path = settings.config_dir / SECRET_FILE
    try:
        if path.exists():
            existing = path.read_text().strip()
            if existing:
                return existing
        settings.config_dir.mkdir(parents=True, exist_ok=True)
        key = secrets.token_hex(32)
        path.write_text(key)
        path.chmod(0o600)
        return key
    except OSError:
        log.warning(
            "Konnte %s nicht speichern - Anmeldungen gelten nur bis zum Neustart.", path
        )
        return secrets.token_hex(32)


class LoginLimiter:
    """Bremst Raten: nach `max_failures` Fehlversuchen pro IP `lock_seconds` Sperre."""

    def __init__(
        self,
        max_failures: int = 5,
        lock_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.lock_seconds = lock_seconds
        self._clock = clock
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}

    def is_locked(self, key: str) -> bool:
        until = self._locked_until.get(key)
        if until is None:
            return False
        if self._clock() >= until:
            del self._locked_until[key]
            self._failures.pop(key, None)
            return False
        return True

    def register_failure(self, key: str) -> None:
        count = self._failures.get(key, 0) + 1
        self._failures[key] = count
        if count >= self.max_failures:
            self._locked_until[key] = self._clock() + self.lock_seconds

    def register_success(self, key: str) -> None:
        self._failures.pop(key, None)
        self._locked_until.pop(key, None)
