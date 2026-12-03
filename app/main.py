"""Einstiegspunkt: baut die FastAPI-App passend zur ROLE."""

from fastapi import FastAPI

from app import __version__
from app.api import health
from app.config import Settings, load_settings


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()

    app = FastAPI(
        title=f"TrueNAS Media Sync ({settings.role})",
        version=__version__,
    )
    app.state.settings = settings

    app.include_router(health.router)

    if settings.role == "host":
        from app.host import router as role_router
    else:
        from app.client import router as role_router
    app.include_router(role_router)

    return app


app = create_app()
