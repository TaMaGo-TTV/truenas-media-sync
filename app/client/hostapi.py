"""Client: Abfragen beim Host (Freigaben, Ordner, Dateilisten)."""

from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from app.client.connection import LOCATION_DENIED, TIMEOUT, Connection, describe_error, make_client

PAGE = 5000
CHUNK_SIZE = 1024 * 1024  # so viel wird beim Laden auf einmal geschrieben
# Beim Laden großer Dateien darf zwischen zwei Stücken etwas Zeit vergehen (langsames VPN).
STREAM_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=30.0, pool=5.0)


class HostError(Exception):
    """Der Host ist nicht erreichbar oder lehnt ab. Die Meldung darf direkt angezeigt werden."""


class HostClient:
    def __init__(self, connection: Connection, transport: httpx.BaseTransport | None = None) -> None:
        self._proxy = connection.proxy
        self._url = connection.url
        self._http = make_client(
            connection.url,
            connection.proxy,
            transport,
            timeout=TIMEOUT,
            headers={"User-Agent": "media-sync-client", "Authorization": f"Bearer {connection.token}"},
        )

    @property
    def proxy(self) -> str | None:
        return self._proxy

    @property
    def url(self) -> str:
        return self._url

    def __enter__(self) -> "HostClient":
        return self

    def __exit__(self, *exc) -> None:
        self._http.close()

    def _get(self, path: str, params: dict | None = None, not_found: str = "Nicht gefunden.") -> dict:
        try:
            response = self._http.get(path, params=params)
        except httpx.HTTPError as exc:
            raise HostError(describe_error(exc, self._proxy, self._url)) from exc
        if response.status_code == 401:
            raise HostError("Der Host lehnt den Token ab (falsch oder widerrufen). Bitte in den Einstellungen prüfen.")
        if response.status_code == 403:
            raise HostError(LOCATION_DENIED)
        if response.status_code == 404:
            raise HostError(not_found)
        if response.status_code == 429:
            raise HostError("Zu viele Fehlversuche. Bitte eine Minute warten.")
        if response.status_code != 200:
            raise HostError(f"Der Host antwortete unerwartet (HTTP {response.status_code}).")
        try:
            data = response.json()
        except ValueError:
            raise HostError("Der Host antwortete mit etwas, das keine gültige Antwort ist.") from None
        if not isinstance(data, dict):
            raise HostError("Der Host antwortete mit etwas, das keine gültige Antwort ist.")
        return data

    @contextmanager
    def open_file(self, share_id: int, path: str, headers: dict | None = None):
        """Öffnet den Download einer Datei und gibt die (noch nicht gelesene) Antwort zurück.
        Fehlerstatus prüft der Aufrufer selbst. Netzwerkfehler kommen als httpx.HTTPError."""
        with self._http.stream(
            "GET", "/api/file", params={"share": share_id, "path": path}, headers=headers, timeout=STREAM_TIMEOUT
        ) as response:
            yield response

    @contextmanager
    def open_speedtest(self, size: int):
        with self._http.stream("GET", "/api/speedtest", params={"size": size}, timeout=STREAM_TIMEOUT) as response:
            yield response

    def manifest(self) -> dict:
        return self._get("/api/manifest")

    def tree(self, share_id: int, path: str = "") -> dict:
        return self._get(
            "/api/tree",
            {"share": share_id, "path": path},
            not_found="Diesen Ordner gibt es beim Host nicht (mehr) oder du darfst ihn nicht sehen.",
        )

    def iter_files(self, share_id: int, page: int = PAGE) -> Iterator[dict]:
        """Alle fertigen Dateien einer Freigabe, seitenweise vom Host geholt."""
        after = 0
        while True:
            data = self._get(
                "/api/manifest",
                {"share": share_id, "after": after, "limit": page},
                not_found="Diese Freigabe gibt es beim Host nicht (mehr) oder du darfst sie nicht sehen.",
            )
            yield from data.get("files", [])
            after = data.get("next")
            if after is None:
                return
