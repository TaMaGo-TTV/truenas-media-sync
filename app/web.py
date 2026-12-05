"""Gemeinsame Teile der Weboberfläche: Templates, Login-Seiten, Menü."""

import os
import zlib
from datetime import timezone
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from app import __version__, charts, netutil
from app.auth import check_password

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=BASE_DIR / "templates")

_SIZE_UNITS = ["B", "KB", "MB", "GB", "TB", "PB"]


POSTER_COLORS = 10


def poster_class(name) -> str:
    """Platzhalter-Poster: stabile Farbe (g1…g10) je Titel, bis es echte Poster gibt."""
    return f"g{zlib.crc32(str(name).casefold().encode()) % POSTER_COLORS + 1}"


def filesize(value) -> str:
    """1536 -> "1,5 KB" (Umrechnung in 1024er-Schritten, wie TrueNAS sie rechnet)."""
    number = float(value or 0)
    unit = 0
    while number >= 1024 and unit < len(_SIZE_UNITS) - 1:
        number /= 1024
        unit += 1
    text = f"{number:.0f}" if unit == 0 else f"{number:.1f}".replace(".", ",")
    return f"{text} {_SIZE_UNITS[unit]}"


def localtime(value: str | None) -> str:
    """UTC-Zeit aus der Datenbank in der Zeitzone des Containers (Variable TZ)."""
    if not value:
        return "–"
    try:
        zone = ZoneInfo(os.environ.get("TZ") or "UTC")
    except Exception:
        zone = timezone.utc
    moment = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return moment.astimezone(zone).strftime("%d.%m.%Y %H:%M")


def duration(seconds) -> str:
    """75 -> "1 Min.", 4000 -> "1 Std. 6 Min.", ... (grob, für „noch etwa“)."""
    seconds = int(seconds or 0)
    if seconds < 60:
        return f"{seconds} Sek."
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} Min."
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} Std. {minutes} Min." if minutes else f"{hours} Std."
    return f"{hours // 24} Tage"


def number(value) -> str:
    """12345 -> "12.345"."""
    return f"{int(value or 0):,}".replace(",", ".")


def dateien(value) -> str:
    """1 -> "1 Datei", 12345 -> "12.345 Dateien"."""
    count = int(value or 0)
    return "1 Datei" if count == 1 else f"{number(count)} Dateien"


templates.env.globals["ring_dash"] = charts.ring_dash
templates.env.filters["poster"] = lambda name: poster_class(name)
templates.env.filters["dateien"] = dateien
templates.env.filters["duration"] = duration
templates.env.filters["filesize"] = filesize
templates.env.filters["localtime"] = localtime
templates.env.filters["number"] = number

# (Beschriftung, Adresse, Icon) je Rolle. Neue Seiten kommen mit ihren Features dazu.
NAV = {
    "host": [
        ("Dashboard", "/", "home"),
        ("Freigaben", "/shares", "folder"),
        ("Clients", "/clients", "users"),
        ("Aktivität", "/activity", "activity"),
        ("Einstellungen", "/settings", "settings"),
    ],
    "client": [
        ("Dashboard", "/", "home"),
        ("Bibliothek", "/library", "library"),
        ("Neu", "/new", "new"),
        ("Aktivität", "/activity", "activity"),
        ("Einstellungen", "/settings", "settings"),
    ],
}
# Unterseiten, bei denen der Menüpunkt trotzdem hervorgehoben bleibt
NAV_ALIASES = {"/library": ("/browse", "/rules")}
ROLE_LABEL = {"host": "Host", "client": "Client"}

router = APIRouter(include_in_schema=False)


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session["flash"] = {"text": message, "kind": kind}


def render(
    request: Request, template: str, status_code: int = 200, **context
) -> HTMLResponse:
    """Rendert eine Seite mit Menü, Rolle und einmalig angezeigter Meldung."""
    role = request.app.state.settings.role
    path = request.url.path
    nav = [
        {
            "label": label,
            "href": href,
            "icon": icon,
            "active": path == href if href == "/" else path.startswith((href, *NAV_ALIASES.get(href, ()))),
        }
        for label, href, icon in NAV[role]
    ]
    context.setdefault("flash", request.session.pop("flash", None))
    return templates.TemplateResponse(
        request,
        template,
        {
            "role": role,
            "role_label": ROLE_LABEL[role],
            "combined": request.app.state.settings.combined,
            "other_role": "client" if role == "host" else "host",
            "other_label": ROLE_LABEL["client" if role == "host" else "host"],
            "nav": nav,
            "version": __version__,
            **context,
        },
        status_code=status_code,
    )


@router.get("/login")
def login_page(request: Request):
    if request.session.get("auth"):
        return RedirectResponse("/", status_code=303)
    settings = request.app.state.settings
    return render(
        request, "login.html", no_password=not settings.admin_password, bare=True
    )


@router.post("/login")
def login(request: Request, password: str = Form("")):
    settings = request.app.state.settings
    limiter = request.app.state.login_limiter
    client_ip = netutil.client_ip(request)

    if not settings.admin_password:
        return render(request, "login.html", 503, no_password=True, bare=True)
    if limiter.is_locked(client_ip):
        return render(
            request,
            "login.html",
            429,
            error="Zu viele Fehlversuche. Bitte eine Minute warten.",
            bare=True,
        )
    if not check_password(settings, password):
        limiter.register_failure(client_ip)
        return render(
            request, "login.html", 401, error="Falsches Passwort.", bare=True
        )

    limiter.register_success(client_ip)
    request.session.clear()
    request.session["auth"] = True
    return RedirectResponse("/", status_code=303)


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


_SERVICE_WORKER = """// Media Sync: macht die Seite installierbar. Es wird nichts zwischengespeichert.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
"""


@router.get("/manifest.webmanifest")
def manifest():
    """Beschreibung der App für „Zum Startbildschirm hinzufügen“ (ohne Login, enthält nichts Geheimes)."""
    data = {
        "name": "Media Sync",
        "short_name": "Media Sync",
        "description": "Medien zwischen zwei TrueNAS-Servern synchron halten",
        "lang": "de",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0a0f1e",
        "theme_color": "#4f46e5",
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    return JSONResponse(data, media_type="application/manifest+json")


@router.get("/sw.js")
def service_worker():
    return Response(_SERVICE_WORKER, media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@router.get("/favicon.ico")
def favicon():
    return FileResponse(BASE_DIR / "static" / "icons" / "favicon.ico", media_type="image/x-icon")
