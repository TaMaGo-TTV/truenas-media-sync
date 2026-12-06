"""Host: Clients verwalten (anlegen, Token erzeugen/widerrufen, Freigaben zuweisen)."""

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.auth import require_login
from app.db import get_db
from app.host import clients as clients_mod
from app.host import metadata as meta_mod
from app.host import locations as locations_mod
from app.host import shares as shares_mod
from app.host.clients import ClientError
from app.web import flash, render

router = APIRouter(tags=["clients"], dependencies=[Depends(require_login)], include_in_schema=False)


def _missing(request: Request) -> RedirectResponse:
    flash(request, "Diesen Client gibt es nicht (mehr).", "error")
    return RedirectResponse("/clients", status_code=303)


def _token_page(request: Request, client, token: str, created: bool):
    """Zeigt den Token. Er wird nirgends gespeichert und danach nie wieder angezeigt."""
    return render(
        request,
        "host/client_token.html",
        client=client,
        token=token,
        created=created,
        host_url=request.app.state.settings.public_url or str(request.base_url).rstrip("/"),
        host_url_configured=bool(request.app.state.settings.public_url),
    )


@router.get("/clients")
def clients_page(request: Request, db: sqlite3.Connection = Depends(get_db)):
    return render(request, "host/clients.html", clients=clients_mod.list_clients(db))


@router.get("/clients/new")
def client_new(request: Request, db: sqlite3.Connection = Depends(get_db)):
    return render(
        request, "host/client_new.html", shares=shares_mod.list_shares(db), name="", selected=set()
    )


@router.post("/clients")
def client_create(
    request: Request,
    name: str = Form(""),
    share_ids: list[int] = Form([]),
    db: sqlite3.Connection = Depends(get_db),
):
    try:
        client, token = clients_mod.create_client(db, name, share_ids)
    except ClientError as exc:
        return render(
            request,
            "host/client_new.html",
            status_code=400,
            shares=shares_mod.list_shares(db),
            name=name,
            selected=set(share_ids),
            error=str(exc),
        )
    return _token_page(request, client, token, created=True)


@router.get("/clients/{client_id}")
def client_detail(request: Request, client_id: int, db: sqlite3.Connection = Depends(get_db)):
    client = clients_mod.get_client(db, client_id)
    if client is None:
        return _missing(request)
    return render(
        request,
        "host/client_detail.html",
        client=client,
        shares=shares_mod.list_shares(db),
        selected=clients_mod.assigned_share_ids(db, client_id),
        locations=clients_mod.list_locations(db, client_id),
        blocked_offer=_blocked_offer(db, client),
        affected=meta_mod.affected_titles(db, sorted(clients_mod.assigned_share_ids(db, client_id)), True, False),
        affected_ecchi=meta_mod.affected_titles(db, sorted(clients_mod.assigned_share_ids(db, client_id)), False, True),
    )


def _blocked_offer(db: sqlite3.Connection, client) -> str | None:
    """Die zuletzt abgewiesene Adresse, falls sie noch nicht erlaubt ist und eine echte Adresse ist."""
    if not client.blocked_ip or not client.location_count:
        return None
    try:
        entry = locations_mod.normalize_entry(client.blocked_ip)
    except locations_mod.LocationError:
        return None
    if "/" in entry or clients_mod.location_allowed(db, client.id, entry):
        return None
    return entry


@router.post("/clients/{client_id}/blocks")
def client_set_blocks(
    request: Request,
    client_id: int,
    adult: str = Form(""),
    ecchi: str = Form(""),
    db: sqlite3.Connection = Depends(get_db),
):
    if clients_mod.get_client(db, client_id) is None:
        return _missing(request)
    clients_mod.set_blocks(db, client_id, adult == "1", ecchi == "1")
    flash(request, "Gespeichert: " + (
        "18+ und Ecchi gesperrt." if adult == "1" and ecchi == "1" else "18+ gesperrt." if adult == "1"
        else "Ecchi gesperrt." if ecchi == "1" else "Keine Sperre."))
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@router.post("/clients/{client_id}/locations")
def client_add_location(
    request: Request, client_id: int, entry: str = Form(""), db: sqlite3.Connection = Depends(get_db)
):
    if clients_mod.get_client(db, client_id) is None:
        return _missing(request)
    try:
        added = clients_mod.add_location(db, client_id, entry)
        flash(request, f"„{added}“ ist jetzt als Standort erlaubt.")
    except (ClientError, locations_mod.LocationError) as exc:
        flash(request, str(exc), "error")
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@router.post("/clients/{client_id}/locations/{location_id}/delete")
def client_remove_location(
    request: Request, client_id: int, location_id: int, db: sqlite3.Connection = Depends(get_db)
):
    if clients_mod.get_client(db, client_id) is None:
        return _missing(request)
    if clients_mod.remove_location(db, client_id, location_id):
        flash(request, "Eintrag wurde entfernt.")
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@router.post("/clients/{client_id}/shares")
def client_set_shares(
    request: Request,
    client_id: int,
    share_ids: list[int] = Form([]),
    db: sqlite3.Connection = Depends(get_db),
):
    if clients_mod.get_client(db, client_id) is None:
        return _missing(request)
    try:
        clients_mod.set_shares(db, client_id, share_ids)
        flash(request, "Freigaben wurden gespeichert.")
    except ClientError as exc:
        flash(request, str(exc), "error")
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@router.post("/clients/{client_id}/token")
def client_new_token(request: Request, client_id: int, db: sqlite3.Connection = Depends(get_db)):
    token = clients_mod.rotate_token(db, client_id)
    if token is None:
        return _missing(request)
    return _token_page(request, clients_mod.get_client(db, client_id), token, created=False)


@router.post("/clients/{client_id}/revoke")
def client_revoke(request: Request, client_id: int, db: sqlite3.Connection = Depends(get_db)):
    if clients_mod.get_client(db, client_id) is None:
        return _missing(request)
    clients_mod.revoke_token(db, client_id)
    flash(request, "Token wurde widerrufen. Der Client kann sich nicht mehr verbinden.")
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@router.post("/clients/{client_id}/delete")
def client_delete(request: Request, client_id: int, db: sqlite3.Connection = Depends(get_db)):
    if clients_mod.delete_client(db, client_id):
        flash(request, "Client wurde gelöscht.")
        return RedirectResponse("/clients", status_code=303)
    return _missing(request)
