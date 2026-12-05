"""Client: Sync-Engine. Lädt vom Host, was ausgewählt und neu oder geändert ist.

Ablauf eines Laufs:
1. Plan: Dateilisten des Hosts holen, mit Auswahl und Regeln filtern und mit dem lokalen Stand
   vergleichen. Neu, geändert oder lokal verschwunden -> laden. Schon aktuell -> nichts tun.
   Gibt es lokal schon eine Datei ohne Eintrag, wird sie nur übernommen, wenn sie gleich ist.
   Sonst bleibt sie unangetastet (Konflikt), nichts wird überschrieben.
2. Laden: Eine Datei nach der anderen in eine „.part“-Datei, danach Größe und Prüfsumme prüfen und erst
   dann an den Zielort umbenennen. Abgebrochene Downloads werden fortgesetzt (HTTP-Range), aber nur,
   wenn das .part-Stück zur selben Version der Datei gehört.

Geschrieben wird ausschließlich unter dem Zielordner. Pfade vom Host werden misstraut: Alles, was
aus dem Zielordner herausführen würde, wird abgelehnt.
"""

import errno
import json
import logging
import os
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import xxhash

from app.client import connection as conn_mod
from app.client import rules as rules_mod
from app.client import selection as sel_mod
from app.client import syncstore as store
from app.client.connection import describe_error
from app.client.hostapi import CHUNK_SIZE, HostClient, HostError
from app.client.kv import get_setting, set_setting
from app.client.syncstore import FileState, LocalFile
from app.db import connect
from app.host.bandwidth import BandwidthError, Window, local_now, parse_time
from app.host.shares import ShareError, normalize_path

log = logging.getLogger(__name__)

MAX_CONSECUTIVE_FAILURES = 3  # so viele Dateien in Folge dürfen scheitern, dann wird der Lauf abgebrochen
MAX_RESTARTS = 3
INTERVAL_CHOICES = [(0, "Aus (nur von Hand)"), (1, "Jede Stunde"), (3, "Alle 3 Stunden"), (6, "Alle 6 Stunden"),
                    (12, "Alle 12 Stunden"), (24, "Einmal am Tag")]
DUE_CHECK_EVERY = 30.0

# Verhalten bei Dateien, die auf dem Host gelöscht wurden
DELETE_MODES = [("behalten", "Behalten"), ("papierkorb", "In den Papierkorb verschieben"), ("loeschen", "Sofort löschen")]
DEFAULT_TRASH_DAYS = 30
DEFAULT_PAUSE_PCT = 20  # werden mehr Dateien einer Freigabe auf einmal entfernt, pausiert der Lauf
MIN_PAUSE_FILES = 10  # ... aber erst ab so vielen Dateien (bei winzigen Freigaben wäre jeder Fall „viel“)
TRASH_DIR = ".papierkorb"


class SyncError(ValueError):
    """Fehler mit einer Meldung, die dem Benutzer direkt angezeigt werden darf."""


class UnsafePath(ValueError):
    """Ein Pfad vom Host würde aus dem Zielordner herausführen oder ist sonst nicht erlaubt."""


class AuthFailed(Exception):
    """Der Host lehnt den Token ab: der ganze Lauf muss enden."""


class DiskFull(Exception):
    """Zu wenig Platz auf dem Ziel: der ganze Lauf muss enden."""


class _Skip(Exception):
    """Diese Datei jetzt überspringen (kommt beim nächsten Sync wieder dran)."""


class _Retry(Exception):
    """Vorübergehender Fehler: nach kurzer Pause noch einmal versuchen (setzt fort)."""


class _Corrupt(Exception):
    """Die geladenen Daten stimmen nicht (Größe/Prüfsumme)."""


class _FileFailed(Exception):
    """Diese Datei ist gescheitert."""


# --- Einstellungen: Zeitplan und Ziel ----------------------------------------------------

def get_interval_hours(conn) -> float:
    try:
        return float(get_setting(conn, "sync_interval_hours") or 0)
    except ValueError:
        return 0.0


def get_subdir(conn) -> str:
    return get_setting(conn, "target_subdir") or ""


def save_schedule(conn, interval_raw: str, subdir_raw: str) -> None:
    text = (interval_raw or "0").strip().replace(",", ".")
    try:
        interval = float(text)
    except ValueError:
        raise SyncError("Das Zeitintervall ist ungültig.") from None
    if interval < 0 or interval > 24 * 30:
        raise SyncError("Das Zeitintervall ist ungültig.")
    try:
        subdir = normalize_path(subdir_raw)
    except ShareError as exc:
        raise SyncError(f"Unterordner: {exc}") from None
    if any(ch in subdir for ch in "\x00\n\r"):
        raise SyncError("Der Unterordner enthält ungültige Zeichen.")
    set_setting(conn, "sync_interval_hours", f"{interval:g}" if interval else None)
    set_setting(conn, "target_subdir", subdir or None)
    conn.commit()


@dataclass(frozen=True)
class DeleteSettings:
    mode: str = "behalten"
    trash_days: int = DEFAULT_TRASH_DAYS
    pause_pct: int = DEFAULT_PAUSE_PCT


def get_delete_settings(conn) -> DeleteSettings:
    mode = get_setting(conn, "delete_mode")

    def number(key: str, default: int, low: int, high: int) -> int:
        """Unbrauchbare oder unsinnige Werte fallen auf den Standard zurück (nicht auf die Grenze)."""
        try:
            value = int(get_setting(conn, key) or default)
        except ValueError:
            return default
        return value if low <= value <= high else default

    return DeleteSettings(
        mode if mode in dict(DELETE_MODES) else "behalten",
        number("trash_days", DEFAULT_TRASH_DAYS, 1, 3650),
        number("delete_pause_pct", DEFAULT_PAUSE_PCT, 1, 100),
    )


