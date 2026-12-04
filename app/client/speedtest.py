"""Client: Geschwindigkeitstest zum Host.

Zwei Messungen, die zusammen zeigen, wo es klemmt:
1. Netzwerk: Der Host schickt Zufallsdaten aus dem Arbeitsspeicher. Gemessen wird der Weg (Leitung des Hosts,
   VPN, Proxy), ohne Festplatte.
2. Datei: Ein Stück einer echten Datei vom Host (an zufälliger Stelle, damit der Zwischenspeicher nichts
   verfälscht). Gemessen wird alles zusammen: Festplatte, Host-App und Netzwerk.
"""

import random
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import httpx

from app.client.connection import LOCATION_DENIED, describe_error
from app.client.hostapi import HostClient, HostError

TEST_BYTES = 24 * 1024 * 1024
TEST_SECONDS = 8.0
MIN_FILE_BYTES = 4 * 1024 * 1024
PARALLEL_STREAMS = 4  # so viele gleichzeitige Verbindungen misst der dritte Test
PARALLEL_GAIN = 1.4  # ab diesem Faktor lohnen sich mehrere Verbindungen
SLOW_DISK_MB_S = 30.0  # darunter kann die Festplatte (oder die Last darauf) eine Leitung ausbremsen


@dataclass
class Measurement:
    name: str
    bytes: int
    seconds: float
    first_byte: float | None  # Sekunden bis zum ersten Byte
    note: str = ""
    rate_mb_s: float | None = None  # Rate ab dem ersten Byte (ohne die Wartezeit davor)

    @property
    def mb_per_s(self) -> float:
        if self.rate_mb_s is not None:
            return self.rate_mb_s
        return self.bytes / 1024 / 1024 / self.seconds if self.seconds > 0 else 0.0


def measure(
    name: str,
    chunks: Iterable[bytes],
    max_seconds: float = TEST_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    started: float | None = None,
) -> Measurement:
    """Liest die Daten, bis sie zu Ende sind oder `max_seconds` vorbei sind, und misst die Rate."""
    start = clock() if started is None else started
    first = None
    first_len = 0
    first_at = start
    total = 0
    for chunk in chunks:
        now = clock()
        if first is None:
            first, first_len, first_at = now - start, len(chunk), now
        total += len(chunk)
        if now - start >= max_seconds:
            break
    end = clock()
    # Die Rate gilt ab dem ersten Byte: Wartezeit davor und das erste Stück zählen nicht mit.
    rate_bytes, rate_seconds = total - first_len, end - first_at
    if first is None or rate_bytes <= 0 or rate_seconds <= 0:
        rate_bytes, rate_seconds = total, end - start
    rate = rate_bytes / 1024 / 1024 / rate_seconds if rate_seconds > 0 else 0.0
    return Measurement(name, total, max(end - start, 1e-6), first, rate_mb_s=rate)


def interpret(network: Measurement | None, disk: Measurement | None, parallel: Measurement | None = None) -> list[str]:
    """Erklärt die Zahlen in einfachen Sätzen."""
    hints = []
    if network and parallel and network.mb_per_s > 0:
        factor = parallel.mb_per_s / network.mb_per_s
        single = f"{network.mb_per_s:.1f}".replace(".", ",")
        many = f"{parallel.mb_per_s:.1f}".replace(".", ",")
        if factor >= PARALLEL_GAIN:
            hints.append(
                f"Mehrere Verbindungen gleichzeitig sind deutlich schneller ({many} statt {single} MB/s). Eine einzelne "
                "Verbindung wird also vom Weg (Verzögerung, Tunnel) begrenzt, nicht die Leitung. Mehrere gleichzeitige "
                "Downloads würden das nutzen."
            )
        else:
            hints.append(
                f"Mehrere Verbindungen bringen kaum mehr ({many} statt {single} MB/s). Der Weg insgesamt ist ausgelastet: "
                "die Leitung, die Rechenleistung des Tunnels oder anderer Verkehr."
            )
    if network and disk and network.mb_per_s > 0:
        # Die Festplatte zählt nur, wenn sie langsamer ist als der Weg UND absolut langsam
        # (eine Festplatte, die 400 MB/s liest, bremst keine Internetleitung).
        if disk.mb_per_s < 0.6 * network.mb_per_s and disk.mb_per_s < SLOW_DISK_MB_S:
            hints.append(
                "Das Lesen der Datei ist deutlich langsamer als der reine Weg. Beim Host bremst die Festplatte oder "
                "etwas anderes (Prüfsummen berechnen, Plex/Jellyfin, ein anderer Sync)."
            )
        else:
            hints.append("Datei und Weg sind ähnlich schnell: Die Festplatte beim Host bremst nicht.")
    if network:
        mbit = network.mb_per_s * 8 * 1024 * 1024 / 1_000_000
        rate = f"{network.mb_per_s:.1f}".replace(".", ",")
        hints.append(
            f"Der Weg schafft etwa {rate} MB/s (rund {mbit:.0f} Mbit/s). Wenn das deutlich unter dem Upload "
            "des Hosts liegt, bremst der Tunnel oder der Rechner, der ihn betreibt (Tailscale im Docker-Container braucht "
            "Rechenleistung), oder gerade läuft anderer Verkehr (Plex-Streams)."
        )
    return hints


