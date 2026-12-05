"""Benachrichtigungen aufs Handy: ntfy oder Telegram.

Der Client meldet das Ende eines Syncs (Fehler, fertig, pausierte Löschungen), der Host abgewiesene Zugriffe und
fehlgeschlagene Scans. Versendet wird im Hintergrund, damit nichts auf das Netz warten muss. Nachrichten enthalten
bewusst keine Dateinamen, Tokens oder Pfade.
"""

import json
import logging
import queue
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from app.db import connect

log = logging.getLogger(__name__)

PROVIDERS = [("aus", "Aus"), ("ntfy", "ntfy"), ("telegram", "Telegram")]
SYNC_DONE_MODES = [
    ("aenderungen", "Nur wenn etwas geladen, umbenannt oder entfernt wurde"),
    ("immer", "Nach jedem Sync"),
    ("aus", "Nie"),
]
# Ereignisse je Rolle: (Schlüssel, Beschriftung). „sync_done“ hat eine eigene Auswahl (SYNC_DONE_MODES).
EVENTS = {
    "client": [
        ("sync_error", "Ein Sync ist mit Fehlern beendet worden oder fehlgeschlagen"),
        ("deletions_paused", "Löschungen wurden pausiert (Schutz bei vielen Löschungen)"),
    ],
    "host": [
        ("rejected", "Ein Zugriff wurde abgewiesen (falscher Token, falscher Standort, Sperre)"),
        ("scan_error", "Ein Scan der Freigaben ist fehlgeschlagen"),
    ],
}
DEFAULT_NTFY_URL = "https://ntfy.sh"
MAX_FIELD = 200
SEND_TIMEOUT = 10.0
RETRY_DELAYS = (2.0, 6.0)  # Wiederholungen bei vorübergehenden Fehlern
KEYS = ("provider", "ntfy_url", "ntfy_topic", "ntfy_token", "tg_token", "tg_chat", "name", "sync_done")

TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
NTFY_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{5,100}$")
TG_TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{20,}$")
TG_CHAT_RE = re.compile(r"^(-?\d{1,20}|@[A-Za-z][A-Za-z0-9_]{3,31})$")


class NotifyError(ValueError):
    """Fehler mit einer Meldung, die dem Benutzer direkt angezeigt werden darf."""


# --- Einstellungen ----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    provider: str = "aus"
    ntfy_url: str = DEFAULT_NTFY_URL
    ntfy_topic: str = ""
    ntfy_token: str = ""
    tg_token: str = ""
    tg_chat: str = ""
    name: str = ""
    sync_done: str = "aenderungen"
    events: dict = field(default_factory=dict)  # Schlüssel -> an/aus (fehlt = an)

    def wants(self, event: str) -> bool:
        if self.provider == "aus":
            return False
        if event == "sync_done":
            return self.sync_done != "aus"
        return bool(self.events.get(event, True))

    @property
    def ready(self) -> bool:
        if self.provider == "ntfy":
            return bool(self.ntfy_url and self.ntfy_topic)
        if self.provider == "telegram":
            return bool(self.tg_token and self.tg_chat)
        return False


def _all_event_keys() -> list[str]:
    return [key for events in EVENTS.values() for key, _ in events]


def load_config(conn: sqlite3.Connection) -> Config:
    rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM notify_settings")}
    provider = rows.get("provider", "aus")
    sync_done = rows.get("sync_done", "aenderungen")
    return Config(
        provider=provider if provider in dict(PROVIDERS) else "aus",
        ntfy_url=rows.get("ntfy_url") or DEFAULT_NTFY_URL,
        ntfy_topic=rows.get("ntfy_topic", ""),
        ntfy_token=rows.get("ntfy_token", ""),
        tg_token=rows.get("tg_token", ""),
        tg_chat=rows.get("tg_chat", ""),
        name=rows.get("name", ""),
        sync_done=sync_done if sync_done in dict(SYNC_DONE_MODES) else "aenderungen",
        events={key: rows.get(f"ev_{key}") != "0" for key in _all_event_keys()},
    )


