"""Host: Dashboard und Freigaben."""

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.auth import require_login
from app.db import get_db
from app.host import shares as shares_mod
from app.host.shares import ShareError
from app.web import flash, render

router = APIRouter(tags=["host"], dependencies=[Depends(require_login)], include_in_schema=False)


@router.get("/")
def dashboard(request: Request, db: sqlite3.Connection = Depends(get_db)):
    settings = request.app.state.settings
    return render(
        request,
        "host/dashboard.html",
        share_count=len(shares_mod.list_shares(db)),
        data_ok=settings.data_dir.is_dir(),
        data_dir=str(settings.data_dir),
    )


@router.get("/shares")
def shares_page(request: Request, db: sqlite3.Connection = Depends(get_db)):
    return render(request, "host/shares.html", shares=shares_mod.list_shares(db))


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
    flash(request, f"Freigabe „{share.name}“ wurde angelegt.")
    return RedirectResponse("/shares", status_code=303)


@router.post("/shares/{share_id}/delete")
def share_delete(request: Request, share_id: int, db: sqlite3.Connection = Depends(get_db)):
    if shares_mod.delete_share(db, share_id):
        flash(request, "Freigabe wurde entfernt. Die Dateien bleiben unverändert.")
    else:
        flash(request, "Diese Freigabe gibt es nicht mehr.", "error")
    return RedirectResponse("/shares", status_code=303)