def save_delete_settings(conn, mode: str, trash_days_raw: str, pause_raw: str) -> DeleteSettings:
    if mode not in dict(DELETE_MODES):
        raise SyncError("Bitte eine der drei Möglichkeiten wählen.")

    def number(raw: str, default: int, low: int, high: int, what: str) -> int:
        text = (raw or "").strip()
        if not text:
            return default
        try:
            value = int(text)
        except ValueError:
            raise SyncError(f"{what}: Bitte eine ganze Zahl eingeben.") from None
        if not low <= value <= high:
            raise SyncError(f"{what}: Bitte eine Zahl zwischen {low} und {high} eingeben.")
        return value

    days = number(trash_days_raw, DEFAULT_TRASH_DAYS, 1, 3650, "Aufbewahrung im Papierkorb (Tage)")
    pct = number(pause_raw, DEFAULT_PAUSE_PCT, 1, 100, "Schutz bei vielen Löschungen (Prozent)")
    set_setting(conn, "delete_mode", None if mode == "behalten" else mode)
    set_setting(conn, "trash_days", None if days == DEFAULT_TRASH_DAYS else str(days))
    set_setting(conn, "delete_pause_pct", None if pct == DEFAULT_PAUSE_PCT else str(pct))
    conn.commit()
    return get_delete_settings(conn)


def should_pause(count: int, registered: int, pause_pct: int) -> bool:
    """Schutz: Wären auf einmal auffallend viele Dateien einer Freigabe weg, wird nichts entfernt."""
    return count >= MIN_PAUSE_FILES and count * 100 > pause_pct * max(registered, 1)


# --- Sync-Zeitfenster: automatische Syncs nur zu bestimmten Zeiten ----------------------------------

SyncWindow = Window  # Wochentage + von/bis (auch über Mitternacht), wie beim Bandbreitenlimit des Hosts
WINDOW_KEY = "sync_window"


def get_sync_window(conn) -> SyncWindow | None:
    """Das eingestellte Zeitfenster, oder None (= zu jeder Zeit)."""
    raw = get_setting(conn, WINDOW_KEY)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        days = tuple(sorted({int(d) for d in data["days"] if 0 <= int(d) <= 6}))
        start, end = int(data["start"]), int(data["end"])
    except (ValueError, KeyError, TypeError):
        return None
    if not days or start == end or not (0 <= start < 1440 and 0 <= end < 1440):
        return None
    return SyncWindow(0, days, start, end, 0)


def parse_sync_window(enabled: bool, days, start: str, end: str) -> SyncWindow | None:
    """Prüft die Eingaben. Aus = None. Wirft SyncError mit einer Meldung für den Benutzer."""
    if not enabled:
        return None
    try:
        day_set = sorted({int(d) for d in days})
    except (TypeError, ValueError):
        day_set = []
    if not day_set or any(not 0 <= d <= 6 for d in day_set):
        raise SyncError("Zeitfenster: Bitte mindestens einen Wochentag wählen.")
    try:
        start_min, end_min = parse_time(start), parse_time(end)
    except BandwidthError as exc:
        raise SyncError(f"Zeitfenster: {exc}") from None
    if start_min == end_min:
        raise SyncError("Zeitfenster: „Von“ und „bis“ dürfen nicht gleich sein. Ohne Zeitfenster läuft der Sync jederzeit.")
    return SyncWindow(0, tuple(day_set), start_min, end_min, 0)


def set_sync_window(conn, window: SyncWindow | None) -> None:
    value = None if window is None else json.dumps({"days": list(window.days), "start": window.start_min, "end": window.end_min})
    set_setting(conn, WINDOW_KEY, value)
    conn.commit()


def next_open(window: SyncWindow, after: datetime) -> datetime:
    """Der früheste Zeitpunkt ab `after` (Ortszeit), an dem das Zeitfenster offen ist."""
    if window.matches(after):
        return after
    for offset in range(9):
        day = after + timedelta(days=offset)
        candidate = day.replace(hour=window.start_min // 60, minute=window.start_min % 60, second=0, microsecond=0)
        if candidate > after and window.matches(candidate):
            return candidate
    return after


def resolve_target(data_dir: Path, subdir: str) -> Path:
    """Der Ordner, in den geladen wird. Wird bei Bedarf angelegt und auf Schreibbarkeit geprüft."""
    if not data_dir.is_dir():
        raise SyncError(
            f"Der Zielordner {data_dir} ist nicht vorhanden. Ist er im Stack eingebunden (Volume nach {data_dir})?"
        )
    root = data_dir.resolve()
    target = (root / normalize_path(subdir)).resolve()
    if target != root and not target.is_relative_to(root):
        raise SyncError("Der Unterordner führt aus dem Zielordner heraus.")
    try:
        target.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=target):
            pass
    except OSError as exc:
        raise SyncError(f"In den Zielordner {target} kann nicht geschrieben werden: {exc.strerror or exc}") from None
    return target


# --- Pfade -----------------------------------------------------------------------------

def share_dir_name(name: str) -> str:
    cleaned = "".join("_" if ch in "/\\\x00" else ch for ch in (name or "")).strip().strip(".")
    return cleaned or "Freigabe"


def safe_dest(target_root: Path, share_name: str, rel: str) -> Path:
    """Zielpfad einer Datei. Wirft UnsafePath, wenn der Pfad vom Host nicht sicher ist."""
    if not rel or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        raise UnsafePath("ungültiger Pfad")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise UnsafePath("ungültiger Pfad")
    if parts[-1].endswith(".part"):
        raise UnsafePath("Dateiname endet auf .part (so heißen die Zwischendateien)")
    root = target_root.resolve()
    dest = root / share_dir_name(share_name) / rel
    try:
        parent = dest.parent.resolve()
    except (OSError, RuntimeError):
        raise UnsafePath("Pfad nicht auflösbar") from None
    if parent != root and not parent.is_relative_to(root):
        raise UnsafePath("würde aus dem Zielordner herausführen")
    if dest.is_symlink():
        raise UnsafePath("an dieser Stelle liegt eine Verknüpfung")
    return dest


def _lstat(path: Path):
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


# --- Fortschritt ---------------------------------------------------------------------------

