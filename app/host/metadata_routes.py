"""Host: Einstellungen → Metadaten (Quelle je Freigabe, TMDB-Schlüssel, Abgleich, falsche Treffer korrigieren)."""

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.auth import require_login
from app.db import get_db
from app.host import metadata as meta
from app.host import shares as shares_mod
from app.web import flash

router = APIRouter(tags=["settings"], dependencies=[Depends(require_login)], include_in_schema=False)

BACK = "/settings#tab-meta"
REVIEW_LIMIT = 100
SOURCE_LABELS = {"aus": "Aus", "anilist": "AniList (Anime)", "tmdb": "TMDB (Filme und Serien)"}


def page_context(request: Request, db: sqlite3.Connection) -> dict:
    key = meta.get_key(db)
    shares = []
    for share in shares_mod.list_shares(db):
        counts = {r["status"]: r["n"] for r in db.execute(
            "SELECT status, COUNT(*) AS n FROM media_titles WHERE share_id = ? GROUP BY status", (share.id,))}
        shares.append({"id": share.id, "name": share.name, "source": meta.get_source(db, share.id),
                       "ok": counts.get("ok", 0), "none": counts.get("none", 0), "error": counts.get("error", 0),
                       "folders": len(meta.title_folders(db, share.id))})
    review = db.execute(
        "SELECT m.share_id, s.name AS share_name, m.folder, m.status, m.manual, m.title, m.source, m.error "
        "FROM media_titles m JOIN shares s ON s.id = m.share_id WHERE m.status != 'ok' OR m.manual = 1 "
        "ORDER BY (m.status = 'ok'), s.name COLLATE NOCASE, m.folder COLLATE NOCASE LIMIT ?", (REVIEW_LIMIT,)
    ).fetchall()
    return {"has_key": bool(key), "key_hint": meta.key_hint(key), "shares": shares, "status": request.app.state.metadata.status(),
            "review": review, "source_labels": SOURCE_LABELS}


@router.post("/settings/metadata/key")
def save_key(request: Request, key: str = Form(""), db: sqlite3.Connection = Depends(get_db)):
    key = key.strip()
    if not key:
        meta.set_setting(db, meta.KEY_SETTING, "")
        flash(request, "Der TMDB-Schlüssel wurde entfernt.")
    elif not meta.valid_key(key):
        flash(request, "Das sieht nicht wie ein TMDB-Schlüssel aus (Buchstaben und Ziffern, mindestens 8 Zeichen).", "error")
    else:
        meta.set_setting(db, meta.KEY_SETTING, key)
        flash(request, f"TMDB-Schlüssel gespeichert (endet auf …{meta.key_hint(key)}).")
    return RedirectResponse(BACK, status_code=303)


@router.post("/settings/metadata/source")
def save_source(request: Request, share_id: int = Form(...), source: str = Form(...), db: sqlite3.Connection = Depends(get_db)):
    share = next((s for s in shares_mod.list_shares(db) if s.id == share_id), None)
    if share is None:
        flash(request, "Diese Freigabe gibt es nicht (mehr).", "error")
    else:
        try:
            meta.set_source(db, share_id, source)
        except meta.MetaError as exc:
            flash(request, str(exc), "error")
        else:
            flash(request, f"„{share.name}“: Quelle {SOURCE_LABELS[source]}." + (
                " Der Abgleich beginnt in den nächsten Minuten, oder starte ihn mit „Jetzt abgleichen“." if source != "aus" else ""))
            if source == "tmdb" and not meta.get_key(db):
                flash(request, "Für TMDB fehlt noch der Schlüssel (siehe oben).", "error")
    return RedirectResponse(BACK, status_code=303)


@router.post("/settings/metadata/run")
def run(request: Request, db: sqlite3.Connection = Depends(get_db)):
    if not any(meta.get_source(db, s.id) != "aus" for s in shares_mod.list_shares(db)):
        flash(request, "Wähle zuerst für mindestens eine Freigabe eine Quelle.", "error")
    elif request.app.state.metadata.trigger():
        flash(request, "Der Abgleich läuft im Hintergrund. Die Seite zeigt gleich den Stand.")
    else:
        flash(request, "Es läuft schon ein Abgleich.", "error")
    return RedirectResponse(BACK, status_code=303)


@router.post("/settings/metadata/fix")
def fix(
    request: Request,
    share_id: int = Form(...),
    folder: str = Form(...),
    source: str = Form(...),
    text: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),
):
    known = db.execute("SELECT 1 FROM shares WHERE id = ?", (share_id,)).fetchone()
    if not known or folder not in meta.title_folders(db, share_id):
        flash(request, "Diesen Titel gibt es nicht (mehr).", "error")
    else:
        try:
            name = request.app.state.metadata.fix(share_id, folder, source, text)
        except meta.MetaError as exc:
            flash(request, str(exc), "error")
        else:
            flash(request, f"„{folder}“ ist jetzt „{name}“ (von Hand gesetzt, wird nicht mehr automatisch geändert).")
    return RedirectResponse(BACK, status_code=303)
