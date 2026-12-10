import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Header, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_event_service
from app.db.session import get_db
from app.schemas.event import EventCreate, EventListResponse, EventResponse, EventUpdate
from app.services.event_service import EventService

router = APIRouter(prefix="/events", tags=["Events"])


@router.post(
    "",
    response_model=EventResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a normal or recurring event",
)
async def create_event(
    payload: EventCreate,
    idempotency_key: str | None = Header(
        default=None,
        alias="Idempotency-Key",
        max_length=255,
        description="Optional stable request key so retries after uncertain timeouts do not duplicate events.",
    ),
    db: AsyncSession = Depends(get_db),
    event_service: EventService = Depends(get_event_service),
) -> EventResponse:
    return await event_service.create_event(db, payload, idempotency_key=idempotency_key)


@router.get(
    "",
    response_model=EventListResponse,
    summary="Retrieve all events (with optional filtering and pagination)",
)
async def list_events(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    start_after: datetime | None = Query(default=None, description="Filter events starting at or after this ISO timestamp"),
    end_before: datetime | None = Query(default=None, description="Filter events ending at or before this ISO timestamp"),
    search: str | None = Query(default=None, max_length=200, description="Case-insensitive search in title, description, or location"),
    db: AsyncSession = Depends(get_db),
    event_service: EventService = Depends(get_event_service),
) -> EventListResponse:
    return await event_service.list_events(
        db,
        limit=limit,
        offset=offset,
        start_after=start_after,
        end_before=end_before,
        search=search,
    )


@router.get(
    "/{event_id}",
    response_model=EventResponse,
    summary="Retrieve a specific event by local UUID",
)
async def get_event(
    event_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    event_service: EventService = Depends(get_event_service),
) -> EventResponse:
    return await event_service.get_event(db, event_id)


@router.patch(
    "/{event_id}",
    response_model=EventResponse,
    summary="Update an event or recurring event series",
)
async def update_event(
    event_id: uuid.UUID,
    payload: EventUpdate,
    db: AsyncSession = Depends(get_db),
    event_service: EventService = Depends(get_event_service),
) -> EventResponse:
    return await event_service.update_event(db, event_id, payload)


@router.delete(
    "/{event_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an event or entire recurring event series",
)
async def delete_event(
    event_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    event_service: EventService = Depends(get_event_service),
) -> Response:
    await event_service.delete_event(db, event_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
