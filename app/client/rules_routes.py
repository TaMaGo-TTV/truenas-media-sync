"""Client: Regeln (Filter) und Vorschau."""

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.auth import require_login
from app.client import connection as conn_mod
from app.client import plan
from app.client import rules as rules_mod
from app.client import selection as sel_mod
from app.client.hostapi import HostClient, HostError
from app.client.rules import RuleError
from app.db import get_db
from app.web import flash, render

router = APIRouter(tags=["client"], dependencies=[Depends(require_login)], include_in_schema=False)

REASONS = {
    "exclude": "durch Ausschluss-Regeln",
    "type": "wegen des Dateityps",
    "size": "wegen der Dateigröße",
    "include": "weil keine Einschluss-Regel passt",
}


def _max_size_text(max_size: int | None) -> str:
    if not max_size:
        return ""
    return f"{max_size / 1024**3:g}".replace(".", ",")


def _page(request: Request, db: sqlite3.Connection, status_code: int = 200, **extra):
    context = {
        "rules": rules_mod.list_rules(db),
        "types_text": ", ".join(rules_mod.get_types(db)),
        "max_size_text": _max_size_text(rules_mod.get_max_size(db)),
        "selection_count": len(sel_mod.list_selections(db)),
        "reasons": REASONS,
        "kinds": rules_mod.KINDS,
        "preview": None,
        "new_kind": "exclude",
        "new_pattern": "",
    }
    context.update(extra)
    return render(request, "client/rules.html", status_code=status_code, **context)


@router.get("/rules")
def rules_page(request: Request, db: sqlite3.Connection = Depends(get_db)):
    return _page(request, db)


@router.post("/rules/add")
def add_rule(request: Request, kind: str = Form(""), pattern: str = Form(""), db: sqlite3.Connection = Depends(get_db)):
    try:
        rule = rules_mod.add_rule(db, kind, pattern)
    except RuleError as exc:
        return _page(request, db, 400, error=str(exc), new_kind=kind or "exclude", new_pattern=pattern)
    flash(request, f"Regel „{rule.pattern}“ ({rule.kind_label}) wurde hinzugefügt.")
    return RedirectResponse("/rules", status_code=303)


@router.post("/rules/{rule_id}/delete")
def delete_rule(request: Request, rule_id: int, db: sqlite3.Connection = Depends(get_db)):
    if rules_mod.delete_rule(db, rule_id):
        flash(request, "Die Regel wurde gelöscht.")
    return RedirectResponse("/rules", status_code=303)


@router.post("/rules/limits")
def save_limits(
    request: Request,
    file_types: str = Form(""),
    max_size_gb: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        rules_mod.save_limits(db, file_types, max_size_gb)
    except RuleError as exc:
        return _page(request, db, 400, error=str(exc), types_text=file_types, max_size_text=max_size_gb)
    flash(request, "Dateitypen und Größe wurden gespeichert.")
    return RedirectResponse("/rules", status_code=303)


@router.post("/rules/preview")
def preview(request: Request, db: sqlite3.Connection = Depends(get_db)):
    connection = conn_mod.get_connection(db)
    selections = sel_mod.list_selections(db)
    if connection is None:
        return _page(request, db, preview_error="Es ist noch kein Host eingetragen. Das geht unter „Einstellungen“.")
    if not selections:
        return _page(request, db, preview_error="Es ist noch kein Ordner ausgewählt. Das geht unter „Durchsuchen“.")
    try:
        with HostClient(connection, request.app.state.http_transport) as host:
            result = plan.build_preview(host, selections, rules_mod.current_filter(db))
    except HostError as exc:
        return _page(request, db, preview_error=str(exc))
    return _page(request, db, preview=result)
