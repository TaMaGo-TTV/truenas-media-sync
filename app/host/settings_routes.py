"""Host: Einstellungen (Bandbreitenlimit mit Zeitfenstern)."""

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.auth import require_login
from app.db import get_db
from app.host import bandwidth as bw
from app.web import flash, render

router = APIRouter(tags=["settings"], dependencies=[Depends(require_login)], include_in_schema=False)


def _page(request: Request, db: sqlite3.Connection, status_code: int = 200, **extra):
    policy = request.app.state.policy
    throttle = request.app.state.throttle
    default_bps = bw.get_default(db)
    active = policy.current()
    context = {
        "default_text": bw.to_mbs(default_bps) if default_bps else "",
        "default_bps": default_bps,
        "windows": bw.list_windows(db),
        "active": active,
        "speed": throttle.speed(),
        "day_names": bw.DAY_NAMES,
        "form": {"days": set(range(7)), "start": "22:00", "end": "06:00", "limit": ""},
        "bw": bw,
    }
    context.update(extra)
    return render(request, "host/settings.html", status_code=status_code, **context)


@router.get("/settings")
def settings_page(request: Request, db: sqlite3.Connection = Depends(get_db)):
    return _page(request, db)


@router.post("/settings/bandwidth")
def save_default(request: Request, limit: str = Form(""), db: sqlite3.Connection = Depends(get_db)):
    try:
        bps = bw.set_default(db, limit)
    except bw.BandwidthError as exc:
        return _page(request, db, status_code=400, error=str(exc), default_text=limit)
    request.app.state.policy.invalidate()
    flash(request, f"Standardlimit gespeichert: {bw.to_mbs(bps)} MB/s." if bps else "Standardlimit: unbegrenzt.")
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/bandwidth/windows")
def add_window(
    request: Request,
    days: list[int] = Form([]),
    start: str = Form(""),
    end: str = Form(""),
    limit: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        window = bw.add_window(db, days, start, end, limit)
    except bw.BandwidthError as exc:
        form = {"days": set(days), "start": start, "end": end, "limit": limit}
        return _page(request, db, status_code=400, error=str(exc), form=form)
    request.app.state.policy.invalidate()
    flash(request, f"Zeitfenster „{window.label}“ wurde hinzugefügt.")
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/bandwidth/windows/{window_id}/delete")
def delete_window(request: Request, window_id: int, db: sqlite3.Connection = Depends(get_db)):
    if bw.remove_window(db, window_id):
        request.app.state.policy.invalidate()
        flash(request, "Zeitfenster wurde entfernt.")
    return RedirectResponse("/settings", status_code=303)
