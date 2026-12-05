"""Host: Dashboard und Freigaben."""

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app import charts
from app.auth import require_login
from app.db import get_db
from app.host import clients as clients_mod
from app.host import indexer as indexer_mod
from app.host import shares as shares_mod
from app.host.shares import ShareError
from app.web import flash, render, templates

router = APIRouter(tags=["host"], dependencies=[Depends(require_login)], include_in_schema=False)


def _scan_context(request: Request, db: sqlite3.Connection) -> dict:
    indexer = request.app.state.indexer
    totals = indexer_mod.totals(db)
    percent = round(totals["hashed"] * 100 / totals["files"]) if totals["files"] else 0
    return {
        "progress": indexer.status(),
        "last": indexer_mod.last_run(db),
        "totals": totals,
        "hash_percent": percent,
        "hash_files": indexer.hash_files,
        "interval_hours": indexer.interval_hours,
        "watch": indexer.watch_status(db),
    }


@router.get("/")
def dashboard(request: Request, db: sqlite3.Connection = Depends(get_db)):
    settings = request.app.state.settings
    share_stats = indexer_mod.share_totals(db)
    share_parts = charts.donut_segments(
        [(sh.name, share_stats.get(sh.id, {}).get("bytes", 0)) for sh in shares_mod.list_shares(db)]
    )
    return render(
        request,
        "host/dashboard.html",
        share_count=len(shares_mod.list_shares(db)),
        share_parts=share_parts,
        clients=clients_mod.list_clients(db),
        data_ok=settings.data_dir.is_dir(),
        data_dir=str(settings.data_dir),
        **_scan_context(request, db),
    )


@router.get("/scan/progress")
def scan_progress(request: Request, db: sqlite3.Connection = Depends(get_db)):
    """Nur der Fortschrittskasten. Die Seite holt ihn alle paar Sekunden neu."""
    return templates.TemplateResponse(
        request, "host/_scan_progress.html", _scan_context(request, db)
    )


@router.post("/scan/start")
def scan_start(request: Request, db: sqlite3.Connection = Depends(get_db)):
    if not shares_mod.list_shares(db):
        flash(request, "Lege zuerst eine Freigabe an, dann kann gescannt werden.", "error")
    elif request.app.state.indexer.start():
        flash(request, "Scan gestartet.")
    else:
        flash(request, "Es läuft bereits ein Scan.", "error")
    return RedirectResponse("/", status_code=303)


@router.post("/scan/cancel")
def scan_cancel(request: Request):
    request.app.state.indexer.cancel()
    flash(request, "Scan wird abgebrochen. Bisherige Ergebnisse bleiben erhalten.")
    return RedirectResponse("/", status_code=303)


@router.get("/shares")
def shares_page(request: Request, db: sqlite3.Connection = Depends(get_db)):
    return render(
        request,
        "host/shares.html",
        shares=shares_mod.list_shares(db),
        stats=indexer_mod.share_totals(db),
    )


def _browse(request: Request, rel: str, name: str = "", error: str | None = None, status=200):
    """Ordner-Auswahl: zeigt die Unterordner von `rel` unter dem Datenordner."""
    data_dir = request.app.state.settings.data_dir
    try:
        rel = shares_mod.normalize_path(rel)
        subdirs = shares_mod.list_subdirs(data_dir, rel)
    except ShareError as exc:
        rel, subdirs, error, status = "", [], str(exc), 400
        try:
            subdirs = shares_mod.list_subdirs(data_dir, "")
        except ShareError:
            pass

    parts = rel.split("/") if rel else []
    crumbs = [{"name": "Datenordner", "path": ""}] + [
        {"name": p, "path": "/".join(parts[: i + 1])} for i, p in enumerate(parts)
    ]
    entries = [{"name": d, "path": f"{rel}/{d}" if rel else d} for d in subdirs]
    return render(
        request,
        "host/share_new.html",
        status_code=status,
        rel=rel,
        crumbs=crumbs,
        entries=entries,
        name=name or (parts[-1] if parts else ""),
        error=error,
    )


@router.get("/shares/new")
def share_new(request: Request, path: str = ""):
    return _browse(request, path)


@router.post("/shares")
def share_create(
    request: Request,
    name: str = Form(""),
    path: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),
):
    settings = request.app.state.settings
    try:
        share = shares_mod.add_share(db, settings.data_dir, name, path)
    except ShareError as exc:
        return _browse(request, path, name=name, error=str(exc), status=400)
    request.app.state.indexer.refresh_watcher()
    flash(request, f"Freigabe „{share.name}“ wurde angelegt.")
    return RedirectResponse("/shares", status_code=303)


@router.post("/shares/{share_id}/delete")
def share_delete(request: Request, share_id: int, db: sqlite3.Connection = Depends(get_db)):
    if shares_mod.delete_share(db, share_id):
        request.app.state.indexer.refresh_watcher()
        flash(request, "Freigabe wurde entfernt. Die Dateien bleiben unverändert.")
    else:
        flash(request, "Diese Freigabe gibt es nicht mehr.", "error")
    return RedirectResponse("/shares", status_code=303)
