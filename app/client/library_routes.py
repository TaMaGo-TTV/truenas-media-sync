"""Client: Bibliothek (alle Titel des Hosts als Kacheln, mit Suche und „Synchronisieren“ je Titel)."""

import sqlite3
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from app.auth import require_login
from app.client import connection as conn_mod
from app.client import meta as meta_mod
from app.client import selection as sel_mod
from app.client.hostapi import HostClient, HostError
from app.db import get_db
from app.host.shares import ShareError, normalize_path
from app.web import poster_class, render

router = APIRouter(tags=["client"], dependencies=[Depends(require_login)], include_in_schema=False)

MAX_QUERY = 100


def library_url(q: str = "", share: int | None = None, show: str = "alle") -> str:
    params = {}
    if q:
        params["q"] = q
    if share is not None:
        params["share"] = share
    if show != "alle":
        params["show"] = show
    return "/library" + (f"?{urlencode(params)}" if params else "")


def build_titles(shares: list[dict], trees: dict[int, dict], selections, metas: dict | None = None) -> list[dict]:
    """Aus den Freigaben und ihren obersten Ordnern die Titel bauen. Jeder oberste Ordner ist ein Titel."""
    metas = metas or {}
    titles = []
    for share in shares:
        tree = trees.get(share["id"], {})
        for d in tree.get("dirs", []):
            name = d["name"]
            m = metas.get((share["id"], name))
            titles.append({
                "folder": name, "meta": m, "has_poster": bool(m and m.get("poster")),
                "adult": bool(m and m.get("adult")), "ecchi": bool(m and m.get("ecchi")),
                "info": f"/title?share={share['id']}&title={quote(name)}",
                "name": (m or {}).get("title") or name, "share_id": share["id"], "share_name": share["name"], "path": name,
                "files": d["files"], "bytes": d["bytes"],
                "state": sel_mod.state_for(selections, share["id"], name),
                "poster": poster_class(name),
                "url": f"/browse?share={share['id']}&path={quote(name)}",
            })
    titles.sort(key=lambda t: (t["name"].casefold(), t["share_name"].casefold()))
    return titles


def filter_titles(titles: list[dict], q: str, share: int | None, show: str, hide: dict | None = None) -> list[dict]:
    needle = q.strip().casefold()
    hide = hide or {"adult": False, "ecchi": False}
    out = []
    for t in titles:
        if meta_mod.is_hidden(t.get("meta"), hide) and t["state"] == "none":
            continue  # Gewählte Titel bleiben sichtbar, auch wenn man 18+ ausblendet (sonst verschwindet etwas Synchronisiertes)
        if share is not None and t["share_id"] != share:
            continue
        if needle and needle not in t["name"].casefold() and needle not in t.get("folder", "").casefold():
            continue
        if show == "gewaehlt" and t["state"] not in ("selected", "inherited", "partial"):
            continue
        out.append(t)
    return out


@router.get("/library")
def library(
    request: Request, q: str = "", share: int | None = None, show: str = "alle", db: sqlite3.Connection = Depends(get_db)
):
    q = q.strip()[:MAX_QUERY]
    show = show if show in ("alle", "gewaehlt") else "alle"
    connection = conn_mod.get_connection(db)
    selections = sel_mod.list_selections(db)
    context = {"no_host": connection is None, "titles": [], "shares": [], "q": q, "share": share, "show": show,
               "total": 0, "chosen": len(selections)}
    if connection is not None:
        try:
            with HostClient(connection, request.app.state.http_transport) as host:
                shares = host.manifest().get("shares", [])
                trees = {s["id"]: host.tree(s["id"], "") for s in shares}
                metas = meta_mod.load_meta(host, [s["id"] for s in shares])
        except HostError as exc:
            context["error"] = str(exc)
        else:
            hide = meta_mod.hidden(db)
            all_titles = build_titles(shares, trees, selections, metas)
            context.update(shares=shares, total=len(all_titles), hide=hide, has_meta=bool(metas),
                           titles=filter_titles(all_titles, q, share, show, hide))
    context.setdefault("hide", meta_mod.hidden(db))
    context["here"] = library_url(q, share, show)
    context["library_url"] = library_url
    return render(request, "client/library.html", **context)


@router.post("/library/hide")
def hide_toggle(request: Request, which: str = Form(...), back: str = Form("/library"), db: sqlite3.Connection = Depends(get_db)):
    """Schalter „18+ ausblenden“ / „Ecchi ausblenden“."""
    current = meta_mod.hidden(db)
    if which in current:
        meta_mod.set_hidden(db, which, not current[which])
    return RedirectResponse(back if back.startswith("/library") and "//" not in back and "\\" not in back else "/library", status_code=303)


@router.get("/poster")
def poster(request: Request, share: int, title: str, db: sqlite3.Connection = Depends(get_db)):
    """Poster eines Titels, vom Host geholt (der Browser darf den Host nicht selbst fragen, er hat keinen Token)."""
    connection = conn_mod.get_connection(db)
    if connection is None:
        raise HTTPException(404)
    try:
        with HostClient(connection, request.app.state.http_transport) as host:
            found = host.poster(share, title)
    except HostError:
        found = None
    if not found:
        raise HTTPException(404)
    return Response(found[0], media_type=found[1], headers={"Cache-Control": "private, max-age=86400"})


@router.get("/title")
def title_page(request: Request, share: int, title: str, db: sqlite3.Connection = Depends(get_db)):
    """Info zu einem Titel: Poster, Beschreibung, Tags, Staffeln mit Auswahl."""
    connection = conn_mod.get_connection(db)
    if connection is None:
        return render(request, "client/title.html", no_host=True)
    context = {"no_host": False, "share": share, "folder": title, "meta": None, "dirs": [], "files": []}
    selections = sel_mod.list_selections(db)
    try:
        rel = normalize_path(title)
        with HostClient(connection, request.app.state.http_transport) as host:
            tree = host.tree(share, rel)
            context["meta"] = meta_mod.load_meta(host, [share]).get((share, rel))
        share_name = tree["share"]["name"]
        context.update(
            share_name=share_name, state=sel_mod.state_for(selections, share, rel), path=rel,
            dirs=[{"name": d["name"], "files": d["files"], "bytes": d["bytes"], "path": f"{rel}/{d['name']}",
                   "state": sel_mod.state_for(selections, share, f"{rel}/{d['name']}"),
                   "url": f"/browse?share={share}&path={quote(rel + '/' + d['name'])}"} for d in tree.get("dirs", [])],
            files=tree.get("files", []), files_total=tree.get("files_total", 0),
            files_bytes=sum(f["size"] for f in tree.get("files", [])),
            browse=f"/browse?share={share}&path={quote(rel)}",
        )
    except (HostError, ShareError) as exc:
        context["error"] = str(exc)
    context["back"] = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return render(request, "client/title.html", **context)
