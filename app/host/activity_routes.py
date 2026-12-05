"""Host: Aktivität (wer hat was geladen, wer wurde abgewiesen, Scans)."""

import sqlite3

from fastapi import APIRouter, Depends, Request

from app.auth import require_login
from app.db import get_db
from app.host import accesslog
from app.host import clients as clients_mod
from app.host.bandwidth import local_now
from app.web import render

router = APIRouter(tags=["activity"], dependencies=[Depends(require_login)], include_in_schema=False)


@router.get("/activity")
def activity(request: Request, view: str = "alle", db: sqlite3.Connection = Depends(get_db)):
    if view not in dict(accesslog.VIEWS):
        view = "alle"
    totals = accesslog.traffic(db, local_now().strftime("%Y-%m-%d"))
    clients = [
        {"client": c, **totals.get(c.name, {"today_bytes": 0, "today_files": 0, "week_bytes": 0, "week_files": 0})}
        for c in clients_mod.list_clients(db)
    ]
    return render(
        request,
        "host/activity.html",
        clients=clients,
        entries=accesslog.recent(db, view),
        scans=accesslog.recent_scans(db),
        view=view,
        views=accesslog.VIEWS,
        kind_labels=accesslog.KIND_LABELS,
        speed=request.app.state.throttle.speed(),
    )