@dataclass
class SyncProgress:
    running: bool = False
    phase: str = ""  # "plan" oder "download"
    cancelling: bool = False
    reason: str = ""
    started_at: str = ""
    checked_files: int = 0
    planned_files: int = 0
    planned_bytes: int = 0
    done_files: int = 0
    done_bytes: int = 0
    failed_files: int = 0
    current: str = ""
    current_size: int = 0
    current_done: int = 0
    speed: float = 0.0  # Bytes pro Sekunde, geglättet

    @property
    def percent(self) -> int:
        return min(100, self.done_bytes * 100 // self.planned_bytes) if self.planned_bytes else 0

    @property
    def eta_seconds(self) -> int | None:
        remaining = self.planned_bytes - self.done_bytes
        return int(remaining / self.speed) if self.speed > 1 and remaining > 0 else None


@dataclass
class Item:
    share_id: int
    share_name: str
    path: str
    size: int
    mtime_ns: int
    hash: str | None
    action: str  # "download", "check" (lokal gibt es schon eine Datei ohne Eintrag) oder "move" (nur umbenannt)
    reason: str
    dest: Path
    source: str | None = None  # bei "move": der bisherige Pfad der Datei (relativ zur Freigabe)

    @property
    def state(self) -> FileState:
        return FileState(self.size, self.mtime_ns, self.hash)


@dataclass
class Removal:
    """Eine Datei, die auf dem Host gelöscht wurde, aber lokal noch liegt."""
    share_id: int
    share_name: str
    path: str
    state: FileState


@dataclass
class Plan:
    items: list[Item] = field(default_factory=list)  # zu laden oder zu prüfen
    moves: list[Item] = field(default_factory=list)  # nur umbenannt: lokal verschieben statt neu laden
    removals: list[Removal] = field(default_factory=list)
    registered: dict[int, int] = field(default_factory=dict)  # Freigabe -> Anzahl der geladenen Dateien


def match_renames(new_items: list[Item], vanished: list[LocalFile]) -> list[LocalFile]:
    """Ordnet neuen Dateien (action „download“, Grund „neu“) lokale Dateien zu, die auf dem Host verschwunden sind
    und zum selben Inhalt gehören: gleiche Größe und gleiche Prüfsumme (hat eine Seite keine, genügt gleiche Größe
    und gleiche Änderungszeit, die beim Umbenennen erhalten bleibt). Jede lokale Datei wird nur einmal zugeordnet.
    Zugeordnete Einträge werden zu „move“. Gibt die nicht zugeordneten verschwundenen Dateien zurück."""
    rows = sorted(vanished, key=lambda r: r.path)
    by_hash: dict[tuple, list[int]] = {}
    by_time: dict[tuple, list[int]] = {}
    for index, row in enumerate(rows):
        if row.state.hash:
            by_hash.setdefault((row.state.size, row.state.hash), []).append(index)
        by_time.setdefault((row.state.size, row.state.mtime_ns), []).append(index)
    used: set[int] = set()

    def take(candidates: list[int] | None, item: Item) -> int | None:
        free = [i for i in candidates or [] if i not in used]
        if not free:
            return None
        name = item.path.rsplit("/", 1)[-1]
        same_name = [i for i in free if rows[i].path.rsplit("/", 1)[-1] == name]
        return (same_name or free)[0]

    for item in sorted((i for i in new_items if i.action == "download" and i.reason == "neu"), key=lambda i: i.path):
        found = take(by_hash.get((item.size, item.hash)), item) if item.hash else None
        if found is None:
            # Ohne Prüfsumme auf einer der Seiten: Größe und Änderungszeit. Haben beide eine, müssen sie gleich sein.
            candidates = [i for i in by_time.get((item.size, item.mtime_ns), [])
                          if not (item.hash and rows[i].state.hash)]
            found = take(candidates, item)
        if found is None:
            continue
        used.add(found)
        item.action, item.reason, item.source = "move", "umbenannt", rows[found].path
    return [r for i, r in enumerate(rows) if i not in used]


def _count_by_share(removals: list[Removal]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for removal in removals:
        counts[removal.share_id] = counts.get(removal.share_id, 0) + 1
    return counts


def _prune_empty_dirs(start: Path, stop: Path) -> None:
    """Entfernt leere Ordner von `start` aufwärts, aber nie `stop` selbst oder etwas darüber."""
    try:
        stop = stop.resolve()
        current = start.resolve()
    except (OSError, RuntimeError):
        return
    while current != stop and current.is_relative_to(stop):
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def purge_trash(trash_root: Path, days: int, now: datetime) -> int:
    """Löscht Papierkorb-Ordner (je Tag einer: JJJJ-MM-TT), die älter als `days` Tage sind. Gibt die Anzahl zurück."""
    if trash_root.is_symlink() or not trash_root.is_dir():
        return 0
    removed = 0
    for child in trash_root.iterdir():
        try:
            day = datetime.strptime(child.name, "%Y-%m-%d").replace(tzinfo=now.tzinfo)
        except ValueError:
            continue  # nichts anfassen, was nicht von uns stammt
        if child.is_symlink() or not child.is_dir():
            continue
        if now - day > timedelta(days=days):
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
    return removed


def _range_start(header: str | None) -> int | None:
    """„bytes 100-199/1000“ -> 100"""
    try:
        return int(header.split()[1].split("-")[0])
    except (AttributeError, IndexError, ValueError):
        return None


class SyncEngine:
    def __init__(
        self,
        config_dir: Path,
        data_dir: Path,
        get_transport: Callable[[], httpx.BaseTransport | None] = lambda: None,
        min_free_bytes: int = 1024**3,
        retry_delays: tuple[float, ...] = (2.0, 5.0, 15.0),
        notifier=None,
    ) -> None:
        self.notifier = notifier  # optional: meldet das Ende eines Laufs aufs Handy
        self.config_dir = config_dir
        self.data_dir = data_dir
        self._get_transport = get_transport
        self.min_free_bytes = min_free_bytes
        self.retry_delays = retry_delays
        self._disk_free: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free
        self._disk_total: Callable[[Path], int] = lambda p: shutil.disk_usage(p).total
        self._local_now: Callable[[], datetime] = local_now  # Ortszeit (Zeitzone TZ), Tests tauschen es aus
        self._window_closed = False

        self._lock = threading.Lock()
        self._progress = SyncProgress()
        self._cancel = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._scheduler: threading.Thread | None = None
        self._base_done = 0
        self._speed_t = 0.0
        self._speed_b = 0
        self._transferred = 0

    # -- Steuerung --

    def status(self) -> SyncProgress:
        with self._lock:
            return replace(self._progress, cancelling=self._cancel.is_set() and self._progress.running)

    def start(self, reason: str = "manuell", confirm_deletions: bool = False) -> bool:
        """`confirm_deletions`: auch dann entfernen, wenn der Schutz bei vielen Löschungen anschlagen würde."""
        if not self._reserve(reason):
            return False
        self._thread = threading.Thread(target=self._run, args=(reason, confirm_deletions), name="sync", daemon=True)
        self._thread.start()
        return True

    def run_once(self, reason: str = "manuell", confirm_deletions: bool = False) -> int:
        """Läuft im aufrufenden Thread (für Tests)."""
        if not self._reserve(reason):
            raise RuntimeError("Es läuft bereits ein Sync.")
        return self._run(reason, confirm_deletions)

    def cancel(self) -> None:
        self._cancel.set()

    def wait(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _reserve(self, reason: str) -> bool:
        with self._lock:
            if self._progress.running:
                return False
            self._cancel.clear()
            self._window_closed = False
            self._base_done = 0
            self._transferred = 0
            self._speed_t = time.monotonic()
            self._speed_b = 0
            self._progress = SyncProgress(
                running=True, phase="plan", reason=reason, started_at=store.format_time(store.utc_now())
            )
            return True

    def _update(self, **fields) -> None:
        with self._lock:
            for key, value in fields.items():
                setattr(self._progress, key, value)

    def _add_bytes(self, count: int) -> None:
        with self._lock:
            p = self._progress
            p.current_done += count
            p.done_bytes = self._base_done + p.current_done
            self._transferred += count
            now = time.monotonic()
            if now - self._speed_t >= 1.0:
                rate = (self._transferred - self._speed_b) / (now - self._speed_t)
                p.speed = rate if p.speed == 0 else 0.6 * p.speed + 0.4 * rate
                self._speed_t, self._speed_b = now, self._transferred

    def _finish_item(self, size: int) -> None:
        with self._lock:
            self._base_done += size
            p = self._progress
            p.done_bytes = self._base_done
            p.current_done = 0
            p.done_files += 1

    # -- Zeitplan --

    def mark_interrupted(self) -> None:
        conn = connect(self.config_dir)
        try:
            store.mark_interrupted(conn)
        finally:
            conn.close()

    def due(self, now: datetime | None = None) -> bool:
        """Ist ein automatischer Sync fällig? Nie vor dem ersten manuellen Sync."""
        now = now or store.utc_now()
        conn = connect(self.config_dir)
        try:
            interval = get_interval_hours(conn)
            if interval <= 0 or conn_mod.get_connection(conn) is None or not sel_mod.list_selections(conn):
                return False
            last = store.last_run(conn)
            window = get_sync_window(conn)
        finally:
            conn.close()
        if window is not None and not window.matches(self._local_now()):
            return False  # außerhalb des Zeitfensters startet nichts von selbst
        if last is None:
            return False
        if last["status"] in (store.INTERRUPTED, store.PAUSED):
            return True
        if last["status"] == store.RUNNING:
            return False
        return now - store.parse_time(last["started_at"]) >= timedelta(hours=interval)

    def next_run_at(self, conn) -> datetime | None:
        interval = get_interval_hours(conn)
        last = store.last_run(conn)
        if interval <= 0 or last is None:
            return None
        due_at = store.parse_time(last["started_at"]) + timedelta(hours=interval)
        if last["status"] in (store.INTERRUPTED, store.PAUSED):
            due_at = store.utc_now()  # geht weiter, sobald es geht
        window = get_sync_window(conn)
        if window is not None:
            now_local = self._local_now()
            local = max(due_at.astimezone(now_local.tzinfo), now_local)
            due_at = next_open(window, local).astimezone(timezone.utc)
        return due_at

    def enforce_window(self) -> bool:
        """Läuft ein automatischer Sync und das Zeitfenster ist zu Ende, wird er angehalten. Er geht im nächsten
        Zeitfenster dort weiter, wo er aufgehört hat. Von Hand gestartete Syncs lässt das Zeitfenster in Ruhe."""
        status = self.status()
        if not status.running or status.cancelling or status.reason == "manuell":
            return False
        conn = connect(self.config_dir)
        try:
            window = get_sync_window(conn)
        finally:
            conn.close()
        if window is None or window.matches(self._local_now()):
            return False
        self._window_closed = True
        self._cancel.set()
        return True

    def start_scheduler(self, first_delay: float = 20.0, tick: float = DUE_CHECK_EVERY) -> None:
        self._stop.clear()
        self._scheduler = threading.Thread(
            target=self._scheduler_loop, args=(first_delay, tick), name="sync-scheduler", daemon=True
        )
        self._scheduler.start()

    def _scheduler_loop(self, first_delay: float, tick: float) -> None:
        if self._stop.wait(first_delay):
            return
        while True:
            try:
                if not self.status().running and self.due():
                    log.info("Automatischer Sync startet.")
                    self.start(reason="Zeitplan")
                elif self.enforce_window():
                    log.info("Sync-Zeitfenster ist zu Ende, der Sync wird angehalten.")
            except Exception:
                log.exception("Fehler im Sync-Zeitplan")
            if self._stop.wait(tick):
                return

    def stop(self) -> None:
        """Beim Herunterfahren: laufenden Sync anhalten (.part-Stücke bleiben zum Fortsetzen)."""
        self._stop.set()
        self._cancel.set()
        for thread in (self._thread, self._scheduler):
            if thread is not None and thread.is_alive():
                thread.join(10)

    def target_info(self, conn) -> dict:
        """Zielordner und freier Platz für die Anzeige."""
        subdir = get_subdir(conn)
        path = self.data_dir / subdir if subdir else self.data_dir
        free = total = None
        for candidate in (path, self.data_dir):
            try:
                free = self._disk_free(candidate)
                total = self._disk_total(candidate)
                break
            except OSError:
                continue
        used_percent = round((total - free) * 100 / total) if total and free is not None and total >= free else None
        return {"path": str(path), "free": free, "total": total, "used_percent": used_percent,
                "exists": self.data_dir.is_dir()}

    # -- Ein Lauf --

    def _run(self, reason: str, confirm_deletions: bool = False) -> int:
        conn = connect(self.config_dir)
        totals = {k: 0 for k in ("planned_files", "planned_bytes", "downloaded_files", "downloaded_bytes",
                                 "adopted_files", "conflicts", "skipped_files", "failed_files",
                                 "moved_files", "removed_files", "paused_files")}
        error: str | None = None
        run_id = store.start_run(conn, self.status().started_at or store.format_time(store.utc_now()), reason)
        try:
            error = self._execute(conn, run_id, totals, confirm_deletions)
        except Exception as exc:  # unerwartet: sauber beenden statt hängen zu bleiben
            log.exception("Sync fehlgeschlagen")
            error = f"Unerwarteter Fehler: {exc}"
        finally:
            if self._cancel.is_set():
                if self._stop.is_set():
                    status = store.INTERRUPTED
                else:
                    status = store.PAUSED if self._window_closed else store.CANCELLED
            else:
                status = store.ERROR if (error or totals["failed_files"]) else store.OK
            if error:
                store.add_event(conn, run_id, "error", "fehler", None, error)
            store.finish_run(conn, run_id, status, totals, error)
            if self.notifier is not None:
                try:
                    self.notifier.sync_finished(status, totals, error)
                except Exception:  # eine Benachrichtigung darf nie den Sync stören
                    log.exception("Benachrichtigung zum Sync fehlgeschlagen")
            conn.close()
            self._update(running=False, phase="", current="", speed=0.0)
        return run_id

    def _execute(self, conn, run_id: int, totals: dict, confirm_deletions: bool = False) -> str | None:
        connection = conn_mod.get_connection(conn)
        if connection is None:
            return "Es ist noch kein Host eingetragen (Einstellungen)."
        selections = sel_mod.list_selections(conn)
        if not selections:
            return "Es ist noch kein Ordner ausgewählt (Durchsuchen)."
        try:
            target_root = resolve_target(self.data_dir, get_subdir(conn))
        except SyncError as exc:
            return str(exc)
        rule_filter = rules_mod.current_filter(conn)
        settings = get_delete_settings(conn)

        try:
            with HostClient(connection, self._get_transport()) as host:
                plan = self._plan(conn, run_id, host, selections, rule_filter, target_root, totals)
                if self._cancel.is_set():
                    return None
                # Umbenannte Dateien werden zuerst lokal verschoben: kostet keinen Download.
                self._do_moves(conn, run_id, plan, target_root, totals)
                items = sorted(plan.items, key=lambda i: (i.share_name.casefold(), i.path.casefold()))
                totals["planned_files"] = len(items)
                totals["planned_bytes"] = sum(i.size for i in items)
                self._update(phase="download", planned_files=len(items), planned_bytes=totals["planned_bytes"])
                error = self._download_all(conn, run_id, host, items, totals)
                if error is None and not self._cancel.is_set():
                    self._do_removals(conn, run_id, plan, settings, target_root, totals, confirm_deletions)
                    self._purge_trash(conn, run_id, target_root, settings)
                return error
        except HostError as exc:
            return str(exc)

    def _plan(self, conn, run_id, host, selections, rule_filter, target_root, totals) -> Plan:
        """Was zu tun ist. `run_id=None`: nur Vorschau, es wird nichts protokolliert."""
        allowed = {s["id"]: s["name"] for s in host.manifest().get("shares", [])}
        plan = Plan()
        noted_old_host = False
        for share_id in dict.fromkeys(s.share_id for s in selections):
            if share_id not in allowed:
                label = next(s.share_name for s in selections if s.share_id == share_id)
                self._note(conn, run_id, "warn", "übersprungen", None,
                           f"Die Freigabe „{label}“ gibt es beim Host nicht mehr oder sie ist nicht freigegeben.")
                totals["skipped_files"] += 1
                continue
            name = allowed[share_id]
            present: set[str] = set()  # alles, was der Host kennt (auch Dateien, die gerade noch nicht fertig sind)
            in_progress: set[tuple[int, int]] = set()  # (Größe, Änderungszeit) der Dateien, die noch nicht fertig sind
            share_items: list[Item] = []
            for entry in host.iter_files(share_id, include_pending=True):
                if self._cancel.is_set():
                    plan.items.extend(share_items)
                    return plan
                if run_id is not None:
                    self._update(checked_files=self._progress.checked_files + 1)
                path = entry["path"]
                present.add(path)
                if not entry.get("ready", True):
                    in_progress.add((entry["size"], entry["mtime_ns"]))
                    continue  # kommt, sobald sie fertig ist; gelöscht ist sie jedenfalls nicht
                if not sel_mod.covers(selections, share_id, path):
                    continue
                if not rule_filter.check(path, entry["size"])[0]:
                    continue
                item = self._decide(conn, run_id, share_id, name, entry, target_root, totals)
                if item is not None:
                    share_items.append(item)

            if not host.pending_listing_supported:
                # Ein älterer Host kann nicht sagen, ob etwas gelöscht oder nur in Arbeit ist: nichts davon erkennen.
                if not noted_old_host:
                    self._note(conn, run_id, "info", "hinweis", None,
                               "Der Host ist älter und kann nicht melden, was gelöscht oder umbenannt wurde. "
                               "Das wird erst nach einem Update des Hosts erkannt.")
                    noted_old_host = True
                plan.items.extend(share_items)
                continue

            local_rows = store.list_local(conn, share_id)
            plan.registered[share_id] = len(local_rows)
            vanished = [r for r in local_rows if r.path not in present
                        and sel_mod.covers(selections, share_id, r.path)
                        and rule_filter.check(r.path, r.state.size)[0]]
            for row in match_renames(share_items, vanished):
                if (row.state.size, row.state.mtime_ns) in in_progress:
                    # Wurde vermutlich gerade umbenannt: der Host berechnet unter dem neuen Namen noch die Prüfsumme.
                    # Erst entscheiden, wenn die neue Datei fertig ist, sonst würde sie neu geladen.
                    continue
                plan.removals.append(Removal(share_id, name, row.path, row.state))
            plan.moves.extend(i for i in share_items if i.action == "move")
            plan.items.extend(i for i in share_items if i.action != "move")
        return plan

    @staticmethod
    def _note(conn, run_id, level, kind, path, message) -> None:
        if run_id is not None:
            store.add_event(conn, run_id, level, kind, path, message)

    # -- Umbenannt, gelöscht --

    def _do_moves(self, conn, run_id, plan: Plan, target_root: Path, totals) -> None:
        """Umbenennung auf dem Host nachvollziehen: lokal verschieben, statt neu zu laden."""
        for item in plan.moves:
            if self._cancel.is_set():
                break
            if self._move_one(conn, run_id, item, target_root):
                totals["moved_files"] += 1
            else:  # geht doch nicht (Datei fehlt, verändert, Ziel belegt): ganz normal laden
                item.action, item.reason, item.source = "download", "neu", None
                plan.items.append(item)
        plan.moves.clear()

    def _move_one(self, conn, run_id, item: Item, target_root: Path) -> bool:
        try:
            src = safe_dest(target_root, item.share_name, item.source)
        except UnsafePath:
            return False
        registered = store.get_local(conn, item.share_id, item.source)
        info, target_info = _lstat(src), _lstat(item.dest)
        if (registered is None or info is None or not stat.S_ISREG(info.st_mode)
                or info.st_size != registered.size or target_info is not None):
            return False
        try:
            item.dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, item.dest)
        except OSError:
            return False
        store.put_local(conn, item.share_id, item.path, item.state)
        store.delete_local(conn, item.share_id, item.source)
        _prune_empty_dirs(src.parent, target_root / share_dir_name(item.share_name))
        store.add_event(conn, run_id, "info", "umbenannt", item.path,
                        f"Auf dem Host umbenannt (vorher: {item.source}). Lokal verschoben, nichts neu geladen.", item.size)
        return True

    def _do_removals(self, conn, run_id, plan: Plan, settings: DeleteSettings, target_root: Path, totals,
                     confirm: bool) -> None:
        """Auf dem Host gelöschte Dateien lokal entfernen, je nach Einstellung in den Papierkorb oder ganz."""
        if settings.mode == "behalten" or not plan.removals:
            return
        by_share: dict[int, list[Removal]] = {}
        for removal in plan.removals:
            by_share.setdefault(removal.share_id, []).append(removal)
        day = store.utc_now().strftime("%Y-%m-%d")
        for share_id, removals in by_share.items():
            registered = plan.registered.get(share_id, 0)
            if not confirm and should_pause(len(removals), registered, settings.pause_pct):
                percent = len(removals) * 100 / max(registered, 1)
                store.add_event(
                    conn, run_id, "warn", "pausiert", None,
                    f"Löschungen pausiert: Beim Host fehlen {len(removals)} von {registered} geladenen Dateien der "
                    f"Freigabe „{removals[0].share_name}“ ({percent:.0f} %), das sind mehr als die erlaubten "
                    f"{settings.pause_pct} %. Es wurde nichts entfernt. Stimmt das so, im Dashboard "
                    "„Trotzdem entfernen“ wählen.")
                totals["paused_files"] += len(removals)
                continue
            for removal in removals:
                if self._cancel.is_set():
                    return
                self._remove_one(conn, run_id, removal, settings, target_root, day, totals)

    def _remove_one(self, conn, run_id, removal: Removal, settings: DeleteSettings, target_root: Path, day: str,
                    totals) -> None:
        forget = lambda: store.delete_local(conn, removal.share_id, removal.path)  # noqa: E731
        try:
            path = safe_dest(target_root, removal.share_name, removal.path)
        except UnsafePath:
            forget()
            return
        info = _lstat(path)
        if info is None:  # lokal schon weg
            forget()
            return
        if not stat.S_ISREG(info.st_mode) or info.st_size != removal.state.size:
            store.add_event(conn, run_id, "warn", "übersprungen", removal.path,
                            "Auf dem Host gelöscht, lokal aber verändert. Die Datei bleibt liegen und wird nicht mehr verwaltet.")
            forget()
            return
        try:
            if settings.mode == "loeschen":
                path.unlink()
                message = "Auf dem Host gelöscht, lokal entfernt."
            else:
                trash_day = target_root / TRASH_DIR / day
                dest = safe_dest(trash_day, removal.share_name, removal.path)
                n = 0
                while _lstat(dest) is not None:  # gleicher Pfad am selben Tag schon im Papierkorb
                    n += 1
                    dest = safe_dest(trash_day, removal.share_name, f"{removal.path}.{n}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(path, dest)
                message = "Auf dem Host gelöscht, in den Papierkorb verschoben."
        except (OSError, UnsafePath) as exc:
            store.add_event(conn, run_id, "warn", "übersprungen", removal.path,
                            f"Konnte nicht entfernt werden: {getattr(exc, 'strerror', None) or exc}")
            return
        forget()
        _prune_empty_dirs(path.parent, target_root / share_dir_name(removal.share_name))
        totals["removed_files"] += 1
        store.add_event(conn, run_id, "info", "entfernt", removal.path, message, removal.state.size)

    def _purge_trash(self, conn, run_id, target_root: Path, settings: DeleteSettings) -> None:
        removed = purge_trash(target_root / TRASH_DIR, settings.trash_days, store.utc_now())
        if removed:
            store.add_event(conn, run_id, "info", "entfernt", None,
                            f"Papierkorb: {removed} Tag(e) älter als {settings.trash_days} Tage endgültig gelöscht.")

    def preview_changes(self) -> dict:
        """Was der nächste Sync umbenennen oder entfernen würde, ohne etwas zu verändern."""
        conn = connect(self.config_dir)
        try:
            connection = conn_mod.get_connection(conn)
            selections = sel_mod.list_selections(conn)
            if connection is None:
                return {"error": "Es ist noch kein Host eingetragen (Einstellungen)."}
            if not selections:
                return {"error": "Es ist noch kein Ordner ausgewählt (Durchsuchen)."}
            try:
                target_root = resolve_target(self.data_dir, get_subdir(conn))
            except SyncError as exc:
                return {"error": str(exc)}
            settings = get_delete_settings(conn)
            totals = {"skipped_files": 0, "failed_files": 0}
            try:
                with HostClient(connection, self._get_transport()) as host:
                    plan = self._plan(conn, None, host, selections, rules_mod.current_filter(conn), target_root, totals)
                    supported = host.pending_listing_supported
            except HostError as exc:
                return {"error": str(exc)}
            paused = []
            for share_id, count in _count_by_share(plan.removals).items():
                registered = plan.registered.get(share_id, 0)
                if should_pause(count, registered, settings.pause_pct):
                    paused.append({"share": next(r.share_name for r in plan.removals if r.share_id == share_id),
                                   "count": count, "registered": registered})
            return {
                "error": None, "supported": supported, "settings": settings, "paused": paused,
                "moves": sorted((i.share_name, i.source, i.path) for i in plan.moves),
                "removals": sorted((r.share_name, r.path) for r in plan.removals),
            }
        finally:
            conn.close()

    def _decide(self, conn, run_id, share_id, name, entry, target_root, totals) -> Item | None:
        path, size, mtime, digest = entry["path"], entry["size"], entry["mtime_ns"], entry.get("hash")
        try:
            dest = safe_dest(target_root, name, path)
        except UnsafePath as exc:
            self._note(conn, run_id, "error", "fehler", path, f"Übersprungen: {exc}")
            totals["failed_files"] += 1
            return None
        local = store.get_local(conn, share_id, path)
        info = _lstat(dest)
        make = lambda action, reason: Item(share_id, name, path, size, mtime, digest, action, reason, dest)  # noqa: E731
        if local is None:
            return make("download", "neu") if info is None else make("check", "lokal schon vorhanden")
        same_version = (local.size, local.mtime_ns) == (size, mtime) and not (local.hash and digest and local.hash != digest)
        if not same_version:
            return make("download", "auf dem Host geändert")
        if info is not None and stat.S_ISREG(info.st_mode) and info.st_size == size:
            return None  # aktuell
        return make("download", "lokal fehlt" if info is None else "lokal verändert")

    def _download_all(self, conn, run_id, host, items: list[Item], totals) -> str | None:
        consecutive = 0
        for item in items:
            if self._cancel.is_set():
                break
            self._update(current=item.path, current_size=item.size, current_done=0)
            try:
                if item.action == "check":
                    outcome = self._check_existing(conn, run_id, item, totals)
                else:
                    outcome = self._download(conn, run_id, host, item, totals)
                if outcome == "cancelled":
                    break
                consecutive = 0
            except _Skip as exc:
                store.add_event(conn, run_id, "warn", "übersprungen", item.path, str(exc))
                totals["skipped_files"] += 1
            except AuthFailed as exc:
                return str(exc)
            except DiskFull as exc:
                return str(exc)
            except (_FileFailed, _Retry, _Corrupt) as exc:
                store.add_event(conn, run_id, "error", "fehler", item.path, str(exc))
                totals["failed_files"] += 1
                self._update(failed_files=totals["failed_files"])
                consecutive += 1
                if consecutive >= MAX_CONSECUTIVE_FAILURES:
                    return f"Abgebrochen: {MAX_CONSECUTIVE_FAILURES} Dateien in Folge sind gescheitert (zuletzt: {exc})."
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    return "Der Speicherplatz auf dem Ziel ist voll."
                store.add_event(conn, run_id, "error", "fehler", item.path, f"Lokaler Fehler: {exc.strerror or exc}")
                totals["failed_files"] += 1
                consecutive += 1
                if consecutive >= MAX_CONSECUTIVE_FAILURES:
                    return f"Abgebrochen: {MAX_CONSECUTIVE_FAILURES} Dateien in Folge sind gescheitert (zuletzt: {exc.strerror or exc})."
            self._finish_item(item.size)
        return None

    # -- Eine Datei übernehmen oder laden --

    def _hash_file(self, path: Path, hasher=None, limit: int | None = None):
        """xxh3-64 einer lokalen Datei (oder ihrer ersten `limit` Bytes). None, wenn abgebrochen wurde."""
        hasher = hasher or xxhash.xxh3_64()
        remaining = limit
        with open(path, "rb") as handle:
            while remaining is None or remaining > 0:
                chunk = handle.read(CHUNK_SIZE if remaining is None else min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                if self._cancel.is_set():
                    return None
                hasher.update(chunk)
                if remaining is not None:
                    remaining -= len(chunk)
        return hasher

    def _check_existing(self, conn, run_id, item: Item, totals) -> str:
        """Lokal liegt schon eine Datei, über die wir nichts wissen: übernehmen, wenn gleich, sonst in Ruhe lassen."""
        info = _lstat(item.dest)
        if info is None or not stat.S_ISREG(info.st_mode):
            store.add_event(conn, run_id, "warn", "konflikt", item.path,
                            "An dieser Stelle liegt keine normale Datei. Nichts wurde geändert.")
            totals["conflicts"] += 1
            return "conflict"
        if info.st_size != item.size:
            store.add_event(conn, run_id, "warn", "konflikt", item.path,
                            f"Lokal gibt es schon eine andere Datei mit diesem Namen ({info.st_size} statt {item.size} Bytes). "
                            "Sie wird nicht überschrieben. Lösche oder benenne sie um, wenn du die Version vom Host willst.")
            totals["conflicts"] += 1
            return "conflict"
        if item.hash:
            hasher = self._hash_file(item.dest)
            if hasher is None:
                return "cancelled"
            if hasher.hexdigest() != item.hash:
                store.add_event(conn, run_id, "warn", "konflikt", item.path,
                                "Lokal gibt es eine gleich große, aber andere Datei mit diesem Namen. Sie wird nicht überschrieben.")
                totals["conflicts"] += 1
                return "conflict"
        store.put_local(conn, item.share_id, item.path, item.state)
        store.add_event(conn, run_id, "info", "übernommen", item.path,
                        "War lokal schon vorhanden und stimmt überein." if item.hash else
                        "War lokal schon vorhanden (gleiche Größe; der Host hat keine Prüfsummen).", item.size)
        totals["adopted_files"] += 1
        return "adopted"

    def _download(self, conn, run_id, host, item: Item, totals) -> str:
        part = item.dest.with_name(item.dest.name + ".part")
        item.dest.parent.mkdir(parents=True, exist_ok=True)
        attempts = restarts = 0
        corrupt_retry = True
        last_error = ""
        while True:
            offset = self._prepare_part(conn, item, part)
            self._check_space(item, offset)
            self._update(current_done=offset)
            try:
                outcome, hasher = self._transfer(host, item, part, offset)
                if outcome == "cancelled":
                    return "cancelled"
                if outcome == "restart":
                    restarts += 1
                    if restarts > MAX_RESTARTS:
                        raise _FileFailed("Der Host liefert die Datei nicht wie erwartet (Fortsetzen nicht möglich).")
                    continue
                if self._commit(conn, item, part, hasher) == "cancelled":
                    return "cancelled"
                store.add_event(conn, run_id, "info", "geladen", item.path, item.reason, item.size)
                totals["downloaded_files"] += 1
                totals["downloaded_bytes"] += item.size
                return "done"
            except httpx.HTTPError as exc:
                last_error = describe_error(exc, host.proxy, host.url)
            except _Retry as exc:
                last_error = str(exc)
            except _Corrupt as exc:
                part.unlink(missing_ok=True)
                if not corrupt_retry:
                    raise _FileFailed(str(exc)) from None
                corrupt_retry = False
                last_error = str(exc)
                continue  # einmal komplett neu laden
            attempts += 1
            if attempts > len(self.retry_delays):
                raise _FileFailed(f"{last_error} (nach {attempts} Versuchen; Teildatei bleibt zum Fortsetzen)")
            if self._cancel.wait(self.retry_delays[attempts - 1]):
                return "cancelled"

    def _prepare_part(self, conn, item: Item, part: Path) -> int:
        """Gibt zurück, ab welchem Byte fortgesetzt wird (0 = von vorn)."""
        want = item.state
        info = _lstat(part)
        offset = 0
        if info is not None:
            if stat.S_ISREG(info.st_mode) and store.get_download(conn, item.share_id, item.path) == want and 0 < info.st_size <= item.size:
                offset = info.st_size
            else:
                part.unlink()
        store.put_download(conn, item.share_id, item.path, want)
        return offset

    def _check_space(self, item: Item, offset: int) -> None:
        needed = item.size - offset
        try:
            free = self._disk_free(item.dest.parent)
        except OSError:
            return
        if free - needed < self.min_free_bytes:
            raise DiskFull(
                f"Zu wenig freier Speicherplatz auf dem Ziel: frei {free // 1024**2} MB, benötigt {needed // 1024**2} MB "
                f"plus {self.min_free_bytes // 1024**2} MB Reserve."
            )

    def _transfer(self, host: HostClient, item: Item, part: Path, offset: int):
        """Lädt (den Rest von) item in part. Gibt (Ergebnis, Hasher) zurück:
        „received“ (Körper vollständig gelesen), „complete“ (Teildatei war schon vollständig),
        „restart“ (von vorn versuchen) oder „cancelled“."""
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        with host.open_file(item.share_id, item.path, headers) as response:
            status = response.status_code
            if status == 401:
                raise AuthFailed("Der Host lehnt den Token ab (falsch oder widerrufen). Bitte in den Einstellungen prüfen.")
            if status == 403:
                raise AuthFailed(conn_mod.LOCATION_DENIED)
            if status == 404:
                raise _Skip("Beim Host nicht (mehr) vorhanden oder noch nicht fertig. Kommt beim nächsten Sync wieder dran.")
            if status == 409:
                raise _Skip("Auf dem Host seit dem letzten Scan geändert. Kommt beim nächsten Sync wieder dran.")
            if status == 416:
                if offset == item.size:
                    return "complete", None
                part.unlink(missing_ok=True)
                return "restart", None
            if status == 429 or status >= 500:
                raise _Retry(f"Der Host antwortete mit HTTP {status}.")
            if status not in (200, 206):
                raise _FileFailed(f"Unerwartete Antwort vom Host (HTTP {status}).")
            seen = response.headers.get("x-file-mtime-ns")
            if seen is not None and seen != str(item.mtime_ns):
                raise _Skip("Auf dem Host geändert, seit die Dateiliste geholt wurde. Kommt beim nächsten Sync wieder dran.")
            if status == 200 and offset:
                offset = 0  # der Host hat „Range“ ignoriert und schickt alles
            elif status == 206 and _range_start(response.headers.get("content-range")) != offset:
                part.unlink(missing_ok=True)
                return "restart", None

            hasher = xxhash.xxh3_64() if item.hash else None
            if offset and hasher is not None and self._hash_file(part, hasher, limit=offset) is None:
                return "cancelled", None
            self._update(current_done=offset)
            with open(part, "ab" if offset else "wb") as handle:
                # Ohne Stückelung: Alles, was angekommen ist, wird sofort geschrieben. So geht bei einem
                # Verbindungsabbruch nichts verloren, was schon da war, und das Fortsetzen lohnt sich.
                for chunk in response.iter_bytes():
                    if self._cancel.is_set():
                        handle.flush()
                        return "cancelled", None
                    handle.write(chunk)
                    if hasher is not None:
                        hasher.update(chunk)
                    self._add_bytes(len(chunk))
                handle.flush()
                os.fsync(handle.fileno())
            return "received", hasher

    def _commit(self, conn, item: Item, part: Path, hasher) -> str:
        """Prüft die fertige Teildatei und legt sie an ihren Platz."""
        size = os.lstat(part).st_size
        if size < item.size:
            raise _Retry("Die Verbindung wurde vorzeitig beendet.")
        if size > item.size:
            raise _Corrupt("Die geladene Datei ist größer als erwartet.")
        if item.hash:
            if hasher is None:
                hasher = self._hash_file(part)
                if hasher is None:
                    return "cancelled"
            if hasher.hexdigest() != item.hash:
                raise _Corrupt("Die Prüfsumme der geladenen Datei stimmt nicht (Übertragungsfehler).")
        os.replace(part, item.dest)
        os.utime(item.dest, ns=(item.mtime_ns, item.mtime_ns))
        store.put_local(conn, item.share_id, item.path, item.state)
        store.delete_download(conn, item.share_id, item.path)
        return "done"
