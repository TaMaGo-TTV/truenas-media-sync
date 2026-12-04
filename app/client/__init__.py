"""Client-Rolle: Verbindung zum Host (Durchsuchen, Regeln und Sync-Engine folgen)."""

from fastapi import APIRouter

from app.client import routes, settings_routes

router = APIRouter()
router.include_router(routes.router)
router.include_router(settings_routes.router)

__all__ = ["router"]
