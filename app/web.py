"""Gemeinsame Teile der Weboberfläche: Templates, Login-Seiten, Menü."""

from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app import __version__
from app.auth import check_password

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=BASE_DIR / "templates")

# (Beschriftung, Adresse, Icon) je Rolle. Neue Seiten kommen mit ihren Features dazu.
NAV = {
    "host": [("Dashboard", "/", "home"), ("Freigaben", "/shares", "folder")],
    "client": [("Dashboard", "/", "home")],
}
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
            "active": path == href if href == "/" else path.startswith(href),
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
    client_ip = request.client.host if request.client else "unbekannt"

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
