"""Client: Verbindung zum Host speichern und testen."""

import json
import sqlite3
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

import httpx

TIMEOUT = httpx.Timeout(10.0, connect=5.0)
USER_AGENT = "media-sync-client"
MAX_TOKEN_LENGTH = 200


class SettingsError(ValueError):
    """Fehler mit einer Meldung, die dem Benutzer direkt angezeigt werden darf."""


# --- Eingaben prüfen ---------------------------------------------------------------

def normalize_url(raw: str) -> str:
    """Macht aus der Eingabe eine saubere Basisadresse, z. B. http://192.168.178.69:8088."""
    raw = (raw or "").strip()
    if not raw:
        raise SettingsError("Bitte die Adresse des Hosts eingeben.")
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parts = urlsplit(raw)
        parts.port  # prüft die Portnummer
    except ValueError:
        raise SettingsError("Die Adresse ist ungültig. Beispiel: http://192.168.178.69:8088") from None
    if parts.scheme not in ("http", "https"):
        raise SettingsError("Die Adresse muss mit http:// oder https:// beginnen.")
    if not parts.hostname:
        raise SettingsError("In der Adresse fehlt der Rechnername oder die IP-Adresse.")
    if parts.username or parts.password:
        raise SettingsError(
            "Zugangsdaten gehören nicht in die Adresse. Den Token trägst du im Feld darunter ein."
        )
    path = parts.path
    if "/api" in path:  # wer „…/api/health“ einfügt, meint die Basisadresse davor
        path = path[: path.index("/api")]
    return urlunsplit((parts.scheme, parts.netloc, path.rstrip("/"), "", ""))


def clean_token(raw: str | None) -> str:
    token = (raw or "").strip()
    if any(ch.isspace() for ch in token):
        raise SettingsError("Der Token darf keine Leerzeichen oder Zeilenumbrüche enthalten.")
    if len(token) > MAX_TOKEN_LENGTH:
        raise SettingsError("Der Token ist zu lang. Bitte nur den Token einfügen.")
    return token


# --- Speichern -----------------------------------------------------------------------

@dataclass(frozen=True)
class Connection:
    id: int
    url: str
    token: str
    updated_at: str
    tested_at: str | None
    test_ok: bool | None
    test_message: str | None
    info: dict = field(default_factory=dict)

    @property
    def token_hint(self) -> str:
        return self.token[-4:]


def _from_row(row: sqlite3.Row) -> Connection:
    try:
        info = json.loads(row["test_info"]) if row["test_info"] else {}
    except ValueError:
        info = {}
    return Connection(
        id=row["id"],
        url=row["url"],
        token=row["token"],
        updated_at=row["updated_at"],
        tested_at=row["tested_at"],
        test_ok=None if row["test_ok"] is None else bool(row["test_ok"]),
        test_message=row["test_message"],
        info=info,
    )


def get_connection(conn: sqlite3.Connection) -> Connection | None:
    row = conn.execute("SELECT * FROM host_connections ORDER BY id LIMIT 1").fetchone()
    return _from_row(row) if row else None


def save_connection(conn: sqlite3.Connection, url: str, token: str) -> Connection:
    """Speichert Adresse und Token. Ein leerer Token behält den bisherigen."""
    url = normalize_url(url)
    token = clean_token(token)
    existing = get_connection(conn)
    if existing is None:
        if not token:
            raise SettingsError("Bitte den Token eintragen. Du bekommst ihn beim Host unter „Clients“.")
        conn.execute("INSERT INTO host_connections (url, token) VALUES (?, ?)", (url, token))
    else:
        conn.execute(
            "UPDATE host_connections SET url = ?, token = ?, updated_at = datetime('now'), "
            "tested_at = NULL, test_ok = NULL, test_message = NULL, test_info = NULL WHERE id = ?",
            (url, token or existing.token, existing.id),
        )
    conn.commit()
    return get_connection(conn)


def delete_connection(conn: sqlite3.Connection) -> bool:
    cur = conn.execute("DELETE FROM host_connections")
    conn.commit()
    return cur.rowcount > 0


# --- Testen --------------------------------------------------------------------------

@dataclass
class TestResult:
    __test__ = False  # kein pytest-Testfall trotz des Namens

    ok: bool
    message: str
    info: dict = field(default_factory=dict)


def store_result(conn: sqlite3.Connection, result: TestResult) -> None:
    conn.execute(
        "UPDATE host_connections SET tested_at = datetime('now'), test_ok = ?, test_message = ?, "
        "test_info = ?",
        (int(result.ok), result.message, json.dumps(result.info) if result.info else None),
    )
    conn.commit()


