"""Client: Einstellungen (Verbindung zum Host)."""

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.auth import require_login
from app.client import connection as conn_mod
from app.client import sync as sync_mod
from app.client.connection import SettingsError
from app.db import get_db
from app.web import flash, render

router = APIRouter(tags=["client"], dependencies=[Depends(require_login)], include_in_schema=False)


def _page(request: Request, db: sqlite3.Connection, status_code: int = 200, **extra):
    connection = conn_mod.get_connection(db)
    engine = request.app.state.sync_engine
    context = {
        "connection": connection,
        "form_url": connection.url if connection else "",
        "form_proxy": connection.proxy or "" if connection else "",
        "interval_hours": sync_mod.get_interval_hours(db),
        "intervals": sync_mod.INTERVAL_CHOICES,
        "subdir": sync_mod.get_subdir(db),
        "target": engine.target_info(db),
    }
    context.update(extra)
    return render(request, "client/settings.html", status_code=status_code, **context)


def _test_and_store(request: Request, db: sqlite3.Connection) -> None:
    """Testet die gespeicherte Verbindung, merkt sich das Ergebnis und meldet es."""
    connection = conn_mod.get_connection(db)
    result = conn_mod.run_test(
        connection.url, connection.token, transport=request.app.state.http_transport, proxy=connection.proxy
    )
    conn_mod.store_result(db, result)
    # Die Einzelheiten stehen dauerhaft in der Statuskarte; der Hinweis bestätigt nur die Aktion.
    if result.ok:
        flash(request, "Verbindungstest erfolgreich.")
    else:
        flash(request, "Verbindungstest fehlgeschlagen. Der Grund steht unten.", "error")


@router.get("/settings")
def settings_page(request: Request, db: sqlite3.Connection = Depends(get_db)):
    return _page(request, db)


@router.post("/settings/connection")
def save_connection(
    request: Request,
    url: str = Form(""),
    token: str = Form(""),
    proxy: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        conn_mod.save_connection(db, url, token, proxy)
    except SettingsError as exc:
        return _page(request, db, 400, error=str(exc), form_url=url, form_proxy=proxy)
    _test_and_store(request, db)
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/connection/test")
def test_connection(request: Request, db: sqlite3.Connection = Depends(get_db)):
    if conn_mod.get_connection(db) is None:
        flash(request, "Es ist noch kein Host eingetragen.", "error")
    else:
        _test_and_store(request, db)
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/connection/delete")
def delete_connection(request: Request, db: sqlite3.Connection = Depends(get_db)):
    if conn_mod.delete_connection(db):
        flash(request, "Die Verbindung zum Host wurde entfernt. Bereits geladene Dateien bleiben unverändert.")
    return RedirectResponse("/settings", status_code=303)
