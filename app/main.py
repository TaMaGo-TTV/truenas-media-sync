"""Einstiegspunkt: baut die FastAPI-App passend zur ROLE."""

from contextlib import asynccontextmanager
from dataclasses import replace

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app import __version__, notify_routes, web
from app.combined import ModeDispatch
from app.netutil import PrivateUiOnly
from app.notify import Notifier
from app.api import health
from app.auth import LoginLimiter, NotAuthenticated, resolve_secret_key
from app.config import Settings, load_settings
from app.client.sync import SyncEngine
from app.host.adaptive import Monitor
from app.host.bandwidth import Policy, Throttle
from app.host.indexer import Indexer
from app.host.metadata import MetadataWorker

SESSION_MAX_AGE = 7 * 24 * 3600  # Anmeldung bleibt 7 Tage


def create_combined_app(settings: Settings) -> FastAPI:
    """ROLE=both: eine Host-App und eine Client-App im selben Prozess, dazu eine Weiche davor (siehe combined.py)."""
    host_app = create_app(replace(settings, role="host", combined=True))
    client_app = create_app(replace(settings, role="client", data_dir=settings.target_dir, combined=True))
    # Gemeinsame Anmeldung (gleiches Cookie, gleicher Schlüssel) und gemeinsame Bremse gegen falsche Passwörter.
    client_app.state.login_limiter = host_app.state.login_limiter

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with host_app.router.lifespan_context(host_app), client_app.router.lifespan_context(client_app):
            yield

    app = FastAPI(title="TrueNAS Media Sync (host + client)", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.host_app = host_app
    app.state.client_app = client_app
    app.add_middleware(ModeDispatch, host_app=host_app, client_app=client_app)
    # Zuletzt hinzugefügt = ganz außen: aus dem Internet erreicht nur `/api/…` die Apps (auch `/switch/…` nicht).
    app.add_middleware(PrivateUiOnly, allow_public=settings.ui_allow_public)
    return app


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    if settings.role == "both":
        return create_combined_app(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Läuft nur beim echten Serverstart, nicht beim bloßen Erzeugen der App.
        engine = getattr(app.state, "sync_engine", None)
        if engine is not None:
            engine.mark_interrupted()  # Sync, der beim letzten Beenden noch lief
            engine.start_scheduler()
        monitor = getattr(app.state, "monitor", None)
        if monitor is not None:
            monitor.start()
        meta_worker = getattr(app.state, "metadata", None)
        if meta_worker is not None:
            meta_worker.start()
        indexer = getattr(app.state, "indexer", None)
        if indexer is not None:
            indexer.mark_interrupted()  # Lauf, der beim letzten Beenden noch aktiv war
            if settings.scan_interval_hours > 0 or settings.watch_changes:
                indexer.start_scheduler()
        yield
        if monitor is not None:
            monitor.stop()
        if meta_worker is not None:
            meta_worker.stop()
        if indexer is not None:
            indexer.stop()
        if engine is not None:
            engine.stop()

    app = FastAPI(
        title=f"TrueNAS Media Sync ({settings.role})",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.notifier = Notifier(settings.config_dir, settings.role)
    if settings.role == "client":
        app.state.sync_engine = SyncEngine(
            settings.config_dir,
            settings.data_dir,
            get_transport=lambda: app.state.http_transport,
            min_free_bytes=int(settings.min_free_gb * 1024**3),
            notifier=app.state.notifier,
        )
    if settings.role == "host":
        app.state.policy = Policy(settings.config_dir)
        app.state.throttle = Throttle(app.state.policy)
        app.state.monitor = Monitor(settings.config_dir, app.state.throttle)
        app.state.meta_transport = None  # nur Tests tauschen das aus
        app.state.metadata = MetadataWorker(settings.config_dir, get_transport=lambda: app.state.meta_transport)
        app.state.throttle.adaptive = app.state.monitor
        app.state.indexer = Indexer(
            settings.config_dir,
            settings.data_dir,
            hash_files=settings.hash_files,
            interval_hours=settings.scan_interval_hours,
            watch_changes=settings.watch_changes,
            settle_seconds=settings.watch_settle_seconds,
            hash_workers=settings.hash_workers,
            notifier=app.state.notifier,
        )
    app.state.login_limiter = LoginLimiter()
    app.state.api_limiter = LoginLimiter(max_failures=10)  # falsche Tokens
    app.state.http_transport = None  # Client: nur Tests tauschen das aus

    app.add_middleware(
        SessionMiddleware,
        secret_key=resolve_secret_key(settings),
        session_cookie="mediasync_session",
        max_age=SESSION_MAX_AGE,
        same_site="lax",
        https_only=False,  # Zugriff im Heimnetz läuft meist über http
    )

    # Zuletzt hinzugefügt = ganz außen: Anfragen aus dem Internet erreichen die Oberfläche gar nicht erst.
    app.add_middleware(PrivateUiOnly, allow_public=settings.ui_allow_public)

    @app.exception_handler(NotAuthenticated)
    async def _to_login(request: Request, exc: NotAuthenticated):
        return RedirectResponse("/login", status_code=303)

    app.mount("/static", StaticFiles(directory=web.BASE_DIR / "static"), name="static")

    app.include_router(health.router)
    app.include_router(web.router)
    app.include_router(notify_routes.router)

    if settings.role == "host":
        from app.host import router as role_router
    else:
        from app.client import router as role_router
    app.include_router(role_router)

    return app


app = create_app()