def describe_error(exc: Exception) -> str:
    """Übersetzt einen Verbindungsfehler in eine verständliche Meldung."""
    text = str(exc).lower()
    if isinstance(exc, httpx.TimeoutException):
        return (
            f"Keine Antwort innerhalb von {int(TIMEOUT.read)} Sekunden. Stimmt die Adresse, läuft der Host, "
            "und ist das VPN verbunden?"
        )
    if "certificate" in text or "ssl" in text or "tls" in text:
        return "Das Sicherheitszertifikat des Hosts ist nicht vertrauenswürdig oder passt nicht zur Adresse."
    if "name or service not known" in text or "nodename nor servname" in text or "name resolution" in text or "getaddrinfo" in text:
        return "Der Name in der Adresse konnte nicht gefunden werden. Bitte Schreibweise und Netzwerk prüfen."
    if "refused" in text:
        return "Der Host hat die Verbindung abgelehnt. Unter dieser Adresse und diesem Port läuft nichts. Stimmt der Port?"
    if "unreachable" in text or "no route" in text:
        return "Der Host ist von hier aus nicht erreichbar (anderes Netzwerk? VPN nicht verbunden?)."
    if isinstance(exc, (httpx.InvalidURL, httpx.UnsupportedProtocol)):
        return "Die Adresse ist ungültig."
    return f"Verbindung fehlgeschlagen: {exc}"


def _json(response: httpx.Response):
    try:
        return response.json()
    except ValueError:
        return None


def run_test(url: str, token: str, transport: httpx.BaseTransport | None = None) -> TestResult:
    """Prüft nacheinander: Host erreichbar, richtiger Rollentyp, Token gültig, Dateiliste abrufbar."""
    try:
        with httpx.Client(
            base_url=url,
            timeout=TIMEOUT,
            transport=transport,
            headers={"User-Agent": USER_AGENT},
        ) as http:
            return _run_steps(http, token)
    except httpx.HTTPError as exc:
        return TestResult(False, describe_error(exc))


def _run_steps(http: httpx.Client, token: str) -> TestResult:
    auth = {"Authorization": f"Bearer {token}"}

    health = http.get("/api/health")
    if 300 <= health.status_code < 400:
        return TestResult(False, "Die Adresse leitet weiter. Bitte die endgültige Adresse eintragen (z. B. mit https://).")
    data = _json(health)
    if health.status_code != 200 or not isinstance(data, dict) or data.get("status") != "ok":
        return TestResult(
            False,
            f"Unter dieser Adresse antwortet kein Media-Sync-Host (HTTP {health.status_code}). "
            "Stimmt die Adresse und der Port?",
        )
    if data.get("role") != "host":
        return TestResult(False, "Diese Adresse gehört zu einem Client, nicht zu einem Host.")
    host_version = str(data.get("version", "?"))

    me = http.get("/api/me", headers=auth)
    if me.status_code == 401:
        return TestResult(False, "Der Host lehnt den Token ab: falsch, widerrufen oder von einem anderen Host.")
    if me.status_code == 429:
        return TestResult(False, "Zu viele Fehlversuche. Bitte eine Minute warten und es dann noch einmal versuchen.")
    me_data = _json(me)
    if me.status_code != 200 or not isinstance(me_data, dict):
        return TestResult(False, f"Der Host antwortete unerwartet (HTTP {me.status_code} bei der Anmeldung).")

    manifest = http.get("/api/manifest", headers=auth)
    manifest_data = _json(manifest)
    if manifest.status_code != 200 or not isinstance(manifest_data, dict):
        return TestResult(
            False,
            f"Die Anmeldung klappt, aber die Dateiliste ist nicht abrufbar (HTTP {manifest.status_code}).",
        )

    shares = [
        {
            "id": s.get("id"),
            "name": s.get("name"),
            "files": s.get("files", 0),
            "bytes": s.get("bytes", 0),
            "pending": s.get("pending", 0),
        }
        for s in manifest_data.get("shares", [])
    ]
    info = {
        "host_version": host_version,
        "client_name": me_data.get("client"),
        "scanning": bool(manifest_data.get("scanning")),
        "shares": shares,
    }
    who = f"Verbunden als „{info['client_name']}“ mit Host (Version {host_version})."
    if not shares:
        return TestResult(True, who + " Diesem Client ist beim Host noch keine Freigabe zugewiesen.", info)
    count = len(shares)
    return TestResult(True, f"{who} {count} Freigabe{'n' if count != 1 else ''} sichtbar.", info)
