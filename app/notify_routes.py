"""Einstellungen für Benachrichtigungen (Host und Client): speichern, Testnachricht, zurücksetzen."""

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app import notify
from app.auth import require_login
from app.db import get_db
from app.web import flash

router = APIRouter(tags=["notify"], dependencies=[Depends(require_login)], include_in_schema=False)
BACK = "/settings#benachrichtigungen"


def page_context(request: Request, db: sqlite3.Connection) -> dict:
    """Für die Einstellungsseiten: der Bereich „Benachrichtigungen“ (mit den Eingaben des letzten Versuchs)."""
    return notify.page_context(db, request.app.state.settings.role, request.session.pop("notify_form", None))


@router.post("/settings/notifications")
def save(
    request: Request,
    provider: str = Form("aus"),
    ntfy_url: str = Form(""),
    ntfy_topic: str = Form(""),
    ntfy_token: str = Form(""),
    tg_token: str = Form(""),
    tg_chat: str = Form(""),
    name: str = Form(""),
    sync_done: str = Form("aenderungen"),
    events: list[str] = Form([]),
    db: sqlite3.Connection = Depends(get_db),
):
    role = request.app.state.settings.role
    allowed = {key for key, _ in notify.EVENTS[role]}
    try:
        config = notify.save_config(db, role, provider, ntfy_url, ntfy_topic, ntfy_token, tg_token, tg_chat, name,
                                    sync_done, set(events) & allowed)
    except notify.NotifyError as exc:
        # Die Eingaben (ohne Tokens) bleiben für den nächsten Versuch stehen.
        request.session["notify_form"] = {"provider": provider, "ntfy_url": ntfy_url, "ntfy_topic": ntfy_topic,
                                          "tg_chat": tg_chat, "name": name, "sync_done": sync_done}
        flash(request, str(exc), "error")
    else:
        flash(request, "Benachrichtigungen gespeichert." if config.provider != "aus" else "Benachrichtigungen sind aus.")
    return RedirectResponse(BACK, status_code=303)


@router.post("/settings/notifications/test")
def test(request: Request):
    ok, text = request.app.state.notifier.send_test()
    flash(request, "Testnachricht gesendet. Sie sollte gleich auf dem Handy ankommen." if ok
          else f"Testnachricht fehlgeschlagen: {text}", "ok" if ok else "error")
    return RedirectResponse(BACK, status_code=303)


@router.post("/settings/notifications/reset")
def reset(request: Request, db: sqlite3.Connection = Depends(get_db)):
    notify.reset_config(db)
    flash(request, "Alle Angaben zu Benachrichtigungen wurden gelöscht, auch gespeicherte Tokens.")
    return RedirectResponse(BACK, status_code=303)
