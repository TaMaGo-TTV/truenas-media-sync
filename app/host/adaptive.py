"""Host: Sendegeschwindigkeit an die Auslastung der Leitung anpassen (Fritz!Box).

Die Fritz!Box meldet über UPnP, wie viele Bytes insgesamt ins Internet gesendet wurden (Zähler). Aus dem Unterschied
zwischen zwei Abfragen ergibt sich der gesamte Upload der letzten Sekunden. Zieht man davon ab, was Media Sync selbst
gesendet hat, bleibt der Upload „der anderen“ (Plex-Streams, eigene Uploads). Media Sync darf dann nur noch den
Rest der Leitung nutzen, abzüglich einer Reserve:

    erlaubt = (Leitung × (1 − Reserve) − Upload der anderen) / Aufschlag

Steigt der Upload der anderen, sinkt das Limit sofort. Fällt er, steigt es langsam wieder. Die Fritz!Box wird nur
gelesen (kein Passwort nötig, nur „Statusinformationen über UPnP übertragen“ muss eingeschaltet sein).
"""

import ipaddress
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from app import netutil
from app.db import connect
from app.host.bandwidth import MB, MIN_LIMIT_BPS, BandwidthError, parse_limit

log = logging.getLogger("mediasync.adaptive")

FRITZ_PORT = 49000
SOAP_PATH = "/igdupnp/control/WANCommonIFC1"
SOAP_ACTION = "urn:schemas-upnp-org:service:WANCommonInterfaceConfig:1#GetAddonInfos"
SOAP_BODY = (
    '<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
    '<u:GetAddonInfos xmlns:u="urn:schemas-upnp-org:service:WANCommonInterfaceConfig:1"/></s:Body></s:Envelope>'
)
POLL_SECONDS = 2.0
MIN_SAMPLE_SECONDS = 0.5  # kürzere Abstände sind zu ungenau
STALE_AFTER = 20.0  # so lange hält die letzte Messung, danach gilt die Mindestgeschwindigkeit
OVERHEAD = 1.05  # Köpfe von TCP/IP und TLS: auf der Leitung ist es etwas mehr, als die App selbst sendet
DECAY_KEEP = 0.7  # wie schnell der Upload der anderen im Mittel wieder fällt (je Messung)
DEFAULT_HOST = "192.168.178.1"
DEFAULT_RESERVE_PCT = 15
DEFAULT_FLOOR_BPS = MB // 2  # 0,5 MB/s: der Sync bleibt immer in Bewegung
KEYS = {
    "enabled": "adaptive_enabled", "host": "adaptive_host", "capacity": "adaptive_capacity_bps",
    "reserve": "adaptive_reserve_pct", "floor": "adaptive_floor_bps",
}


class FritzError(Exception):
    """Fehler mit einer Meldung, die dem Benutzer direkt angezeigt werden darf."""


# --- Einstellungen --------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    host: str = DEFAULT_HOST
    capacity_bps: int = 0  # 0 = aus den Angaben der Fritz!Box (Synchronisationsgeschwindigkeit der Leitung)
    reserve_pct: int = DEFAULT_RESERVE_PCT
    floor_bps: int = DEFAULT_FLOOR_BPS


def parse_host(text: str | None) -> str:
    """Adresse der Fritz!Box: eine Adresse aus dem Heimnetz oder `fritz.box`. Kein Port, kein Pfad."""
    text = (text or "").strip().lower()
    if text == "fritz.box":
        return text
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        raise BandwidthError(
            "Bitte die Adresse der Fritz!Box im Heimnetz angeben, z. B. 192.168.178.1 (oder fritz.box). "
            "Ohne http:// und ohne Port."
        ) from None
    if address.version != 4 or not netutil.is_private_address(text):
        raise BandwidthError("Die Fritz!Box muss eine IPv4-Adresse aus dem Heimnetz haben, z. B. 192.168.178.1.")
    return str(address)


def parse_reserve(text: str | None) -> int:
    text = (text or "").strip().rstrip("%").strip()
    if not text:
        return DEFAULT_RESERVE_PCT
    try:
        value = int(text)
    except ValueError:
        raise BandwidthError("Die Reserve ist eine ganze Zahl in Prozent, z. B. 15.") from None
    if not 0 <= value <= 90:
        raise BandwidthError("Die Reserve muss zwischen 0 und 90 Prozent liegen.")
    return value


