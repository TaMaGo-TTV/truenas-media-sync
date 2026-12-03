"""Health-Endpoint, für beide Rollen gleich."""

from fastapi import APIRouter, Request

from app import __version__

router = APIRouter(prefix="/api", tags=["health"])


@router.get("/health")
def health(request: Request) -> dict:
    return {
        "status": "ok",
        "role": request.app.state.settings.role,
        "version": __version__,
    }
