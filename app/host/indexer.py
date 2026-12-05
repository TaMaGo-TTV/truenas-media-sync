"""Indexer: scannt die Freigaben und merkt sich Pfad, Größe, Änderungszeit und Prüfsumme.

Ablauf eines Laufs:
1. Scan: Alle Freigaben durchlaufen (nur Metadaten, schnell). Neue Dateien werden
   eingetragen, geänderte (Größe oder Änderungszeit anders) bekommen ihre Prüfsumme
   zurückgesetzt, verschwundene Dateien werden entfernt.
2. Prüfsummen: Alle Dateien ohne Prüfsumme bekommen eine (xxhash). Das liest die
   Dateien komplett und kann beim ersten Mal sehr lange dauern. Es lässt sich
   abbrechen und macht beim nächsten Lauf genau dort weiter.

Die App liest nur. Auf die Host-Daten wird nie geschrieben.
"""

import logging
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import xxhash

from app.db import connect
from app.host import shares as shares_mod
from app.host.shares import Share, ShareError
from app.host.watcher import ChangeTracker, Watcher

log = logging.getLogger(__name__)

BATCH = 500  # Dateien pro Datenbank-Schritt
CHUNK = 4 * 1024 * 1024  # so viel wird auf einmal gelesen und geprüft
COMMIT_EVERY = 1.0  # Sekunden zwischen Zwischenspeicherungen beim Hashen
MAX_ERRORS_SHOWN = 5
PAUSE_AFTER_CANCEL = 600.0  # Sekunden ohne automatische Scans, nachdem der Benutzer abbricht
DUE_CHECK_EVERY = 60.0  # so oft wird geprüft, ob der Zeitplan einen Scan verlangt
# Clients bekommen eine Datei erst, wenn sie so lange unverändert ist (sonst wird evtl. noch hochgeladen)
READY_MIN_AGE_SECONDS = 120
MAX_HASH_WORKERS = 4
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"  # immer UTC

# Status eines Laufs
RUNNING = "running"
OK = "ok"
ERROR = "fehler"
CANCELLED = "abgebrochen"  # vom Benutzer gestoppt
INTERRUPTED = "unterbrochen"  # Neustart/Update mitten im Lauf


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime(TIME_FORMAT)


def parse_time(text: str) -> datetime:
    return datetime.strptime(text, TIME_FORMAT).replace(tzinfo=timezone.utc)


# --- Dateien finden und hashen -------------------------------------------------

def iter_files(
    root: Path,
    cancelled: Callable[[], bool],
    on_error: Callable[[str], None],
) -> Iterator[tuple[str, int, int]]:
    """Liefert (relativer Pfad, Größe, Änderungszeit in ns) aller normalen Dateien.

    Übersprungen werden versteckte Namen (Punkt am Anfang) und Symlinks.
    """
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if cancelled():
                        return
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            info = entry.stat(follow_symlinks=False)
                            rel = os.path.relpath(entry.path, root).replace(os.sep, "/")
                            yield rel, info.st_size, info.st_mtime_ns
                    except OSError as exc:
                        on_error(f"{entry.path}: {exc.strerror or exc}")
        except OSError as exc:
            on_error(f"{folder}: {exc.strerror or exc}")


def hash_file(path: Path, cancelled: Callable[[], bool]) -> str | None:
    """xxh3-64 der Datei als Hex-Text. None, wenn zwischendurch abgebrochen wurde."""
    digest = xxhash.xxh3_64()
    with open(path, "rb") as handle:
        while chunk := handle.read(CHUNK):
            if cancelled():
                return None
            digest.update(chunk)
    return digest.hexdigest()


def ready_filter(hash_files: bool, now_ns: int | None = None) -> tuple[str, list]:
    """SQL-Bedingung (Tabelle `f`) für Dateien, die Clients laden dürfen.

    Fertig = seit mindestens READY_MIN_AGE_SECONDS unverändert und, falls Prüfsummen
    eingeschaltet sind, mit Prüfsumme.
    """
    now_ns = time.time_ns() if now_ns is None else now_ns
    cutoff = now_ns - READY_MIN_AGE_SECONDS * 1_000_000_000
    sql = "f.mtime_ns <= ?"
    if hash_files:
        sql += " AND f.hash IS NOT NULL"
    return sql, [cutoff]


