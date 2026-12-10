import logging
import secrets
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_oauth_service, get_sync_service
from app.config import get_settings
from app.db.models import CalendarConnection
from app.db.session import get_db
from app.schemas.auth import AuthCallbackResponse, AuthStatusResponse
from app.services.google_oauth import GoogleOAuthService
from app.services.sync_service import SyncService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["Authentication"])

OAUTH_STATE_TTL = timedelta(minutes=10)


def _prune_expired_states(states: dict[str, datetime]) -> None:
    now = datetime.now(UTC)
    expired = [key for key, expires_at in states.items() if expires_at <= now]
    for key in expired:
        states.pop(key, None)


@router.get(
    "/google/login",
    summary="Start Google OAuth 2.0 flow",
    description="Redirects to Google's consent screen. Pass redirect=false to inspect the URL as JSON.",
)
async def google_login(
    request: Request,
    redirect: bool = Query(default=True, description="Redirect directly to Google consent screen"),
    oauth_service: GoogleOAuthService = Depends(get_oauth_service),
):
    states: dict[str, datetime] = request.app.state.oauth_states
    _prune_expired_states(states)

    state = secrets.token_urlsafe(24)
    states[state] = datetime.now(UTC) + OAUTH_STATE_TTL

    auth_url = oauth_service.build_authorization_url(state=state)
    if not redirect:
        return JSONResponse({"authorization_url": auth_url})
    return RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)


@router.get(
    "/google/callback",
    response_model=AuthCallbackResponse,
    summary="Handle Google OAuth 2.0 callback",
)
async def google_callback(
    request: Request,
    code: str = Query(..., description="Authorization code from Google"),
    state: str = Query(..., description="CSRF state token"),
    db: AsyncSession = Depends(get_db),
    oauth_service: GoogleOAuthService = Depends(get_oauth_service),
    sync_service: SyncService = Depends(get_sync_service),
) -> AuthCallbackResponse:
    states: dict[str, datetime] = request.app.state.oauth_states
    _prune_expired_states(states)
    if state not in states:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired OAuth state parameter. Restart via /auth/google/login.",
        )
    states.pop(state, None)

    tokens = await oauth_service.exchange_code(code)
    settings = get_settings()

    # Reuse existing connection if re-authenticating the same account or single configured calendar.
    stmt = select(CalendarConnection)
    if tokens.get("google_email"):
        stmt = stmt.where(CalendarConnection.google_email == tokens["google_email"])
    else:
        stmt = stmt.order_by(CalendarConnection.created_at.desc()).limit(1)

    connection = (await db.execute(stmt)).scalar_one_or_none()
    if connection is None:
        if not tokens.get("refresh_token"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Google did not return a refresh_token. Revoke app access and retry /auth/google/login.",
            )
        connection = CalendarConnection(
            google_email=tokens.get("google_email"),
            calendar_id=settings.google_calendar_id,
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            token_expires_at=tokens["token_expires_at"],
        )
        db.add(connection)
    else:
        connection.access_token = tokens["access_token"]
        if tokens.get("refresh_token"):
            connection.refresh_token = tokens["refresh_token"]
        connection.token_expires_at = tokens["token_expires_at"]
        connection.calendar_id = settings.google_calendar_id

    await db.commit()
    await db.refresh(connection)

    # Run an initial sync and optional webhook registration immediately on connect.
    try:
        await sync_service.sync_connection(db, connection)
        await sync_service.ensure_watch_channel(db, connection)
    except Exception as exc:
        logger.warning("Initial sync after OAuth callback failed (poller will retry): %s", exc)

    return AuthCallbackResponse(
        message="Google Calendar connected successfully. Initial sync complete.",
        connection_id=connection.id,
        google_email=connection.google_email,
        calendar_id=connection.calendar_id,
    )


@router.get(
    "/status",
    response_model=AuthStatusResponse,
    summary="Check Google Calendar connection and sync status",
)
async def auth_status(db: AsyncSession = Depends(get_db)) -> AuthStatusResponse:
    result = await db.execute(
        select(CalendarConnection).order_by(CalendarConnection.created_at.desc()).limit(1)
    )
    connection = result.scalar_one_or_none()
    if connection is None:
        return AuthStatusResponse(connected=False)

    now = datetime.now(UTC)
    webhook_active = bool(
        connection.watch_channel_id
        and connection.watch_expires_at
        and connection.watch_expires_at > now
    )
    return AuthStatusResponse(
        connected=True,
        connection_id=connection.id,
        google_email=connection.google_email,
        calendar_id=connection.calendar_id,
        last_synced_at=connection.last_synced_at,
        webhook_active=webhook_active,
        watch_expires_at=connection.watch_expires_at,
    )
