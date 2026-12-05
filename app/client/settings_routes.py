"""Client: Einstellungen (Verbindung zum Host)."""

import json
import sqlite3
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.auth import require_login
from app.client import connection as conn_mod
from app.client import speedtest as speed_mod
from app.client import sync as sync_mod
from app.client.hostapi import HostClient, HostError
from app.client.kv import get_setting, set_setting
from app.client.connection import SettingsError
from app.db import get_db
from app.notify_routes import page_context as notify_context
from app.host.bandwidth import DAY_NAMES, format_minutes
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
        "speed": _last_speedtest(db),
        "window": sync_mod.get_sync_window(db),
        "day_names": DAY_NAMES,
        "format_minutes": format_minutes,
        "notify": notify_context(request, db),
        "delete": sync_mod.get_delete_settings(db),
        "delete_modes": sync_mod.DELETE_MODES,
    }
    context.update(extra)
    return render(request, "client/settings.html", status_code=status_code, **context)


def _last_speedtest(db: sqlite3.Connection) -> dict | None:
    raw = get_setting(db, "speedtest_last")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    data["hints"] = speed_mod.interpret(
        speed_mod.from_dict("Netzwerk", data["network"]) if data.get("network") else None,
        speed_mod.from_dict("Datei", data["disk"]) if data.get("disk") else None,
        speed_mod.from_dict("Parallel", data["parallel"]) if data.get("parallel") else None,
    )
    data["at_text"] = datetime.fromtimestamp(data["at"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return data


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


@router.post("/settings/speedtest")
def speedtest(request: Request, db: sqlite3.Connection = Depends(get_db)):
    connection = conn_mod.get_connection(db)
    if connection is None:
        flash(request, "Es ist noch kein Host eingetragen.", "error")
        return RedirectResponse("/settings", status_code=303)
    try:
        with HostClient(connection, request.app.state.http_transport) as host:
            result = speed_mod.run_speedtest(host)
    except HostError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/settings", status_code=303)
    set_setting(db, "speedtest_last", json.dumps(result))
    db.commit()
    flash(request, "Geschwindigkeitstest fertig.")
    return RedirectResponse("/settings#speedtest", status_code=303)


@router.post("/settings/deletions")
def save_deletions(
    request: Request,
    mode: str = Form("behalten"),
    trash_days: str = Form(""),
    pause_pct: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        settings = sync_mod.save_delete_settings(db, mode, trash_days, pause_pct)
    except sync_mod.SyncError as exc:
        return _page(request, db, 400, error=str(exc))
    flash(request, "Gespeichert: " + dict(sync_mod.DELETE_MODES)[settings.mode] + ".")
    return RedirectResponse("/settings#geloescht", status_code=303)


@router.get("/settings/deletions/preview")
def deletions_preview(request: Request):
    """Zeigt, was der nächste Sync umbenennen oder entfernen würde. Verändert nichts."""
    engine = request.app.state.sync_engine
    if engine.status().running:
        flash(request, "Es läuft gerade ein Sync. Die Vorschau gibt es danach.", "error")
        return RedirectResponse("/settings#geloescht", status_code=303)
    return render(request, "client/deletions_preview.html", result=engine.preview_changes(), limit=100)


@router.post("/settings/connection/delete")
def delete_connection(request: Request, db: sqlite3.Connection = Depends(get_db)):
    if conn_mod.delete_connection(db):
        flash(request, "Die Verbindung zum Host wurde entfernt. Bereits geladene Dateien bleiben unverändert.")
    return RedirectResponse("/settings", status_code=303)
