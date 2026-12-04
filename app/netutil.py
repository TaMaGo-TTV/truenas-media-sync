"""Herkunft einer Anfrage: echte Adresse hinter einem Proxy und „Heimnetz oder Internet?“.

Der Proxy (Nginx Proxy Manager) hängt die Adresse des Anrufers als letzten Eintrag an `X-Forwarded-For` an.
Dieser letzte Eintrag stammt vom Proxy selbst und lässt sich nicht fälschen. Frühere Einträge schon, deshalb
zählt nur der letzte.
"""

import ipaddress
import json

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

# Header, die nur ein Proxy setzt. Sind sie da, aber ohne X-Forwarded-For, behandeln wir die Anfrage als „Internet“.
PROXY_HEADERS = (
    "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host", "x-forwarded-scheme", "x-forwarded-port",
    "x-real-ip", "forwarded", "via", "cf-connecting-ip", "true-client-ip",
)
# Adressen aus Heimnetz, VPN und dem Rechner selbst. Bewusst eine feste, kurze Liste: Pythons „is_private“ zählt
# auch Test- und reservierte Bereiche (z. B. 198.18.0.0/15) dazu, und eine Sicherheitsregel soll nicht raten.
PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",  # Heimnetz
        "127.0.0.0/8", "169.254.0.0/16",  # dieser Rechner, Link-local
        "100.64.0.0/10",  # Tailscale
        "::1/128", "fe80::/10", "fc00::/7",  # IPv6: Loopback, Link-local, private Adressen (auch Tailscale)
    )
)


def _parse(text: str):
    address = ipaddress.ip_address(text.strip().strip("[]"))
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address


parse_address = _parse


def is_private_address(text: str) -> bool:
    """Heimnetz, VPN, Loopback oder Link-local. Unlesbares gilt als öffentlich."""
    try:
        address = _parse(text)
    except ValueError:
        return False
    return any(address in net for net in PRIVATE_NETWORKS if address.version == net.version)


def client_ip(request: Request) -> str:
    """Die echte Adresse des Anrufers (hinter einem Proxy aus X-Forwarded-For), sonst die direkte."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[-1].strip() or "unbekannt"
    if any(name in request.headers for name in PROXY_HEADERS):
        return "unbekannt (Proxy ohne X-Forwarded-For)"
    return request.client.host if request.client else "unbekannt"


def from_private_network(request: Request) -> bool:
    """Kommt die Anfrage aus Heimnetz oder VPN? Unklare Herkunft hinter einem Proxy gilt als Internet."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return is_private_address(forwarded.split(",")[-1])
    if any(name in request.headers for name in PROXY_HEADERS):
        return False
    if request.client is None:
        return True  # lokale Verbindung ohne Netzwerkadresse
    try:
        _parse(request.client.host)
    except ValueError:
        return True  # keine Netzwerkadresse (z. B. Testumgebung), nicht aus dem Internet erreichbar
    return is_private_address(request.client.host)


class PrivateUiOnly:
    """Aus dem Internet ist nur `/api/…` erreichbar. Weboberfläche, Dokumentation und Dateien nur aus Heimnetz/VPN."""

    def __init__(self, app: ASGIApp, allow_public: bool = False) -> None:
        self.app = app
        self.allow_public = allow_public

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.allow_public:
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if path == "/api" or path.startswith("/api/") or from_private_network(Request(scope)):
            return await self.app(scope, receive, send)
        body = json.dumps({"detail": "Not Found"}).encode()
        await send({"type": "http.response.start", "status": 404,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
