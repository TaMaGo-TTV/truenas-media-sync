"""Client: Dashboard."""

import sqlite3

from fastapi import APIRouter, Depends, Request

from app.auth import require_login
from app.client import connection as conn_mod
from app.client import rules as rules_mod
from app.client import selection as sel_mod
from app.client.sync_routes import sync_context
from app.db import get_db
from app.web import render

router = APIRouter(tags=["client"], dependencies=[Depends(require_login)], include_in_schema=False)


@router.get("/")
def dashboard(request: Request, db: sqlite3.Connection = Depends(get_db)):
    return render(
        request,
        "client/dashboard.html",
        connection=conn_mod.get_connection(db),
        selections=sel_mod.list_selections(db),
        rule_count=len(rules_mod.list_rules(db)),
        target=request.app.state.sync_engine.target_info(db),
        **sync_context(request, db),
    )
