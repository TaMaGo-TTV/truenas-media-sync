"""Host-Rolle: Freigaben, Indexer, Änderungserkennung, Clients, API."""

from fastapi import APIRouter

from app.host import api, client_routes, routes, settings_routes

router = APIRouter()
router.include_router(routes.router)
router.include_router(client_routes.router)
router.include_router(settings_routes.router)
router.include_router(api.router)

__all__ = ["router"]
