"""Client: Bibliothek (alle Titel des Hosts als Kacheln, mit Suche und „Synchronisieren“ je Titel)."""

import sqlite3
import zlib
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Request

from app.auth import require_login
from app.client import connection as conn_mod
from app.client import selection as sel_mod
from app.client.hostapi import HostClient, HostError
from app.db import get_db
from app.web import render

router = APIRouter(tags=["client"], dependencies=[Depends(require_login)], include_in_schema=False)

POSTER_COLORS = 10
MAX_QUERY = 100


def poster_class(name: str) -> str:
    """Stabile Platzhalterfarbe je Titel (g1…g10), bis es echte Poster gibt."""
    return f"g{zlib.crc32(name.casefold().encode()) % POSTER_COLORS + 1}"


def library_url(q: str = "", share: int | None = None, show: str = "alle") -> str:
    params = {}
    if q:
        params["q"] = q
    if share is not None:
        params["share"] = share
    if show != "alle":
        params["show"] = show
    return "/library" + (f"?{urlencode(params)}" if params else "")


def build_titles(shares: list[dict], trees: dict[int, dict], selections) -> list[dict]:
    """Aus den Freigaben und ihren obersten Ordnern die Titel bauen. Jeder oberste Ordner ist ein Titel."""
    titles = []
    for share in shares:
        tree = trees.get(share["id"], {})
        for d in tree.get("dirs", []):
            name = d["name"]
            titles.append({
                "name": name, "share_id": share["id"], "share_name": share["name"], "path": name,
                "files": d["files"], "bytes": d["bytes"],
                "state": sel_mod.state_for(selections, share["id"], name),
                "poster": poster_class(name),
                "url": f"/browse?share={share['id']}&path={quote(name)}",
            })
    titles.sort(key=lambda t: (t["name"].casefold(), t["share_name"].casefold()))
    return titles


def filter_titles(titles: list[dict], q: str, share: int | None, show: str) -> list[dict]:
    needle = q.strip().casefold()
    out = []
    for t in titles:
        if share is not None and t["share_id"] != share:
            continue
        if needle and needle not in t["name"].casefold():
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
        except HostError as exc:
            context["error"] = str(exc)
        else:
            all_titles = build_titles(shares, trees, selections)
            context.update(shares=shares, total=len(all_titles), titles=filter_titles(all_titles, q, share, show))
    context["here"] = library_url(q, share, show)
    context["library_url"] = library_url
    return render(request, "client/library.html", **context)
