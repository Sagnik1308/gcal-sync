import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse, RedirectResponse

from app.api import auth, events, webhooks
from app.config import Settings, get_settings
from app.db.session import async_session_factory, engine
from app.logging_config import setup_logging
from app.services.event_service import EventService
from app.services.exceptions import (
    CalendarNotConnectedError,
    EventConflictError,
    EventNotFoundError,
    GoogleAPIError,
    GoogleOAuthError,
)
from app.services.google_calendar import GoogleCalendarClient
from app.services.google_oauth import GoogleOAuthService
from app.services.sync_service import SyncService

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    setup_logging(cfg.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(cfg.google_api_timeout_seconds)
        )
        oauth_service = GoogleOAuthService(cfg, client)
        gcal_client = GoogleCalendarClient(client, max_retries=cfg.google_api_max_retries)
        event_service = EventService(oauth_service, gcal_client)
        sync_service = SyncService(cfg, oauth_service, gcal_client)

        app.state.oauth_service = oauth_service
        app.state.gcal_client = gcal_client
        app.state.event_service = event_service
        app.state.sync_service = sync_service
        app.state.oauth_states = {}

        poller_task: asyncio.Task[None] | None = None
        if cfg.sync_enabled:
            poller_task = asyncio.create_task(
                sync_service.run_polling_loop(async_session_factory),
                name="google-calendar-sync-poller",
            )

        logger.info("Application started (sync_enabled=%s, poll_interval=%ds)", cfg.sync_enabled, cfg.sync_poll_interval_seconds)
        try:
            yield
        finally:
            if poller_task is not None:
                poller_task.cancel()
                try:
                    await poller_task
                except asyncio.CancelledError:
                    pass
            if owns_client:
                await client.aclose()
            await engine.dispose()
            logger.info("Application shutdown complete")

    app = FastAPI(
        title="Google Calendar Two-Way Sync API",
        version="1.0.0",
        description=(
            "FastAPI backend providing automatic two-way synchronization between "
            "Google Calendar and PostgreSQL using OAuth 2.0 and incremental syncToken polling."
        ),
        lifespan=lifespan,
    )

    @app.exception_handler(CalendarNotConnectedError)
    async def handle_not_connected(_: Request, exc: CalendarNotConnectedError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": str(exc)},
        )

    @app.exception_handler(EventNotFoundError)
    async def handle_not_found(_: Request, exc: EventNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"detail": str(exc)},
        )

    @app.exception_handler(EventConflictError)
    async def handle_conflict(_: Request, exc: EventConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc)},
        )

    @app.exception_handler(GoogleOAuthError)
    async def handle_oauth_error(_: Request, exc: GoogleOAuthError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": str(exc)},
        )

    @app.exception_handler(GoogleAPIError)
    async def handle_google_api_error(_: Request, exc: GoogleAPIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": str(exc)},
        )

    @app.exception_handler(ValueError)
    async def handle_value_error(_: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": str(exc)},
        )

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    @app.get("/health", tags=["System"], summary="Health check")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(auth.router)
    app.include_router(events.router)
    app.include_router(webhooks.router)

    return app


app = create_app()