def measure_parallel(host: HostClient, streams: int = PARALLEL_STREAMS, size: int = TEST_BYTES) -> Measurement:
    """Mehrere gleichzeitige Verbindungen. Die Raten der einzelnen Verbindungen werden addiert."""
    started = time.monotonic()
    results: list[Measurement] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            with host.open_speedtest(size) as response:
                if response.status_code != 200:
                    raise HostError(f"Der Host antwortete unerwartet (HTTP {response.status_code}).")
                m = measure("Verbindung", response.iter_bytes(), started=started)
            with lock:
                results.append(m)
        except (httpx.HTTPError, HostError) as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(streams)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if not results:
        exc = errors[0] if errors else HostError("Keine Antwort vom Host.")
        raise HostError(describe_error(exc, host.proxy, host.url)) if isinstance(exc, httpx.HTTPError) else exc
    firsts = [m.first_byte for m in results if m.first_byte is not None]
    return Measurement(
        f"{streams} Verbindungen",
        sum(m.bytes for m in results),
        max(m.seconds for m in results),
        min(firsts) if firsts else None,
        rate_mb_s=sum(m.mb_per_s for m in results),
    )


def run_speedtest(host: HostClient) -> dict:
    """Führt beide Messungen aus. Das Ergebnis ist ein Wörterbuch für die Anzeige und zum Speichern."""
    result: dict = {"network": None, "parallel": None, "streams": PARALLEL_STREAMS, "disk": None, "disk_note": "", "at": time.time()}
    try:
        started = time.monotonic()
        with host.open_speedtest(TEST_BYTES) as response:
            if response.status_code == 404:
                raise HostError("Der Host kennt den Geschwindigkeitstest noch nicht. Bitte den Host auf die neueste Version aktualisieren.")
            if response.status_code == 401:
                raise HostError("Der Host lehnt den Token ab (falsch oder widerrufen).")
            if response.status_code == 403:
                raise HostError(LOCATION_DENIED)
            if response.status_code != 200:
                raise HostError(f"Der Host antwortete unerwartet (HTTP {response.status_code}).")
            result["network"] = _as_dict(measure("Netzwerk", response.iter_bytes(), started=started))
    except httpx.HTTPError as exc:
        raise HostError(describe_error(exc, host.proxy, host.url)) from exc

    result["parallel"] = _as_dict(measure_parallel(host))

    target = _pick_file(host)
    if target is None:
        result["disk_note"] = "Beim Host gibt es für diesen Client keine fertige Datei von mindestens 4 MB zum Testen."
        return result
    share_id, path, size = target
    length = min(TEST_BYTES, size)
    offset = random.randrange(0, max(1, size - length + 1))
    try:
        started = time.monotonic()
        with host.open_file(share_id, path, {"Range": f"bytes={offset}-{offset + length - 1}"}) as response:
            if response.status_code not in (200, 206):
                result["disk_note"] = f"Die Datei ließ sich nicht lesen (HTTP {response.status_code})."
                return result
            m = measure("Datei", response.iter_bytes(), started=started)
            m.note = path
            result["disk"] = _as_dict(m)
    except httpx.HTTPError as exc:
        raise HostError(describe_error(exc, host.proxy, host.url)) from exc
    return result


def _pick_file(host: HostClient) -> tuple[int, str, int] | None:
    for share in host.manifest().get("shares", []):
        data = host._get("/api/manifest", {"share": share["id"], "limit": 200}, not_found="Freigabe nicht gefunden.")
        candidates = [f for f in data.get("files", []) if f["size"] >= MIN_FILE_BYTES]
        if candidates:
            best = max(candidates, key=lambda f: f["size"])
            return share["id"], best["path"], best["size"]
    return None


def _as_dict(m: Measurement) -> dict:
    return {"bytes": m.bytes, "seconds": round(m.seconds, 3), "first_byte": None if m.first_byte is None else round(m.first_byte, 3),
            "mb_per_s": round(m.mb_per_s, 2), "note": m.note}


def from_dict(name: str, d: dict) -> Measurement:
    return Measurement(name, d["bytes"], d["seconds"], d["first_byte"], d.get("note", ""), rate_mb_s=d["mb_per_s"])
