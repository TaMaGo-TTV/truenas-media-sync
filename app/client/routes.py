"""Client: vorerst nur ein Dashboard. Verbindung und Sync folgen in eigenen Features."""

from fastapi import APIRouter, Depends, Request

from app.auth import require_login
from app.web import render

router = APIRouter(tags=["client"], dependencies=[Depends(require_login)], include_in_schema=False)


@router.get("/")
def dashboard(request: Request):
    return render(request, "client/dashboard.html")
