"""Client-Rolle: Verbindung zum Host, Bibliothek, Durchsuchen, Regeln (die Sync-Engine folgt)."""

from fastapi import APIRouter

from app.client import browse_routes, library_routes, new_routes, routes, rules_routes, settings_routes, sync_routes

router = APIRouter()
router.include_router(routes.router)
router.include_router(settings_routes.router)
router.include_router(library_routes.router)
router.include_router(new_routes.router)
router.include_router(browse_routes.router)
router.include_router(rules_routes.router)
router.include_router(sync_routes.router)

__all__ = ["router"]
