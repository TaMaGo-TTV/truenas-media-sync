"""Host: Bandbreitenlimit für Downloads, mit Zeitfenstern (z. B. tagsüber langsamer, nachts schneller).

Das Limit gilt für alle Clients zusammen, denn die Leitung (Upload) ist eine einzige. Es wird beim Senden der
Dateien durchgesetzt (`ThrottledFileResponse`), der Geschwindigkeitstest ist davon ausgenommen.
"""

import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import anyio
from starlette.responses import FileResponse

from app.db import connect

MB = 1024 * 1024  # wie im Geschwindigkeitstest: 1 MB/s = 1024 × 1024 Byte/s
MIN_LIMIT_BPS = int(0.05 * MB)  # darunter laufen die Verbindungen der Clients in Zeitüberschreitungen
MAX_LIMIT_MBS = 100_000
MAX_WINDOWS = 20
DAY_NAMES = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
DEFAULT_KEY = "bandwidth_default_bps"
POLICY_TTL = 5.0  # so lange wird die Einstellung zwischengespeichert (Speichern setzt sie sofort zurück)
SPEED_WINDOW = 5.0  # Sekunden für die angezeigte aktuelle Geschwindigkeit


class BandwidthError(ValueError):
    """Fehler mit einer Meldung, die dem Benutzer direkt angezeigt werden darf."""


def local_now() -> datetime:
    """Jetzt in der Zeitzone des Containers (Variable TZ), wie bei den Zeitanzeigen."""
    try:
        zone = ZoneInfo(os.environ.get("TZ") or "UTC")
    except Exception:
        zone = timezone.utc
    return datetime.now(zone)


@dataclass(frozen=True)
class Window:
    id: int
    days: tuple[int, ...]
    start_min: int
    end_min: int
    limit_bps: int  # 0 = unbegrenzt

    @property
    def label(self) -> str:
        if self.days == tuple(range(7)):
            days = "täglich"
        elif self.days == (0, 1, 2, 3, 4):
            days = "Mo–Fr"
        elif self.days == (5, 6):
            days = "Sa–So"
        else:
            days = ", ".join(DAY_NAMES[d] for d in self.days)
        return f"{days} {format_minutes(self.start_min)}–{format_minutes(self.end_min)}"

    def matches(self, now: datetime) -> bool:
        minute = now.hour * 60 + now.minute
        today = now.weekday()
        if self.start_min < self.end_min:
            return today in self.days and self.start_min <= minute < self.end_min
        # über Mitternacht: gilt ab dem Starttag bis zum Morgen danach
        yesterday = (today - 1) % 7
        return (today in self.days and minute >= self.start_min) or (yesterday in self.days and minute < self.end_min)


@dataclass(frozen=True)
class Active:
    limit_bps: int | None  # None = unbegrenzt
    source: str  # „Standard“ oder die Bezeichnung des Zeitfensters
    adaptive: bool = False  # True: das Limit kommt aus der Anpassung an die Auslastung der Fritz!Box