def parse_floor(text: str | None) -> int:
    bps = parse_limit(text)
    return bps if bps else DEFAULT_FLOOR_BPS


def load_settings(conn: sqlite3.Connection) -> Settings:
    rows = {r["key"]: r["value"] for r in conn.execute(
        f"SELECT key, value FROM host_settings WHERE key IN ({','.join('?' * len(KEYS))})", list(KEYS.values()))}

    def number(key: str, default: int) -> int:
        try:
            return int(rows[KEYS[key]])
        except (KeyError, ValueError):
            return default

    host = rows.get(KEYS["host"], DEFAULT_HOST)
    try:
        host = parse_host(host)
    except BandwidthError:
        host = DEFAULT_HOST
    return Settings(
        enabled=rows.get(KEYS["enabled"]) == "1",
        host=host,
        capacity_bps=max(0, number("capacity", 0)),
        reserve_pct=min(90, max(0, number("reserve", DEFAULT_RESERVE_PCT))),
        floor_bps=max(MIN_LIMIT_BPS, number("floor", DEFAULT_FLOOR_BPS)),
    )


def save_settings(conn: sqlite3.Connection, enabled: bool, host: str, capacity: str, reserve: str, floor: str) -> Settings:
    values = {
        "enabled": "1" if enabled else "0",
        "host": parse_host(host),
        "capacity": str(parse_limit(capacity)),
        "reserve": str(parse_reserve(reserve)),
        "floor": str(parse_floor(floor)),
    }
    for key, value in values.items():
        conn.execute(
            "INSERT INTO host_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (KEYS[key], value),
        )
    conn.commit()
    return load_settings(conn)


# --- Fritz!Box lesen ------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class LineInfo:
    sent_bytes: int  # Zähler: alles, was die Fritz!Box seit ihrem Start ins Internet gesendet hat
    wrap: int | None  # Zähler läuft bei diesem Wert über (32 Bit), None = 64 Bit
    line_up_bps: int | None  # Upload-Geschwindigkeit der Leitung in Byte/s (Angabe der Fritz!Box)


def _number(text: str, tag: str) -> int | None:
    match = re.search(rf"<{tag}>\s*(\d+)\s*</{tag}>", text)
    return int(match.group(1)) if match else None


