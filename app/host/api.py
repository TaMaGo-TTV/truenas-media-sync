"""API für Clients. Anmeldung mit dem Token im Header „Authorization: Bearer <Token>“."""

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.db import get_db
from app.host import clients as clients_mod
from app.host.clients import Client

router = APIRouter(prefix="/api", tags=["api"])
bearer = HTTPBearer(auto_error=False)


def current_client(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: sqlite3.Connection = Depends(get_db),
) -> Client:
    limiter = request.app.state.api_limiter
    ip = request.client.host if request.client else "unbekannt"
    if limiter.is_locked(ip):
        raise HTTPException(429, "Zu viele Fehlversuche. Bitte kurz warten.", headers={"Retry-After": "60"})

    client = clients_mod.authenticate(db, credentials.credentials if credentials else None)
    if client is None:
        if credentials is not None:  # ein falscher Token zählt als Fehlversuch
            limiter.register_failure(ip)
        raise HTTPException(
            401,
            "Token fehlt, ist ungültig oder wurde widerrufen.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    limiter.register_success(ip)
    return client


@router.get("/me")
def me(client: Client = Depends(current_client), db: sqlite3.Connection = Depends(get_db)) -> dict:
    """Wer bin ich, und welche Freigaben darf ich sehen? (Auch für „Verbindung testen“.)"""
    return {
        "client": client.name,
        "shares": [{"id": s.id, "name": s.name} for s in clients_mod.shares_of(db, client.id)],
    }
