"""Eine App für beide Rollen (`ROLE=both`): Host und Client laufen im selben Container, die Oberfläche schaltet um.

Es sind zwei vollständige Apps (Host und Client), die sich Konfiguration, Datenbank und Anmeldung teilen. Eine
dünne Weiche davor entscheidet pro Anfrage, welche App antwortet:
- `/api/…` gehört immer dem Host (so sieht jeder Client im Netz einen ganz normalen Host),
- alles andere der Oberfläche, die gerade gewählt ist (Cookie `mediasync_mode`, Standard: Host),
- `POST /switch/host` und `POST /switch/client` stellen die Oberfläche um.
"""

from http.cookies import SimpleCookie

from starlette.responses import RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

MODE_COOKIE = "mediasync_mode"
MODES = ("host", "client")
COOKIE_MAX_AGE = 365 * 24 * 3600


def read_mode(scope: Scope) -> str:
    """Welche Oberfläche ist gewählt? Unbekanntes oder Fehlendes gilt als Host."""
    for name, value in scope.get("headers", []):
        if name == b"cookie":
            try:
                cookie = SimpleCookie(value.decode("latin-1"))
            except Exception:
                return "host"
            if MODE_COOKIE in cookie and cookie[MODE_COOKIE].value in MODES:
                return cookie[MODE_COOKIE].value
    return "host"


class ModeDispatch:
    """Leitet jede Anfrage an die Host- oder die Client-App weiter."""

    def __init__(self, app: ASGIApp, host_app: ASGIApp, client_app: ASGIApp) -> None:
        self.app = app  # nur für den Start und das Beenden (lifespan)
        self.host_app = host_app
        self.client_app = client_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if scope["type"] == "http" and path.startswith("/switch/"):
            return await self._switch(scope, receive, send, path.removeprefix("/switch/"))
        if path == "/api" or path.startswith("/api/"):
            target = self.host_app
        else:
            target = self.client_app if read_mode(scope) == "client" else self.host_app
        await target(scope, receive, send)

    async def _switch(self, scope: Scope, receive: Receive, send: Send, mode: str) -> None:
        if mode not in MODES:
            response: Response = Response("Not Found", status_code=404)
        elif scope["method"] != "POST":
            response = Response("Method Not Allowed", status_code=405, headers={"Allow": "POST"})
        else:
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(MODE_COOKIE, mode, max_age=COOKIE_MAX_AGE, path="/", samesite="lax", httponly=True)
        await response(scope, receive, send)