# --- Abfragen für die Oberfläche -----------------------------------------------

def totals(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT COUNT(*) AS files, COALESCE(SUM(size), 0) AS bytes, "
        "COALESCE(SUM(hash IS NOT NULL), 0) AS hashed FROM files"
    ).fetchone()
    return {"files": row["files"], "bytes": row["bytes"], "hashed": row["hashed"]}


def share_totals(conn: sqlite3.Connection) -> dict[int, dict]:
    rows = conn.execute(
        "SELECT share_id, COUNT(*) AS files, COALESCE(SUM(size), 0) AS bytes, "
        "COALESCE(SUM(hash IS NOT NULL), 0) AS hashed FROM files GROUP BY share_id"
    ).fetchall()
    return {
        r["share_id"]: {"files": r["files"], "bytes": r["bytes"], "hashed": r["hashed"]}
        for r in rows
    }


def _baseline_done(conn: sqlite3.Connection, share_id: int) -> bool:
    row = conn.execute("SELECT 1 FROM host_settings WHERE key = ?", (f"baseline_share_{share_id}",)).fetchone()
    return row is not None


def _set_baseline_done(conn: sqlite3.Connection, share_id: int) -> None:
    conn.execute(
        "INSERT INTO host_settings (key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE SET value = '1'",
        (f"baseline_share_{share_id}",),
    )
    conn.commit()


def last_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()


# --- Der Indexer selbst --------------------------------------------------------

@dataclass
class Progress:
    """Momentaufnahme für die Oberfläche."""

    running: bool = False
    phase: str = ""  # "scan" oder "hash"
    cancelling: bool = False
    share: str = ""
    current: str = ""
    files_seen: int = 0
    bytes_seen: int = 0
    hash_done: int = 0
    hash_total: int = 0
    started_at: str = ""
    reason: str = ""