def _store(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None or value == "":
        conn.execute("DELETE FROM notify_settings WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT INTO notify_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def normalize_url(text: str) -> str:
    text = (text or "").strip().rstrip("/") or DEFAULT_NTFY_URL
    if len(text) > MAX_FIELD or any(ch.isspace() for ch in text):
        raise NotifyError("Die Adresse des ntfy-Servers ist ungültig.")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password \
            or parts.query or parts.fragment:
        raise NotifyError("Die Adresse des ntfy-Servers muss mit https:// (oder http://) beginnen, z. B. https://ntfy.sh.")
    try:
        parts.port  # noqa: B018  (löst bei ungültigem Port einen Fehler aus)
    except ValueError:
        raise NotifyError("Die Adresse des ntfy-Servers hat einen ungültigen Port.") from None
    return text


def save_config(conn: sqlite3.Connection, role: str, provider: str, ntfy_url: str, ntfy_topic: str, ntfy_token: str,
                tg_token: str, tg_chat: str, name: str, sync_done: str, enabled_events: set[str]) -> Config:
    """Prüft und speichert. Ein leeres Token-Feld behält das gespeicherte Token. Nichts wird halb gespeichert.
    `enabled_events` gilt nur für die Ereignisse der eigenen Rolle (die der anderen Rolle bleiben unverändert)."""
    old = load_config(conn)
    if provider not in dict(PROVIDERS):
        raise NotifyError("Bitte einen Dienst wählen (Aus, ntfy oder Telegram).")
    if sync_done not in dict(SYNC_DONE_MODES):
        raise NotifyError("Bitte wählen, wann ein fertiger Sync gemeldet wird.")
    name = (name or "").strip()
    if len(name) > 40:
        raise NotifyError("Der Name darf höchstens 40 Zeichen lang sein.")
    topic = (ntfy_topic or "").strip()
    chat = (tg_chat or "").strip()
    new_ntfy_token = (ntfy_token or "").strip() or old.ntfy_token
    new_tg_token = (tg_token or "").strip() or old.tg_token
    url = normalize_url(ntfy_url) if provider == "ntfy" or (ntfy_url or "").strip() else DEFAULT_NTFY_URL
    if provider == "ntfy":
        if not TOPIC_RE.match(topic):
            raise NotifyError("Das Thema darf nur aus Buchstaben, Ziffern, - und _ bestehen (höchstens 64 Zeichen).")
        if new_ntfy_token and not NTFY_TOKEN_RE.match(new_ntfy_token):
            raise NotifyError("Das ntfy-Zugangs-Token sieht nicht richtig aus (es ist optional, lass es sonst leer).")
    if provider == "telegram":
        if not TG_TOKEN_RE.match(new_tg_token):
            raise NotifyError("Das Bot-Token von Telegram sieht nicht richtig aus. Es sieht so aus: 123456789:ABC… (von @BotFather).")
        if not TG_CHAT_RE.match(chat):
            raise NotifyError("Die Chat-ID von Telegram ist eine Zahl (bei Gruppen mit Minus) oder @Kanalname.")
    for value in (topic, chat):
        if len(value) > MAX_FIELD:
            raise NotifyError("Eine Eingabe ist zu lang.")

    _store(conn, "provider", None if provider == "aus" else provider)
    _store(conn, "ntfy_url", None if url == DEFAULT_NTFY_URL else url)
    _store(conn, "ntfy_topic", topic)
    _store(conn, "ntfy_token", new_ntfy_token)
    _store(conn, "tg_token", new_tg_token)
    _store(conn, "tg_chat", chat)
    _store(conn, "name", name)
    _store(conn, "sync_done", None if sync_done == "aenderungen" else sync_done)
    for key, _label in EVENTS[role]:
        _store(conn, f"ev_{key}", None if key in enabled_events else "0")
    conn.commit()
    return load_config(conn)


def reset_config(conn: sqlite3.Connection) -> None:
    """Löscht alles, auch die gespeicherten Tokens."""
    conn.execute("DELETE FROM notify_settings")
    conn.commit()


def random_topic() -> str:
    return "mediasync-" + secrets.token_urlsafe(9)


def _hint(secret: str) -> str:
    return secret[-4:] if secret else ""


def get_last_result(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT value FROM notify_settings WHERE key = 'last_result'").fetchone()
    try:
        return json.loads(row["value"]) if row else None
    except ValueError:
        return None


def page_context(conn: sqlite3.Connection, role: str, form: dict | None = None) -> dict:
    """Alles, was die Einstellungsseite für den Bereich „Benachrichtigungen“ braucht."""
    config = load_config(conn)
    form = form or {}
    return {
        "role": role,
        "provider": form.get("provider", config.provider),
        "providers": PROVIDERS,
        "ntfy_url": form.get("ntfy_url", config.ntfy_url),
        "ntfy_topic": form.get("ntfy_topic", config.ntfy_topic) or random_topic(),
        "topic_is_suggestion": not (form.get("ntfy_topic", config.ntfy_topic)),
        "ntfy_token_hint": _hint(config.ntfy_token),
        "tg_token_hint": _hint(config.tg_token),
        "tg_chat": form.get("tg_chat", config.tg_chat),
        "name": form.get("name", config.name),
        "events": [(key, label, config.events.get(key, True)) for key, label in EVENTS[role]],
        "sync_done": form.get("sync_done", config.sync_done),
        "sync_done_modes": SYNC_DONE_MODES,
        "last": get_last_result(conn),
        "ready": config.ready,
        "active": config.provider != "aus",
    }


# --- Senden -------------------------------------------------------------------------------------------------------------

def _size(nbytes: int) -> str:
    number, unit = float(nbytes or 0), 0
    units = ("B", "KB", "MB", "GB", "TB")
    while number >= 1024 and unit < len(units) - 1:
        number /= 1024
        unit += 1
    text = f"{number:.0f}" if unit == 0 else f"{number:.1f}".replace(".", ",")
    return f"{text} {units[unit]}"


def _count(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}".replace(",", ".")


def deliver(config: Config, title: str, message: str, priority: int = 3, tags: tuple = (),
            transport: httpx.BaseTransport | None = None) -> tuple[bool, str]:
    """Schickt eine Nachricht. Gibt (geklappt, Meldung für den Benutzer) zurück. Nie Tokens in den Meldungen."""
    try:
        with httpx.Client(timeout=SEND_TIMEOUT, transport=transport, follow_redirects=False) as http:
            if config.provider == "ntfy":
                return _send_ntfy(http, config, title, message, priority, tags)
            if config.provider == "telegram":
                return _send_telegram(http, config, title, message)
    except httpx.TimeoutException:
        return False, "Zeitüberschreitung: Der Dienst hat nicht rechtzeitig geantwortet."
    except httpx.HTTPError:
        return False, "Der Dienst ist nicht erreichbar (Netzwerk, Name oder Zertifikat prüfen)."
    return False, "Es ist kein Dienst eingerichtet."


def _send_ntfy(http, config: Config, title, message, priority, tags) -> tuple[bool, str]:
    headers = {"Authorization": f"Bearer {config.ntfy_token}"} if config.ntfy_token else {}
    body = {"topic": config.ntfy_topic, "title": title, "message": message, "priority": priority, "tags": list(tags)}
    response = http.post(config.ntfy_url, json=body, headers=headers)
    if response.status_code == 200:
        return True, "Gesendet."
    if response.status_code in (401, 403):
        return False, "Der ntfy-Server lehnt den Zugang ab (Zugangs-Token fehlt oder stimmt nicht)."
    if response.status_code == 429:
        return False, "Der ntfy-Server meldet: zu viele Nachrichten. Bitte später noch einmal."
    return False, f"Der ntfy-Server antwortete mit HTTP {response.status_code}."


def _send_telegram(http, config: Config, title, message) -> tuple[bool, str]:
    url = f"https://api.telegram.org/bot{config.tg_token}/sendMessage"
    response = http.post(url, json={"chat_id": config.tg_chat, "text": f"{title}\n{message}",
                                    "disable_web_page_preview": True})
    if response.status_code == 200:
        return True, "Gesendet."
    if response.status_code == 401:
        return False, "Telegram lehnt das Bot-Token ab. Stimmt es?"
    if response.status_code == 403:
        return False, "Der Bot darf in diesen Chat nicht schreiben (blockiert oder nicht in der Gruppe)."
    try:
        description = str(response.json().get("description", ""))
    except ValueError:
        description = ""
    if response.status_code == 400 and "chat not found" in description.lower():
        return False, "Telegram findet diesen Chat nicht. Schreib dem Bot zuerst eine Nachricht und prüfe die Chat-ID."
    if response.status_code == 429:
        return False, "Telegram meldet: zu viele Nachrichten. Bitte später noch einmal."
    return False, f"Telegram antwortete mit HTTP {response.status_code}."


class Notifier:
    """Nimmt Ereignisse entgegen und versendet sie im Hintergrund (mit Wiederholungen bei vorübergehenden Fehlern)."""

    def __init__(self, config_dir, role: str, transport: httpx.BaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        self.config_dir = config_dir
        self.role = role
        self.transport = transport
        self.inline = False  # Tests: sofort im aufrufenden Thread senden
        self._clock = clock
        self._sleep = sleep
        self._queue: queue.Queue = queue.Queue(maxsize=50)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_sent: dict[tuple[str, str], float] = {}
        self._hourly: dict[str, list[float]] = {}

    # -- Ereignisse --

    def send(self, event: str, title: str, message: str, *, key: str = "", cooldown: float = 0.0,
             max_per_hour: int = 0, priority: int = 3, tags: tuple = ()) -> bool:
        """Meldet ein Ereignis. True, wenn es zum Versand angenommen wurde."""
        try:
            conn = connect(self.config_dir)
            try:
                config = load_config(conn)
            finally:
                conn.close()
        except sqlite3.Error:
            return False
        if not config.wants(event) or not config.ready:
            return False
        if not self._allowed(event, key, cooldown, max_per_hour):
            return False
        label = config.name or ("Media Sync Host" if self.role == "host" else "Media Sync Client")
        item = (config, event, f"{label} · {title}", message, priority, tags)
        if self.inline:
            self._deliver(item)
            return True
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            return False
        self._ensure_worker()
        return True

    def _allowed(self, event: str, key: str, cooldown: float, max_per_hour: int) -> bool:
        now = self._clock()
        with self._lock:
            last = self._last_sent.get((event, key))
            if cooldown and last is not None and now - last < cooldown:
                return False
            if max_per_hour:
                recent = [t for t in self._hourly.get(event, []) if now - t < 3600]
                if len(recent) >= max_per_hour:
                    self._hourly[event] = recent
                    return False
                self._hourly[event] = [*recent, now]
            self._last_sent[(event, key)] = now
        return True

    def send_test(self) -> tuple[bool, str]:
        """Schickt sofort eine Testnachricht und gibt das Ergebnis zurück (für den Knopf in den Einstellungen)."""
        conn = connect(self.config_dir)
        try:
            config = load_config(conn)
            if config.provider == "aus":
                return False, "Es ist kein Dienst eingerichtet. Wähle ntfy oder Telegram und speichere zuerst."
            if not config.ready:
                return False, "Die Angaben sind noch nicht vollständig. Bitte speichern und noch einmal versuchen."
            label = config.name or ("Media Sync Host" if self.role == "host" else "Media Sync Client")
            ok, text = deliver(config, f"{label} · Test", "Das ist eine Testnachricht. Die Benachrichtigungen funktionieren.",
                               tags=("white_check_mark",), transport=self.transport)
            self._remember(conn, "test", ok, text)
            return ok, text
        finally:
            conn.close()

    # -- Versand --

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._work, name="notify", daemon=True)
            self._thread.start()

    def _work(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=30)
            except queue.Empty:
                return  # beim nächsten Ereignis startet ein neuer Arbeiter
            try:
                self._deliver(item)
            except Exception:
                log.exception("Benachrichtigung fehlgeschlagen")

    def _deliver(self, item) -> None:
        config, event, title, message, priority, tags = item
        ok, text = False, ""
        for attempt in range(len(RETRY_DELAYS) + 1):
            ok, text = deliver(config, title, message, priority, tags, self.transport)
            if ok or not self._transient(text) or attempt == len(RETRY_DELAYS):
                break
            self._sleep(RETRY_DELAYS[attempt])
        try:
            conn = connect(self.config_dir)
            try:
                self._remember(conn, event, ok, text)
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    @staticmethod
    def _transient(text: str) -> bool:
        return text.startswith(("Zeitüberschreitung", "Der Dienst ist nicht erreichbar")) or "HTTP 5" in text

    @staticmethod
    def _remember(conn: sqlite3.Connection, event: str, ok: bool, text: str) -> None:
        from datetime import datetime, timezone
        _store(conn, "last_result", json.dumps({
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), "ok": ok, "text": text, "event": event}))
        conn.commit()

    # -- Die Ereignisse selbst --

    def sync_finished(self, status: str, totals: dict, error: str | None) -> None:
        for event, title, message, priority, tags in sync_messages(status, totals, error, self._sync_done_mode()):
            self.send(event, title, message, priority=priority, tags=tags)

    def _sync_done_mode(self) -> str:
        try:
            conn = connect(self.config_dir)
            try:
                return load_config(conn).sync_done
            finally:
                conn.close()
        except sqlite3.Error:
            return "aenderungen"

    def rejected(self, kind: str, ip: str | None, client_name: str | None, note: str | None) -> None:
        who = f"Client „{client_name}“" if client_name else "Unbekannter Absender"
        title = "Zugriff gesperrt" if kind == "gesperrt" else "Zugriff abgewiesen"
        message = f"{who} von {ip or 'unbekannter Adresse'}: {note or 'abgewiesen'}."
        self.send("rejected", title, message, key=f"{kind}|{ip}|{client_name}", cooldown=3600, max_per_hour=6,
                  priority=4, tags=("warning",))

    def scan_failed(self, errors: list[str]) -> None:
        first = (errors[0] if errors else "unbekannter Fehler").splitlines()[0][:300]
        self.send("scan_error", "Scan fehlgeschlagen", f"Beim Scannen der Freigaben ist ein Fehler aufgetreten: {first}",
                  key="scan", cooldown=6 * 3600, priority=4, tags=("warning",))


def sync_messages(status: str, totals: dict, error: str | None, done_mode: str) -> list[tuple]:
    """Welche Nachrichten gehören zum Ende eines Sync-Laufs? [(Ereignis, Titel, Text, Priorität, Tags)]"""
    messages: list[tuple] = []
    if status not in ("ok", "fehler"):
        return messages  # abgebrochen, pausiert, unterbrochen: keine Nachricht
    downloaded, moved, removed = totals.get("downloaded_files", 0), totals.get("moved_files", 0), totals.get("removed_files", 0)
    parts = []
    if downloaded:
        parts.append(f"{_count(downloaded, 'Datei', 'Dateien')} geladen ({_size(totals.get('downloaded_bytes', 0))})")
    if moved:
        parts.append(f"{moved:,} umbenannt".replace(",", "."))
    if removed:
        parts.append(f"{removed:,} entfernt".replace(",", "."))
    if totals.get("conflicts"):
        parts.append(_count(totals["conflicts"], "Konflikt", "Konflikte"))
    summary = ", ".join(parts)
    if status == "fehler":
        failed = totals.get("failed_files", 0)
        reason = error or (f"{_count(failed, 'Datei', 'Dateien')} konnten nicht geladen werden." if failed else "Unbekannter Fehler.")
        text = reason if not summary else f"{reason} Bis dahin: {summary}."
        messages.append(("sync_error", "Sync mit Fehlern", text[:500], 4, ("warning",)))
    elif done_mode == "immer" or (done_mode == "aenderungen" and (downloaded or moved or removed)):
        messages.append(("sync_done", "Sync fertig", (summary + ".") if summary else "Alles aktuell, nichts zu tun.", 2,
                         ("white_check_mark",)))
    paused = totals.get("paused_files", 0)
    if paused:
        messages.append(("deletions_paused", "Löschungen pausiert",
                         f"{_count(paused, 'Datei', 'Dateien')} fehlen auf dem Host und wurden NICHT entfernt "
                         "(Schutz bei vielen Löschungen). Bitte den Host prüfen und im Dashboard bestätigen, wenn es stimmt.",
                         4, ("warning",)))
    return messages