def format_minutes(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_time(text: str) -> int:
    try:
        hours, minutes = (text or "").strip().split(":")
        hours, minutes = int(hours), int(minutes)
    except ValueError:
        raise BandwidthError("Bitte die Uhrzeit als HH:MM angeben, z. B. 22:00.") from None
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        raise BandwidthError("Bitte eine gültige Uhrzeit angeben (00:00 bis 23:59).")
    return hours * 60 + minutes


def parse_limit(text: str | None) -> int:
    """„2,5“ (MB/s) -> Byte/s. Leer oder 0 = unbegrenzt."""
    text = (text or "").strip().replace(",", ".")
    if not text:
        return 0
    try:
        mbs = float(text)
    except ValueError:
        raise BandwidthError("Bitte das Limit als Zahl in MB/s angeben, z. B. 2,5 (0 = unbegrenzt).") from None
    if mbs != mbs or mbs in (float("inf"), float("-inf")):
        raise BandwidthError("Bitte eine gültige Zahl angeben.")
    if mbs < 0:
        raise BandwidthError("Das Limit darf nicht negativ sein.")
    if mbs == 0:
        return 0
    if mbs > MAX_LIMIT_MBS:
        raise BandwidthError(f"Das Limit darf höchstens {MAX_LIMIT_MBS:,} MB/s sein.".replace(",", "."))
    bps = int(mbs * MB)
    if bps < MIN_LIMIT_BPS:
        raise BandwidthError("Das Limit ist zu niedrig (mindestens 0,05 MB/s), sonst laufen die Downloads in Zeitüberschreitungen.")
    return bps


def to_mbs(bps: int) -> str:
    """Byte/s -> „2,5“ (für Anzeige und Eingabefeld)."""
    value = bps / MB
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def to_mbit(bps: int) -> str:
    return f"{bps * 8 / 1_000_000:.0f}"


# --- Speicherung --------------------------------------------------------------------------------------------------

def get_default(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM host_settings WHERE key = ?", (DEFAULT_KEY,)).fetchone()
    try:
        return max(0, int(row["value"])) if row else 0
    except ValueError:
        return 0


def set_default(conn: sqlite3.Connection, text: str | None) -> int:
    bps = parse_limit(text)
    conn.execute(
        "INSERT INTO host_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (DEFAULT_KEY, str(bps)),
    )
    conn.commit()
    return bps


def _window(row: sqlite3.Row) -> Window:
    days = tuple(sorted(int(d) for d in row["days"].split(",") if d.strip().isdigit() and 0 <= int(d) <= 6))
    return Window(row["id"], days, row["start_min"], row["end_min"], row["limit_bps"])


def list_windows(conn: sqlite3.Connection) -> list[Window]:
    return [_window(r) for r in conn.execute("SELECT * FROM bandwidth_windows ORDER BY id")]


def add_window(conn: sqlite3.Connection, days, start: str, end: str, limit: str | None) -> Window:
    try:
        day_set = sorted({int(d) for d in days})
    except (TypeError, ValueError):
        raise BandwidthError("Bitte mindestens einen Wochentag wählen.") from None
    if not day_set or any(not 0 <= d <= 6 for d in day_set):
        raise BandwidthError("Bitte mindestens einen Wochentag wählen.")
    start_min, end_min = parse_time(start), parse_time(end)
    if start_min == end_min:
        raise BandwidthError("„Von“ und „bis“ dürfen nicht gleich sein. Für den ganzen Tag nimm das Standardlimit.")
    limit_bps = parse_limit(limit)
    if len(list_windows(conn)) >= MAX_WINDOWS:
        raise BandwidthError(f"Mehr als {MAX_WINDOWS} Zeitfenster sind nicht möglich.")
    cur = conn.execute(
        "INSERT INTO bandwidth_windows (days, start_min, end_min, limit_bps) VALUES (?, ?, ?, ?)",
        (",".join(map(str, day_set)), start_min, end_min, limit_bps),
    )
    conn.commit()
    return _window(conn.execute("SELECT * FROM bandwidth_windows WHERE id = ?", (cur.lastrowid,)).fetchone())


def remove_window(conn: sqlite3.Connection, window_id: int) -> bool:
    cur = conn.execute("DELETE FROM bandwidth_windows WHERE id = ?", (window_id,))
    conn.commit()
    return cur.rowcount > 0


def active_limit(default_bps: int, windows: list[Window], now: datetime) -> Active:
    """Das jetzt geltende Limit: das erste passende Zeitfenster, sonst das Standardlimit."""
    for window in windows:
        if window.matches(now):
            return Active(window.limit_bps or None, window.label)
    return Active(default_bps or None, "Standard")


# --- Durchsetzen --------------------------------------------------------------------------------------------------

class Policy:
    """Liest die Einstellungen aus der Datenbank (kurz zwischengespeichert)."""

    def __init__(self, config_dir: Path, now: Callable[[], datetime] = local_now, clock=time.monotonic) -> None:
        self.config_dir = config_dir
        self._now = now
        self._clock = clock
        self._loaded_at: float | None = None
        self._data: tuple[int, list[Window]] = (0, [])
        self._lock = threading.Lock()

    def invalidate(self) -> None:
        with self._lock:
            self._loaded_at = None

    def _load(self) -> tuple[int, list[Window]]:
        with self._lock:
            now = self._clock()
            if self._loaded_at is None or now - self._loaded_at >= POLICY_TTL:
                try:
                    conn = connect(self.config_dir)
                    try:
                        self._data = (get_default(conn), list_windows(conn))
                    finally:
                        conn.close()
                except sqlite3.Error:
                    pass  # Datenbank kurz nicht lesbar: die letzte bekannte Einstellung gilt weiter
                self._loaded_at = now
            return self._data

    def current(self) -> Active:
        default_bps, windows = self._load()
        return active_limit(default_bps, windows, self._now())


class Throttle:
    """Ein gemeinsames Tempolimit für alle Downloads. Jeder Block bekommt einen Platz in der Warteschlange."""

    def __init__(self, policy: Policy, clock: Callable[[], float] = time.monotonic, adaptive=None) -> None:
        self.policy = policy
        self.adaptive = adaptive  # optional: Monitor aus adaptive.py (Anpassung an die Auslastung)
        self._clock = clock
        self._lock = threading.Lock()
        self._next = 0.0
        self._sent: deque[tuple[float, int]] = deque()
        self.total_bytes = 0  # alles, was seit dem Start gesendet wurde (für die Auslastungsrechnung)

    def effective(self) -> Active:
        """Das jetzt wirklich geltende Limit: das feste (Standard/Zeitfenster) und, falls niedriger, das angepasste."""
        base = self.policy.current()
        cap = self.adaptive.cap_bps() if self.adaptive is not None else None
        if cap is not None and (base.limit_bps is None or cap < base.limit_bps):
            return Active(cap, base.source, adaptive=True)
        return base

    def reserve(self, nbytes: int) -> float:
        """Meldet `nbytes` zum Senden an und gibt zurück, wie viele Sekunden vorher zu warten sind."""
        limit = self.effective().limit_bps
        now = self._clock()
        with self._lock:
            self.total_bytes += nbytes
            self._sent.append((now, nbytes))
            while self._sent and now - self._sent[0][0] > SPEED_WINDOW:
                self._sent.popleft()
            if not limit:
                self._next = now
                return 0.0
            start = max(now, self._next)
            self._next = start + nbytes / limit
            return start - now

    def speed(self) -> float:
        """Zuletzt gesendet, in Byte/s (Mittel der letzten Sekunden)."""
        now = self._clock()
        with self._lock:
            while self._sent and now - self._sent[0][0] > SPEED_WINDOW:
                self._sent.popleft()
            return sum(n for _, n in self._sent) / SPEED_WINDOW


class ThrottledFileResponse(FileResponse):
    """Wie FileResponse (mit Range), aber jeder Block wartet auf seinen Platz im gemeinsamen Limit.

    `on_finish(gesendete_bytes, vollstaendig)` wird am Ende aufgerufen (auch wenn der Empfänger abbricht), in einem
    eigenen Thread, damit das Schreiben in die Datenbank die Übertragung nicht bremst."""

    def __init__(self, *args, throttle: Throttle | None = None, on_finish=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.throttle = throttle
        self.on_finish = on_finish

    async def __call__(self, scope, receive, send) -> None:
        throttle = self.throttle
        sent = 0
        complete = False

        async def paced(message) -> None:
            nonlocal sent, complete
            if message["type"] != "http.response.body":
                return await send(message)
            body = message.get("body") or b""
            if body and throttle is not None:
                delay = throttle.reserve(len(body))
                if delay > 0:
                    await anyio.sleep(delay)
            await send(message)
            sent += len(body)
            if not message.get("more_body", False):
                complete = True

        # Starlettes FileResponse merkt nicht, wenn der Empfänger auflegt (uvicorn verwirft die Daten dann still).
        # Ohne das liefe die Übertragung bis zum Ende weiter und würde das gemeinsame Limit blockieren.
        failure: list[Exception] = []

        async with anyio.create_task_group() as group:

            async def stream() -> None:
                try:
                    await FileResponse.__call__(self, scope, receive, paced)
                except OSError:
                    pass  # Empfänger weg (neuere ASGI-Server melden das so)
                except Exception as exc:
                    failure.append(exc)
                finally:
                    group.cancel_scope.cancel()

            async def listen_for_disconnect() -> None:
                while True:
                    if (await receive())["type"] == "http.disconnect":
                        break
                group.cancel_scope.cancel()

            group.start_soon(stream)
            group.start_soon(listen_for_disconnect)

        try:
            if failure:
                raise failure[0]
        finally:
            if self.on_finish is not None and (sent or complete):
                with anyio.CancelScope(shield=True):  # auch nach einem Abbruch noch eintragen
                    try:
                        await anyio.to_thread.run_sync(self.on_finish, sent, complete)
                    except Exception:  # das Protokoll darf nie eine Übertragung stören
                        pass