class Indexer:
    def __init__(
        self,
        config_dir: Path,
        data_dir: Path,
        hash_files: bool = True,
        interval_hours: float = 24.0,
        watch_changes: bool = True,
        settle_seconds: float = 60.0,
        hash_workers: int = 0,
        notifier=None,
    ) -> None:
        self.notifier = notifier  # optional: meldet fehlgeschlagene Scans aufs Handy
        self.config_dir = config_dir
        self.data_dir = data_dir
        self.hash_files = hash_files
        self.interval_hours = interval_hours
        self.watch_changes = watch_changes
        self.hash_workers = hash_workers
        self.tracker = ChangeTracker(settle_seconds)
        self.watcher: Watcher | None = None
        self._pause_until = 0.0
        self._has_scanned = False

        self._lock = threading.Lock()
        self._progress = Progress()
        self._cancel = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._scheduler: threading.Thread | None = None

    # -- Steuerung --

    def status(self) -> Progress:
        with self._lock:
            return replace(self._progress, cancelling=self._cancel.is_set() and self._progress.running)

    def start(self, share_ids: set[int] | None = None, reason: str = "manuell") -> bool:
        """Startet einen Lauf im Hintergrund. False, wenn schon einer läuft.

        share_ids: nur diese Freigaben scannen (None = alle).
        """
        if not self._reserve(reason):
            return False
        self._thread = threading.Thread(
            target=self._run, args=(share_ids, reason), name="indexer", daemon=True
        )
        self._thread.start()
        return True

    def run_once(self, share_ids: set[int] | None = None, reason: str = "manuell") -> int:
        """Läuft im aufrufenden Thread (für Tests). Gibt die Lauf-Nummer zurück."""
        if not self._reserve(reason):
            raise RuntimeError("Es läuft bereits ein Scan.")
        return self._run(share_ids, reason)

    def cancel(self) -> None:
        """Vom Benutzer gewünscht: Lauf stoppen und eine Weile nicht automatisch neu starten."""
        self._pause_until = time.monotonic() + PAUSE_AFTER_CANCEL
        self._cancel.set()

    def wait(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _reserve(self, reason: str = "manuell") -> bool:
        with self._lock:
            if self._progress.running:
                return False
            self._cancel.clear()
            self._pause_until = 0.0
            self._progress = Progress(
                running=True, phase="scan", started_at=format_time(utc_now()), reason=reason
            )
            return True

    def _update(self, **fields) -> None:
        with self._lock:
            for key, value in fields.items():
                setattr(self._progress, key, value)

    # -- Zeitplan --

    def mark_interrupted(self) -> None:
        """Läufe, die beim Beenden noch liefen, als unterbrochen kennzeichnen."""
        conn = connect(self.config_dir)
        try:
            conn.execute(
                "UPDATE scan_runs SET status = ?, finished_at = ? WHERE status = ?",
                (INTERRUPTED, format_time(utc_now()), RUNNING),
            )
            conn.commit()
        finally:
            conn.close()

    def due(self, now: datetime | None = None) -> bool:
        """Ist ein automatischer Scan fällig?

        Nie vor dem ersten manuellen Scan, damit nichts Schweres ungefragt startet.
        """
        if self.interval_hours <= 0:
            return False
        now = now or utc_now()
        conn = connect(self.config_dir)
        try:
            if not shares_mod.list_shares(conn):
                return False
            last = last_run(conn)
        finally:
            conn.close()
        if last is None:
            return False
        if last["status"] == INTERRUPTED:
            return True
        if last["status"] == RUNNING:
            return False
        return now - parse_time(last["started_at"]) >= timedelta(hours=self.interval_hours)

    def start_scheduler(self, first_delay: float = 20.0, tick: float = 5.0) -> None:
        """Startet Zeitplan und (falls eingeschaltet) die Überwachung auf neue Dateien."""
        self._stop.clear()
        if self.watch_changes and self.watcher is None:
            self.watcher = Watcher(self._share_roots, self.tracker)
        if self.watcher is not None:
            self.watcher.start()
        self._scheduler = threading.Thread(
            target=self._scheduler_loop, args=(first_delay, tick), name="scan-scheduler", daemon=True
        )
        self._scheduler.start()

    def _share_roots(self) -> list[tuple[int, Path]]:
        """Freigaben mit ihrem echten Ordner (für die Überwachung)."""
        conn = connect(self.config_dir)
        try:
            shares = shares_mod.list_shares(conn)
        finally:
            conn.close()
        roots = []
        for share in shares:
            try:
                roots.append((share.id, shares_mod.resolve_dir(self.data_dir, share.path)))
            except ShareError:
                continue
        return roots

    def refresh_watcher(self) -> None:
        """Nach Änderungen an den Freigaben: Überwachung neu aufbauen."""
        if self.watcher is not None:
            self.watcher.refresh()

    def _ever_scanned(self) -> bool:
        if not self._has_scanned:
            conn = connect(self.config_dir)
            try:
                self._has_scanned = last_run(conn) is not None
            finally:
                conn.close()
        return self._has_scanned

    def _auto_tick(self, last_due_check: float, now: float | None = None) -> float:
        """Ein Durchgang des Zeitplans. Gibt den Zeitpunkt der letzten Fälligkeitsprüfung zurück."""
        now = time.monotonic() if now is None else now
        if self.status().running or now < self._pause_until:
            return last_due_check

        if self.watch_changes and self.tracker.has_settled():
            if not self._ever_scanned():
                self.tracker.clear()  # der erste Scan ist immer manuell
                return last_due_check
            ids = self.tracker.take_settled()
            names = {s.id: s.name for s in self._shares()}
            label = ", ".join(sorted(names[i] for i in ids if i in names))
            if label:
                log.info("Neue oder geänderte Dateien in: %s", label)
                self.start(share_ids=ids, reason=f"Änderung in: {label}")
            return last_due_check

        if now - last_due_check >= DUE_CHECK_EVERY:
            if self.due():
                log.info("Automatischer Scan startet.")
                self.start(reason="Zeitplan")
            return now
        return last_due_check

    def _shares(self) -> list[Share]:
        conn = connect(self.config_dir)
        try:
            return shares_mod.list_shares(conn)
        finally:
            conn.close()

    def _scheduler_loop(self, first_delay: float, tick: float) -> None:
        if self._stop.wait(first_delay):
            return
        last_due_check = -DUE_CHECK_EVERY
        while True:
            try:
                last_due_check = self._auto_tick(last_due_check)
            except Exception:
                log.exception("Fehler im Scan-Zeitplan")
            if self._stop.wait(tick):
                return

    def watch_status(self, conn: sqlite3.Connection) -> dict:
        """Für die Oberfläche: Zustand der Änderungserkennung und wartende Freigaben."""
        names = {s.id: s.name for s in shares_mod.list_shares(conn)}
        pending = [
            {"name": names.get(share_id, "?"), "seconds": int(seconds)}
            for share_id, seconds in self.tracker.pending().items()
        ]
        watcher = self.watcher
        return {
            "enabled": self.watch_changes,
            "mode": watcher.mode if watcher else "inaktiv",
            "message": watcher.message if watcher else "",
            "watched": watcher.watched if watcher else 0,
            "settle_seconds": int(self.tracker.settle_seconds),
            "pending": sorted(pending, key=lambda p: p["name"]),
        }

    def stop(self) -> None:
        """Beim Herunterfahren: laufenden Scan anhalten (wird später fortgesetzt)."""
        self._stop.set()
        self._cancel.set()
        if self.watcher is not None:
            self.watcher.stop()
        for thread in (self._thread, self._scheduler):
            if thread is not None and thread.is_alive():
                thread.join(10)

    # -- Ein Lauf --

    def _run(self, share_ids: set[int] | None = None, reason: str = "manuell") -> int:
        conn = connect(self.config_dir)
        run_id = 0
        errors: list[str] = []
        stats = {"new": 0, "changed": 0, "removed": 0, "hashed": 0}
        try:
            started = self.status().started_at or format_time(utc_now())
            run_id = conn.execute(
                "INSERT INTO scan_runs (started_at, status, reason) VALUES (?, ?, ?)",
                (started, RUNNING, reason),
            ).lastrowid
            conn.commit()
            try:
                scope = share_ids  # None = alle Freigaben
                while True:
                    for share in shares_mod.list_shares(conn):
                        if self._cancel.is_set():
                            break
                        if scope is not None and share.id not in scope:
                            continue
                        self._scan_share(conn, run_id, share, stats, errors)
                    if self._cancel.is_set():
                        break
                    if self.hash_files:
                        self._hash_phase(conn, stats, errors)
                    if self._cancel.is_set():
                        break
                    # Währenddessen neue Dateien entdeckt? Dann gleich diese Freigaben nachscannen.
                    more = self.tracker.take_settled() if self.watch_changes else set()
                    if not more:
                        break
                    scope = more
            except Exception as exc:  # unerwartet: Lauf sauber beenden statt hängen zu bleiben
                log.exception("Scan fehlgeschlagen")
                errors.append(f"Unerwarteter Fehler: {exc}")

            if self._cancel.is_set():
                status = INTERRUPTED if self._stop.is_set() else CANCELLED
            else:
                status = ERROR if errors else OK
            progress = self.status()
            conn.execute(
                "UPDATE scan_runs SET finished_at = ?, status = ?, files_seen = ?, new_files = ?, "
                "changed_files = ?, removed_files = ?, hashed = ?, error = ? WHERE id = ?",
                (
                    format_time(utc_now()),
                    status,
                    progress.files_seen,
                    stats["new"],
                    stats["changed"],
                    stats["removed"],
                    stats["hashed"],
                    "\n".join(errors[:MAX_ERRORS_SHOWN]) or None,
                    run_id,
                ),
            )
            conn.commit()
            if status == ERROR and self.notifier is not None:
                try:
                    self.notifier.scan_failed(errors)
                except Exception:  # eine Benachrichtigung darf nie den Scan stören
                    log.exception("Benachrichtigung zum Scan fehlgeschlagen")
        finally:
            conn.close()
            self._update(running=False, phase="", share="", current="")
        return run_id

    def _scan_share(
        self, conn: sqlite3.Connection, run_id: int, share: Share, stats: dict, errors: list[str]
    ) -> None:
        self._update(phase="scan", share=share.name, current="")
        # Meldungen von vor dem Scan sind damit erledigt; spätere (während des Scans) bleiben.
        self.tracker.forget(share.id)
        try:
            root = shares_mod.resolve_dir(self.data_dir, share.path)
        except ShareError as exc:
            errors.append(f"{share.name}: {exc}")
            return

        problems: list[str] = []
        batch: list[tuple[str, int, int]] = []
        seen = 0
        # Der erste vollständige Scan einer Freigabe ist die Ausgangslage: Diese Dateien sind nicht „neu“.
        baseline = not _baseline_done(conn, share.id)
        try:
            for item in iter_files(root, self._cancel.is_set, problems.append):
                batch.append(item)
                seen += 1
                with self._lock:
                    self._progress.files_seen += 1
                    self._progress.bytes_seen += item[1]
                if len(batch) >= BATCH:
                    self._flush(conn, share.id, run_id, batch, stats, baseline)
                    batch = []
            if batch:
                self._flush(conn, share.id, run_id, batch, stats, baseline)
        except sqlite3.IntegrityError:
            conn.rollback()
            errors.append(f"{share.name}: wurde während des Scans entfernt.")
            return
        if self._cancel.is_set():
            return

        if problems:
            errors.append(
                f"{share.name}: {len(problems)} Ordner/Dateien nicht lesbar, z. B. {problems[0]}. "
                "Es wurde nichts aus dem Index gelöscht."
            )
            return
        known = conn.execute(
            "SELECT COUNT(*) FROM files WHERE share_id = ?", (share.id,)
        ).fetchone()[0]
        if seen == 0 and known > 0:
            # Schutz: Ein leerer Ordner statt der erwarteten Dateien deutet auf einen
            # fehlenden Mount hin. Dann nichts löschen.
            errors.append(
                f"{share.name}: Ordner ist leer, obwohl {known} Dateien bekannt waren "
                "(Laufwerk eingebunden?). Es wurde nichts aus dem Index gelöscht."
            )
            return
        cur = conn.execute(
            "DELETE FROM files WHERE share_id = ? AND seen_run != ?", (share.id, run_id)
        )
        conn.commit()
        stats["removed"] += cur.rowcount
        if baseline:
            _set_baseline_done(conn, share.id)

    def _flush(
        self,
        conn: sqlite3.Connection,
        share_id: int,
        run_id: int,
        batch: list[tuple[str, int, int]],
        stats: dict,
        baseline: bool = False,
    ) -> None:
        marks = ",".join("?" * len(batch))
        existing = {
            row["path"]: (row["size"], row["mtime_ns"])
            for row in conn.execute(
                f"SELECT path, size, mtime_ns FROM files WHERE share_id = ? AND path IN ({marks})",
                [share_id, *(path for path, _, _ in batch)],
            )
        }
        new, changed, same = [], [], []
        added_at = None if baseline else format_time(utc_now())
        for path, size, mtime in batch:
            old = existing.get(path)
            if old is None:
                new.append((share_id, path, size, mtime, run_id, added_at))
            elif old != (size, mtime):
                changed.append((size, mtime, run_id, share_id, path))
            else:
                same.append((run_id, share_id, path))
        conn.executemany(
            "INSERT INTO files (share_id, path, size, mtime_ns, seen_run, added_at) VALUES (?, ?, ?, ?, ?, ?)", new
        )
        # Geändert: Prüfsumme zurücksetzen, sie wird neu berechnet.
        conn.executemany(
            "UPDATE files SET size = ?, mtime_ns = ?, hash = NULL, seen_run = ? "
            "WHERE share_id = ? AND path = ?",
            changed,
        )
        conn.executemany(
            "UPDATE files SET seen_run = ? WHERE share_id = ? AND path = ?", same
        )
        conn.commit()
        stats["new"] += len(new)
        stats["changed"] += len(changed)

    def _device_of(self, share: Share) -> int | None:
        """Kennung des Datenträgers (Pool), auf dem die Freigabe liegt."""
        try:
            return os.stat(self.data_dir / share.path).st_dev
        except OSError:
            return None

    def _hash_buckets(self, conn: sqlite3.Connection) -> list[list[int]]:
        """Freigaben mit offenen Prüfsummen, gruppiert je Datenträger.

        Verschiedene Datenträger lesen sich gegenseitig nicht aus, deshalb können sie
        gleichzeitig arbeiten. Zwei Arbeiter auf derselben Platte würden sich nur im Weg stehen.
        """
        open_ids = {
            row[0] for row in conn.execute("SELECT DISTINCT share_id FROM files WHERE hash IS NULL")
        }
        by_device: dict[int | None, list[int]] = {}
        for share in shares_mod.list_shares(conn):
            if share.id in open_ids:
                by_device.setdefault(self._device_of(share), []).append(share.id)
        buckets = list(by_device.values())
        limit = self.hash_workers if self.hash_workers > 0 else MAX_HASH_WORKERS
        limit = max(1, min(limit, MAX_HASH_WORKERS))
        if len(buckets) > limit:  # mehr Datenträger als erlaubte Arbeiter: zusammenlegen
            merged: list[list[int]] = [[] for _ in range(limit)]
            for index, bucket in enumerate(buckets):
                merged[index % limit].extend(bucket)
            buckets = merged
        if self.hash_workers == 1 and len(buckets) > 1:
            buckets = [[share_id for bucket in buckets for share_id in bucket]]
        return buckets

    def _hash_phase(self, conn: sqlite3.Connection, stats: dict, errors: list[str]) -> None:
        total = conn.execute("SELECT COUNT(*) FROM files WHERE hash IS NULL").fetchone()[0]
        self._update(phase="hash", share="", current="", hash_done=0, hash_total=total)
        buckets = self._hash_buckets(conn)
        skipped = 0
        if len(buckets) <= 1:
            skipped = self._hash_worker(conn, buckets[0] if buckets else [], stats)
        else:
            results: list[int] = []

            def work(share_ids: list[int]) -> None:
                worker_conn = connect(self.config_dir)
                try:
                    results.append(self._hash_worker(worker_conn, share_ids, stats))
                except Exception as exc:
                    log.exception("Prüfsummen-Arbeiter fehlgeschlagen")
                    errors.append(f"Prüfsummen: unerwarteter Fehler: {exc}")
                finally:
                    worker_conn.close()

            threads = [
                threading.Thread(target=work, args=(ids,), name=f"hash-{i}", daemon=True)
                for i, ids in enumerate(buckets)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            skipped = sum(results)
        if skipped:
            errors.append(
                f"{skipped} Dateien konnten nicht geprüft werden (fehlend, nicht lesbar oder "
                "währenddessen geändert). Sie kommen beim nächsten Scan erneut dran."
            )

    def _hash_worker(self, conn: sqlite3.Connection, share_ids: list[int], stats: dict) -> int:
        """Berechnet die offenen Prüfsummen der angegebenen Freigaben. Gibt die Zahl der
        übersprungenen Dateien zurück."""
        if not share_ids:
            return 0
        marks = ",".join("?" * len(share_ids))
        last_id = 0
        last_commit = time.monotonic()
        skipped = 0
        while not self._interrupted():
            rows = conn.execute(
                "SELECT f.id, f.path, f.size, f.mtime_ns, s.path AS share_path "
                "FROM files f JOIN shares s ON s.id = f.share_id "
                f"WHERE f.hash IS NULL AND f.id > ? AND f.share_id IN ({marks}) "
                "ORDER BY f.id LIMIT 200",
                (last_id, *share_ids),
            ).fetchall()
            if not rows:
                break
            for row in rows:
                if self._interrupted():
                    break
                last_id = row["id"]
                self._update(current=row["path"])
                full = self.data_dir / row["share_path"] / row["path"]
                digest = self._hash_if_unchanged(full, row["size"], row["mtime_ns"])
                with self._lock:
                    self._progress.hash_done += 1
                if digest is None:
                    if not self._cancel.is_set():
                        skipped += 1
                    continue
                conn.execute("UPDATE files SET hash = ? WHERE id = ?", (digest, row["id"]))
                with self._lock:
                    stats["hashed"] += 1
                if time.monotonic() - last_commit >= COMMIT_EVERY:
                    conn.commit()
                    last_commit = time.monotonic()
        conn.commit()
        return skipped

    def _interrupted(self) -> bool:
        """Abbruch gewünscht, oder neue Dateien warten darauf, erfasst zu werden?"""
        return self._cancel.is_set() or (self.watch_changes and self.tracker.has_settled())

    def _hash_if_unchanged(self, path: Path, size: int, mtime_ns: int) -> str | None:
        """Prüfsumme nur, wenn die Datei noch so aussieht wie beim Scan (davor und danach)."""
        try:
            before = os.lstat(path)
            if not stat.S_ISREG(before.st_mode) or (before.st_size, before.st_mtime_ns) != (size, mtime_ns):
                return None
            digest = hash_file(path, self._cancel.is_set)
            if digest is None:
                return None
            after = os.lstat(path)
            if (after.st_size, after.st_mtime_ns) != (size, mtime_ns):
                return None
            return digest
        except OSError:
            return None
