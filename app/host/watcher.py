"""Erkennt neue und geänderte Dateien in den Freigaben (Dateisystem-Überwachung).

Zwei Teile:
- ChangeTracker: merkt sich, in welcher Freigabe sich etwas getan hat, und meldet sie erst
  als „fertig“, wenn eine Weile Ruhe war (ein Upload ist dann abgeschlossen) oder eine
  Höchstzeit abgelaufen ist (damit ein Dauer-Upload den Scan nicht ewig blockiert).
- Watcher: Hintergrund-Thread, der das Dateisystem beobachtet und den ChangeTracker füttert.
  Klappt die Überwachung nicht (z. B. Limit erreicht), wird stattdessen regelmäßig abgefragt.

Die Überwachung sieht Änderungen, die über dieses System laufen (Samba/SMB, NFS, Apps auf
dem Server). Änderungen am Dateisystem „von unten“ (zfs receive, Rollback) sieht sie nicht;
dafür bleibt der Scan im Intervall als Sicherheitsnetz.
"""

import logging
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from watchfiles import watch

log = logging.getLogger(__name__)

DEBOUNCE_MS = 2000  # Ereignisse so lange sammeln, bis kurz Ruhe ist
RUST_TIMEOUT_MS = 2000  # so oft wird geprüft, ob die Überwachung enden soll
POLL_DELAY_MS = 60_000  # Abfrage-Modus: so oft wird der Ordnerbaum verglichen
RETRY_SECONDS = 30.0

MODE_ACTIVE = "aktiv"
MODE_POLLING = "abfrage"
MODE_ERROR = "fehler"
MODE_NO_SHARES = "keine Freigaben"
MODE_STOPPED = "gestoppt"


class ChangeTracker:
    def __init__(
        self,
        settle_seconds: float = 60.0,
        max_wait_seconds: float = 1800.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settle_seconds = settle_seconds
        self.max_wait_seconds = max_wait_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._times: dict[int, list[float]] = {}  # Freigabe -> [erstes, letztes Ereignis]

    def note(self, share_ids: Iterable[int]) -> None:
        now = self._clock()
        with self._lock:
            for share_id in share_ids:
                entry = self._times.get(share_id)
                if entry is None:
                    self._times[share_id] = [now, now]
                else:
                    entry[1] = now

    def _settled_ids(self, now: float) -> set[int]:
        return {
            share_id
            for share_id, (first, last) in self._times.items()
            if now - last >= self.settle_seconds or now - first >= self.max_wait_seconds
        }

    def settled(self) -> set[int]:
        with self._lock:
            return self._settled_ids(self._clock())

    def has_settled(self) -> bool:
        with self._lock:
            return bool(self._times) and bool(self._settled_ids(self._clock()))

    def take_settled(self) -> set[int]:
        with self._lock:
            ready = self._settled_ids(self._clock())
            for share_id in ready:
                del self._times[share_id]
            return ready

    def pending(self) -> dict[int, float]:
        """Freigabe -> Sekunden seit dem letzten Ereignis (noch nicht „fertig“ oder wartend)."""
        with self._lock:
            now = self._clock()
            return {share_id: now - last for share_id, (_, last) in self._times.items()}

    def forget(self, share_id: int) -> None:
        """Frühere Meldungen für diese Freigabe sind erledigt, weil jetzt gescannt wird."""
        with self._lock:
            self._times.pop(share_id, None)

    def clear(self) -> None:
        with self._lock:
            self._times.clear()


class _StopFlag:
    """Sagt watchfiles, wann die Überwachung enden (oder neu starten) soll."""

    def __init__(self, watcher: "Watcher") -> None:
        self._watcher = watcher

    def is_set(self) -> bool:
        return self._watcher._stop.is_set() or self._watcher._restart.is_set()


class Watcher:
    def __init__(
        self,
        get_roots: Callable[[], list[tuple[int, Path]]],
        tracker: ChangeTracker,
        force_polling: bool = False,
    ) -> None:
        self._get_roots = get_roots
        self.tracker = tracker
        self._force_polling = force_polling
        self._stop = threading.Event()
        self._restart = threading.Event()
        self._thread: threading.Thread | None = None
        self.mode = MODE_STOPPED
        self.message = ""
        self.watched = 0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._restart.clear()
        self.mode = "startet"
        self._thread = threading.Thread(target=self._loop, name="watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._restart.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(RUST_TIMEOUT_MS / 1000 * 3 + 2)
        self.mode = MODE_STOPPED

    def refresh(self) -> None:
        """Freigaben haben sich geändert: Überwachung mit der neuen Liste neu starten."""
        self._restart.set()

    def _set(self, mode: str, message: str = "", watched: int = 0) -> None:
        self.mode, self.message, self.watched = mode, message, watched

    def _loop(self) -> None:
        polling = self._force_polling
        while not self._stop.is_set():
            self._restart.clear()
            try:
                roots = self._get_roots()
            except Exception as exc:
                log.exception("Freigaben für die Überwachung nicht lesbar")
                self._set(MODE_ERROR, f"Freigaben nicht lesbar: {exc}")
                self._stop.wait(RETRY_SECONDS)
                continue
            if not roots:
                self._set(MODE_NO_SHARES)
                self._restart.wait(RETRY_SECONDS)
                continue

            if polling:
                self._set(MODE_POLLING, self.message or "Es wird regelmäßig abgefragt.", len(roots))
            else:
                self._set(MODE_ACTIVE, "", len(roots))
            try:
                self._watch(roots, polling)
            except Exception as exc:
                if self._stop.is_set():
                    break
                log.warning("Überwachung unterbrochen: %s", exc)
                if any(not root.is_dir() for _, root in roots):
                    # Ordner weg (Laufwerk nicht eingebunden?): später noch einmal versuchen.
                    self._set(MODE_ERROR, "Ein freigegebener Ordner ist nicht erreichbar.")
                    self._stop.wait(RETRY_SECONDS)
                elif not polling:
                    polling = True
                    self.message = (
                        f"Überwachung des Dateisystems nicht möglich ({exc}). "
                        f"Stattdessen wird alle {POLL_DELAY_MS // 1000} Sekunden abgefragt."
                    )
                else:
                    self._set(MODE_ERROR, str(exc))
                    self._stop.wait(RETRY_SECONDS)

    def _watch(self, roots: list[tuple[int, Path]], polling: bool) -> None:
        paths = [str(root) for _, root in roots]
        for changes in watch(
            *paths,
            stop_event=_StopFlag(self),
            debounce=DEBOUNCE_MS,
            rust_timeout=RUST_TIMEOUT_MS,
            force_polling=True if polling else None,
            poll_delay_ms=POLL_DELAY_MS,
            ignore_permission_denied=True,
            raise_interrupt=False,
        ):
            self._handle([Path(raw) for _, raw in changes], roots)

    def _handle(self, paths: list[Path], roots: list[tuple[int, Path]]) -> None:
        ids: set[int] = set()
        for path in paths:
            for share_id, root in roots:
                try:
                    relative = path.relative_to(root)
                except ValueError:
                    continue
                if any(part.startswith(".") for part in relative.parts):
                    continue  # versteckte Dateien zählen nicht (der Scan überspringt sie auch)
                ids.add(share_id)
        if ids:
            self.tracker.note(ids)
