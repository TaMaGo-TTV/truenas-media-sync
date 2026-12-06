"""Host: Einstellungen (Bandbreitenlimit mit Zeitfenstern)."""

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.auth import require_login
from app.db import get_db
from app.notify_routes import page_context as notify_context
from app.host import adaptive as ad
from app.host import bandwidth as bw
from app.host.metadata_routes import page_context as meta_context
from app.web import flash, render

router = APIRouter(tags=["settings"], dependencies=[Depends(require_login)], include_in_schema=False)


def _page(request: Request, db: sqlite3.Connection, status_code: int = 200, **extra):
    throttle = request.app.state.throttle
    default_bps = bw.get_default(db)
    active = throttle.effective()
    adaptive = ad.load_settings(db)
    context = {
        "default_text": bw.to_mbs(default_bps) if default_bps else "",
        "default_bps": default_bps,
        "windows": bw.list_windows(db),
        "active": active,
        "speed": throttle.speed(),
        "day_names": bw.DAY_NAMES,
        "form": {"days": set(range(7)), "start": "22:00", "end": "06:00", "limit": ""},
        "bw": bw,
        "notify": notify_context(request, db),
        "meta": meta_context(request, db),
        "adaptive": adaptive,
        "monitor": request.app.state.monitor.snapshot(),
        "adaptive_form": {
            "enabled": adaptive.enabled, "host": adaptive.host,
            "capacity": bw.to_mbs(adaptive.capacity_bps) if adaptive.capacity_bps else "",
            "reserve": str(adaptive.reserve_pct), "floor": bw.to_mbs(adaptive.floor_bps),
        },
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


@router.post("/settings/adaptive")
def save_adaptive(
    request: Request,
    enabled: str = Form(""),
    host: str = Form(""),
    capacity: str = Form(""),
    reserve: str = Form(""),
    floor: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        settings = ad.save_settings(db, enabled == "1", host, capacity, reserve, floor)
    except bw.BandwidthError as exc:
        form = {"enabled": enabled == "1", "host": host, "capacity": capacity, "reserve": reserve, "floor": floor}
        return _page(request, db, status_code=400, error=str(exc), adaptive_form=form)
    request.app.state.monitor.poll_once()  # gleich messen, nicht erst in ein paar Sekunden
    flash(request, "Anpassung an die Auslastung ist eingeschaltet." if settings.enabled
          else "Anpassung an die Auslastung ist ausgeschaltet.")
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/adaptive/test")
def test_adaptive(request: Request, host: str = Form(""), db: sqlite3.Connection = Depends(get_db)):
    try:
        address = ad.parse_host(host)
        info = request.app.state.monitor.fetch(address)
    except (bw.BandwidthError, ad.FritzError) as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/settings", status_code=303)
    line = (f"Leitung: {bw.to_mbit(info.line_up_bps)} Mbit/s Upload ({bw.to_mbs(info.line_up_bps)} MB/s). "
            if info.line_up_bps else "Die Fritz!Box nennt keine Leitungsgeschwindigkeit. ")
    sent = f"{info.sent_bytes / 1024 ** 3:.1f}".replace(".", ",")  # nur die Zahl, nicht die Adresse im Satz
    flash(request, f"Die Fritz!Box unter {address} antwortet. {line}Bisher gesendet: {sent} GB.")
    return RedirectResponse("/settings", status_code=303)
