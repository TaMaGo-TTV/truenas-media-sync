"""Client: Neu auf dem Host (neue Titel und Folgen der letzten Tage, mit „Hinzufügen“)."""

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.auth import require_login
from app.client import connection as conn_mod
from app.client import meta as meta_mod
from app.client import news
from app.client import selection as sel_mod
from app.client.hostapi import HostClient, HostError
from app.db import get_db
from app.host.shares import ShareError
from app.web import flash, render

router = APIRouter(tags=["client"], dependencies=[Depends(require_login)], include_in_schema=False)

RANGES = {"30": ("30 Tage", 30), "7": ("7 Tage", 7), "1": ("Heute", 1)}
DONE_TEXT = {
    "datei": "Wird geladen", "staffel": "Staffel abonniert, neue Folgen kommen automatisch",
    "serie": "Serie abonniert, alles Neue kommt automatisch", "film": "Wird geladen",
    "indirect": "Schon über einen größeren Ordner gewählt",
}
UNDOABLE = ("datei", "staffel", "serie", "film")


def safe_back(target: str) -> str:
    if target.startswith("/new") and "//" not in target and "\\" not in target and "\n" not in target:
        return target
    return "/new"


def _fetch(request: Request, db: sqlite3.Connection, days: int) -> list[news.Entry]:
    connection = conn_mod.get_connection(db)
    with HostClient(connection, request.app.state.http_transport) as host:
        data = host.new_files(days)
    entries = news.group_new(data.get("files", []))
    with HostClient(connection, request.app.state.http_transport) as host:
        metas = meta_mod.load_meta(host, sorted({e.share_id for e in entries}))
    hide = meta_mod.hidden(db)
    for e in entries:
        e.meta = metas.get((e.share_id, e.key))
    selections = sel_mod.list_selections(db)
    for e in entries:
        news.set_status(e, selections)
    # 18+/Ecchi ausblenden gilt auch hier, aber nur für noch nicht gewählte Titel
    return [e for e in entries if not (meta_mod.is_hidden(e.meta, hide) and e.status == "none")]


@router.get("/new")
def new_page(request: Request, range: str = "30", open: int = 0, db: sqlite3.Connection = Depends(get_db)):
    range = range if range in RANGES else "30"
    context = {"no_host": conn_mod.get_connection(db) is None, "groups": [], "range": range, "ranges": RANGES,
               "only_open": bool(open), "total": 0, "done_text": DONE_TEXT, "undoable": UNDOABLE}
    if not context["no_host"]:
        try:
            entries = _fetch(request, db, RANGES[range][1])
        except HostError as exc:
            context["error"] = str(exc)
        else:
            context["total"] = len(entries)
            if open:
                entries = [e for e in entries if e.status in ("none", "partial")]
            context["groups"] = news.build_groups(entries)
    context["back"] = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return render(request, "client/new.html", **context)


def _find(request, db, share_id: int, key: str) -> news.Entry | None:
    return next((e for e in _fetch(request, db, 90) if e.share_id == share_id and e.key == key), None)


@router.post("/new/add")
def add(
    request: Request,
    share_id: int = Form(...),
    key: str = Form(...),
    scope: str = Form(...),
    back: str = Form("/new"),
    db: sqlite3.Connection = Depends(get_db),
):
    if conn_mod.get_connection(db) is None:
        flash(request, "Es ist noch kein Host eingetragen.", "error")
        return RedirectResponse("/settings", status_code=303)
    try:
        entry = _find(request, db, share_id, key)
        paths = entry.paths_for(scope) if entry else []
        if not paths:
            flash(request, "Das ist beim Host nicht mehr neu oder passt nicht. Die Liste wurde neu geladen.", "error")
        else:
            results = [sel_mod.add(db, share_id, entry.share_name, p) for p in paths]
            if all(r == "inherited" for r in results):
                flash(request, f"„{entry.title}“ gehört schon zu einem gewählten größeren Ordner.", "error")
            else:
                flash(request, f"„{entry.title}“ – {DONE_TEXT[scope if scope in DONE_TEXT else 'datei']}.")
    except (HostError, ShareError) as exc:
        flash(request, str(exc), "error")
    return RedirectResponse(safe_back(back), status_code=303)


@router.post("/new/undo")
def undo(
    request: Request,
    share_id: int = Form(...),
    key: str = Form(...),
    back: str = Form("/new"),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        entry = _find(request, db, share_id, key)
        if entry is None:
            flash(request, "Das ist beim Host nicht mehr neu. Entferne die Auswahl in der Bibliothek.", "error")
        elif entry.status not in UNDOABLE:
            flash(request, "Diese Auswahl kommt von einem größeren Ordner. Nimm sie dort heraus (Bibliothek).", "error")
        else:
            for path in entry.all_paths():
                sel_mod.remove_path(db, share_id, path)
            flash(request, f"„{entry.title}“ wird nicht mehr synchronisiert.")
    except (HostError, ShareError) as exc:
        flash(request, str(exc), "error")
    return RedirectResponse(safe_back(back), status_code=303)