def parse_line_info(text: str) -> LineInfo:
    sent = _number(text, "NewX_AVM_DE_TotalBytesSent64")
    wrap = None
    if sent is None:
        sent = _number(text, "NewTotalBytesSent")
        wrap = 2**32
    if sent is None:
        raise FritzError("Die Antwort der Fritz!Box enthält keinen Zähler für den Upload. Ist es wirklich eine Fritz!Box?")
    bits = _number(text, "NewX_AVM_DE_Layer1UpstreamMaxBitRate64") or _number(text, "NewLayer1UpstreamMaxBitRate")
    return LineInfo(sent, wrap, bits // 8 if bits else None)


def fetch_line_info(host: str, transport: httpx.BaseTransport | None = None, timeout: float = 3.0) -> LineInfo:
    """Fragt die Fritz!Box einmal ab."""
    headers = {"Content-Type": 'text/xml; charset="utf-8"', "SoapAction": SOAP_ACTION}
    try:
        with httpx.Client(base_url=f"http://{host}:{FRITZ_PORT}", timeout=timeout, transport=transport) as http:
            response = http.post(SOAP_PATH, content=SOAP_BODY, headers=headers)
    except httpx.TimeoutException:
        raise FritzError(f"Die Fritz!Box unter {host} antwortet nicht (Zeitüberschreitung).") from None
    except httpx.HTTPError:
        raise FritzError(
            f"Die Fritz!Box unter {host} ist nicht erreichbar. Stimmt die Adresse? Sie muss im Heimnetz liegen."
        ) from None
    if response.status_code != 200:
        raise FritzError(
            f"Die Fritz!Box antwortet mit HTTP {response.status_code}. In der Fritz!Box unter Heimnetz → Netzwerk → "
            "Netzwerkeinstellungen → Heimnetzfreigaben „Statusinformationen über UPnP übertragen“ einschalten."
        )
    return parse_line_info(response.text)


# --- Rechnen --------------------------------------------------------------------------------------------------------

def target_bps(capacity_bps: float, reserve_pct: int, other_bps: float, floor_bps: int) -> int:
    """Was Media Sync höchstens senden darf (Nutzdaten in Byte/s). Nie unter der Mindestgeschwindigkeit."""
    budget = capacity_bps * (1 - reserve_pct / 100)
    return max(int(floor_bps), int((budget - other_bps) / OVERHEAD))


def smooth_other(previous: float, now_value: float) -> float:
    """Steigt der Upload der anderen, gilt das sofort. Fällt er, sinkt der Schätzwert nur nach und nach."""
    if now_value >= previous:
        return now_value
    return previous * DECAY_KEEP + now_value * (1 - DECAY_KEEP)


class Monitor:
    """Liest regelmäßig die Fritz!Box und berechnet daraus das erlaubte Tempo. `cap_bps()` liefert es dem Throttle."""

    def __init__(self, config_dir: Path, throttle, fetch: Callable[[str], LineInfo] = fetch_line_info,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.config_dir = config_dir
        self.throttle = throttle
        self.fetch = fetch
        self._clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.settings = Settings()
        self._reset()

    def _reset(self) -> None:
        self._prev: tuple[float, int, int] | None = None  # Zeit, Zähler der Fritz!Box, Zähler von Media Sync
        self._other_est = 0.0
        self._target: int | None = None
        self._last_ok: float | None = None
        self._error: str | None = None
        self._rates: dict = {}

    # -- Abfrage durch den Throttle --

    def cap_bps(self) -> int | None:
        """None = keine Anpassung. Sonst das erlaubte Tempo. Fehlt eine frische Messung, gilt die Mindestgeschwindigkeit."""
        with self._lock:
            if not self.settings.enabled:
                return None
            fresh = self._last_ok is not None and self._clock() - self._last_ok <= STALE_AFTER
            if fresh and self._target is not None:
                return self._target
            return self.settings.floor_bps

    def snapshot(self) -> dict:
        with self._lock:
            age = None if self._last_ok is None else self._clock() - self._last_ok
            return {
                "enabled": self.settings.enabled, "host": self.settings.host,
                "ok": age is not None and age <= STALE_AFTER and self._error is None,
                "error": self._error, "age": age, "target": self._target,
                "floor": self.settings.floor_bps, **self._rates,
            }

    # -- Messen --

    def _load(self) -> Settings:
        try:
            conn = connect(self.config_dir)
            try:
                return load_settings(conn)
            finally:
                conn.close()
        except sqlite3.Error:
            return self.settings

    def poll_once(self) -> None:
        settings = self._load()
        with self._lock:
            changed = settings.enabled != self.settings.enabled or settings.host != self.settings.host
            self.settings = settings
            if not settings.enabled or changed:
                self._reset()
            if not settings.enabled:
                return
        try:
            info = self.fetch(settings.host)
        except FritzError as exc:
            with self._lock:
                self._error = str(exc)
            return
        now = self._clock()
        own_total = self.throttle.total_bytes
        with self._lock:
            self._error = None
            prev, self._prev = self._prev, (now, info.sent_bytes, own_total)
            if prev is None or now - prev[0] < MIN_SAMPLE_SECONDS:
                if prev is not None:
                    self._prev = prev  # zu kurz: beim nächsten Mal mit der älteren Messung rechnen
                return
            seconds = now - prev[0]
            delta = info.sent_bytes - prev[1]
            if delta < 0 and info.wrap:
                delta += info.wrap
            if delta < 0:  # Zähler wurde zurückgesetzt (z. B. Neustart der Fritz!Box)
                return
            total = delta / seconds
            own = (own_total - prev[2]) / seconds
            other = max(0.0, total - own * OVERHEAD)
            self._other_est = smooth_other(self._other_est, other)
            capacity = settings.capacity_bps or info.line_up_bps
            if not capacity:
                self._error = "Die Fritz!Box nennt keine Leitungsgeschwindigkeit. Bitte unten die Leitung selbst eintragen."
                return
            self._target = target_bps(capacity, settings.reserve_pct, self._other_est, settings.floor_bps)
            self._last_ok = now
            self._rates = {"total": total, "own": own, "other": other, "other_est": self._other_est,
                           "capacity": capacity}

    # -- Hintergrund --

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="fritz-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.wait(POLL_SECONDS):
            try:
                self.poll_once()
            except Exception:  # der Hintergrunddienst darf nie ausfallen
                log.exception("Abfrage der Fritz!Box fehlgeschlagen")
