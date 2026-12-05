"""Client: Durchsuchen (Ordner des Hosts ansehen und zum Sync anhaken)."""

import sqlite3
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.auth import require_login
from app.client import connection as conn_mod
from app.client import selection as sel_mod
from app.client.hostapi import HostClient, HostError
from app.db import get_db
from app.host.shares import ShareError, normalize_path
from app.web import flash, render

router = APIRouter(tags=["client"], dependencies=[Depends(require_login)], include_in_schema=False)


def safe_back(target: str) -> str:
    """Nur Adressen innerhalb von „Bibliothek“/„Durchsuchen“ zulassen (kein Weiterleiten auf fremde Seiten)."""
    if (target.startswith("/browse") or target.startswith("/library")) and "//" not in target and "\\" not in target and "\n" not in target:
        return target
    return "/browse"


def browse_url(share_id: int | None = None, path: str = "") -> str:
    if share_id is None:
        return "/browse"
    url = f"/browse?share={share_id}"
    return url + f"&path={quote(path)}" if path else url


@router.get("/browse")
def browse(request: Request, share: int | None = None, path: str = "", db: sqlite3.Connection = Depends(get_db)):
    connection = conn_mod.get_connection(db)
    selections = sel_mod.list_selections(db)
    context = {"selections": selections, "no_host": connection is None, "rows": [], "files": [], "crumbs": []}
    if connection is None:
        return render(request, "client/browse.html", **context)

    try:
        rel = normalize_path(path)
        with HostClient(connection, request.app.state.http_transport) as host:
            if share is None:
                data = host.manifest()
                context["rows"] = [
                    {
                        "name": s["name"], "files": s["files"], "bytes": s["bytes"], "share_id": s["id"],
                        "path": "", "url": browse_url(s["id"]),
                        "state": sel_mod.state_for(selections, s["id"], ""),
                    }
                    for s in data.get("shares", [])
                ]
                context["empty_hint"] = "Der Host hat diesem Client noch keine Freigabe zugewiesen."
            else:
                data = host.tree(share, rel)
                share_name = data["share"]["name"]
                parts = rel.split("/") if rel else []
                context["crumbs"] = [{"name": "Bibliothek", "url": "/library"}, {"name": "Freigaben", "url": "/browse"}, {"name": share_name, "url": browse_url(share)}] + [
                    {"name": p, "url": browse_url(share, "/".join(parts[: i + 1]))} for i, p in enumerate(parts)
                ]
                context["share_id"], context["share_name"], context["rel"] = share, share_name, rel
                context["here_state"] = sel_mod.state_for(selections, share, rel)
                context["rows"] = [
                    {
                        "name": d["name"], "files": d["files"], "bytes": d["bytes"], "share_id": share,
                        "path": f"{rel}/{d['name']}" if rel else d["name"],
                        "url": browse_url(share, f"{rel}/{d['name']}" if rel else d["name"]),
                        "state": sel_mod.state_for(selections, share, f"{rel}/{d['name']}" if rel else d["name"]),
                    }
                    for d in data.get("dirs", [])
                ]
                context["files"] = [
                    {**f, "share_id": share, "path": f"{rel}/{f['name']}" if rel else f["name"],
                     "state": sel_mod.state_for(selections, share, f"{rel}/{f['name']}" if rel else f["name"])}
                    for f in data.get("files", [])
                ]
                context["files_total"] = data.get("files_total", len(context["files"]))
                context["empty_hint"] = "In diesem Ordner gibt es keine weiteren Unterordner."
    except (HostError, ShareError) as exc:
        context["error"] = str(exc)
    context["share_name_for_form"] = context.get("share_name", "")
    context["back"] = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return render(request, "client/browse.html", **context)


@router.post("/browse/toggle")
def toggle(
    request: Request,
    share_id: int = Form(...),
    share_name: str = Form(""),
    path: str = Form(""),
    back: str = Form("/browse"),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        result = sel_mod.toggle(db, share_id, share_name, path)
    except ShareError as exc:
        flash(request, str(exc), "error")
    else:
        label = f"{share_name}/{normalize_path(path)}" if normalize_path(path) else share_name
        if result == "added":
            flash(request, f"„{label}“ wird synchronisiert.")
        elif result == "removed":
            flash(request, f"„{label}“ wird nicht mehr synchronisiert.")
        else:
            flash(
                request,
                "Dieser Ordner gehört schon zu einem gewählten übergeordneten Ordner. "
                "Wähle dort ab, wenn du ihn nicht willst, oder schließe ihn mit einer Regel aus.",
                "error",
            )
    return RedirectResponse(safe_back(back), status_code=303)


@router.post("/selection/{selection_id}/delete")
def remove_selection(
    request: Request, selection_id: int, back: str = Form("/browse"), db: sqlite3.Connection = Depends(get_db)
):
    if sel_mod.remove(db, selection_id):
        flash(request, "Die Auswahl wurde entfernt.")
    return RedirectResponse(safe_back(back), status_code=303)
