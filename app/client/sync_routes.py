"""Client: Sync starten und überwachen, Aktivität, Zeitplan."""

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.auth import require_login
from app.client import connection as conn_mod
from app.client import selection as sel_mod
from app.client import sync as sync_mod
from app.client import syncstore as store
from app.client.sync import SyncError
from app.db import get_db
from app.web import flash, render, templates

router = APIRouter(tags=["client"], dependencies=[Depends(require_login)], include_in_schema=False)

KIND_LABELS = {
    "geladen": "Geladen", "übernommen": "Übernommen", "konflikt": "Konflikt",
    "übersprungen": "Übersprungen", "fehler": "Fehler", "umbenannt": "Umbenannt", "entfernt": "Entfernt",
    "pausiert": "Pausiert", "hinweis": "Hinweis",
}
VIEWS = [("alle", "Alles"), ("probleme", "Probleme"), ("geladen", "Geladen")]


def sync_context(request: Request, db: sqlite3.Connection) -> dict:
    engine = request.app.state.sync_engine
    nxt = engine.next_run_at(db)
    return {
        "progress": engine.status(),
        "last_run": store.last_run(db),
        "next_run": store.format_time(nxt) if nxt else None,
        "interval_hours": sync_mod.get_interval_hours(db),
        "window_label": (lambda w: w.label if w else None)(sync_mod.get_sync_window(db)),
    }


@router.post("/sync/start")
def sync_start(request: Request, confirm_deletions: str = Form(""), db: sqlite3.Connection = Depends(get_db)):
    if conn_mod.get_connection(db) is None:
        flash(request, "Es ist noch kein Host eingetragen. Das geht unter „Einstellungen“.", "error")
    elif not sel_mod.list_selections(db):
        flash(request, "Es ist noch kein Ordner ausgewählt. Das geht unter „Durchsuchen“.", "error")
    elif request.app.state.sync_engine.start("manuell", confirm_deletions=confirm_deletions == "1"):
        flash(request, "Sync gestartet, gelöschte Dateien werden entfernt." if confirm_deletions == "1" else "Sync gestartet.")
    else:
        flash(request, "Es läuft bereits ein Sync.", "error")
    return RedirectResponse("/", status_code=303)


@router.post("/sync/cancel")
def sync_cancel(request: Request):
    request.app.state.sync_engine.cancel()
    flash(request, "Sync wird abgebrochen. Angefangene Dateien werden beim nächsten Mal fortgesetzt.")
    return RedirectResponse("/", status_code=303)


@router.get("/sync/progress")
def sync_progress(request: Request, db: sqlite3.Connection = Depends(get_db)):
    """Nur der Fortschrittskasten. Die Seite holt ihn alle paar Sekunden neu."""
    return templates.TemplateResponse(request, "client/_sync_progress.html", sync_context(request, db))


@router.get("/activity")
def activity(request: Request, view: str = "alle", db: sqlite3.Connection = Depends(get_db)):
    if view not in store.FILTERS:
        view = "alle"
    return render(
        request,
        "client/activity.html",
        runs=store.recent_runs(db),
        events=store.recent_events(db, view),
        view=view,
        views=VIEWS,
        kind_labels=KIND_LABELS,
        **sync_context(request, db),
    )


@router.post("/settings/sync")
def save_schedule(
    request: Request,
    interval: str = Form("0"),
    subdir: str = Form(""),
    window_enabled: str = Form(""),
    window_days: list[int] = Form([]),
    window_start: str = Form(""),
    window_end: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        # Erst alles prüfen, dann speichern: bei einem Fehler bleibt der bisherige Zeitplan unverändert.
        window = sync_mod.parse_sync_window(window_enabled == "1", window_days, window_start, window_end)
        sync_mod.save_schedule(db, interval, subdir)
        sync_mod.set_sync_window(db, window)
    except SyncError as exc:
        flash(request, str(exc), "error")
    else:
        flash(request, "Zeitplan und Ziel wurden gespeichert.")
    return RedirectResponse("/settings", status_code=303)
