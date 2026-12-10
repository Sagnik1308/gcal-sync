from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_sync_service
from app.db.session import get_db
from app.services.sync_service import SyncService

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


@router.post(
    "/google-calendar",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Optional Google Calendar push notification receiver",
    description=(
        "Activated automatically when WEBHOOK_BASE_URL is configured. "
        "Verifies X-Goog-Channel-ID and X-Goog-Channel-Token, then triggers the incremental sync engine."
    ),
)
async def google_calendar_webhook(
    x_goog_channel_id: str | None = Header(default=None, alias="X-Goog-Channel-ID"),
    x_goog_channel_token: str | None = Header(default=None, alias="X-Goog-Channel-Token"),
    x_goog_resource_state: str | None = Header(default=None, alias="X-Goog-Resource-State"),
    db: AsyncSession = Depends(get_db),
    sync_service: SyncService = Depends(get_sync_service),
) -> Response:
    accepted = await sync_service.handle_webhook_notification(
        db,
        channel_id=x_goog_channel_id,
        channel_token=x_goog_channel_token,
        resource_state=x_goog_resource_state,
    )
    if not accepted:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid webhook channel or token",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
