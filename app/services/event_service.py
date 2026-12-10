import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CalendarConnection, Event
from app.schemas.event import EventCreate, EventListResponse, EventResponse, EventUpdate
from app.services.event_mapper import (
    apply_google_event_to_model,
    event_to_response,
    extract_google_event_fields,
)
from app.services.exceptions import (
    CalendarNotConnectedError,
    EventConflictError,
    EventNotFoundError,
    GoogleEventAlreadyExistsError,
    GooglePreconditionFailedError,
)
from app.services.google_calendar import GoogleCalendarClient, derive_google_event_id
from app.services.google_oauth import GoogleOAuthService
from app.services.recurrence import build_google_recurrence

logger = logging.getLogger(__name__)


class EventService:
    """Handles outbound API operations: Google Calendar first, then PostgreSQL."""

    def __init__(
        self,
        oauth_service: GoogleOAuthService,
        gcal_client: GoogleCalendarClient,
    ) -> None:
        self._oauth = oauth_service
        self._gcal = gcal_client

    async def _get_active_connection(self, db: AsyncSession) -> CalendarConnection:
        result = await db.execute(
            select(CalendarConnection).order_by(CalendarConnection.created_at.desc()).limit(1)
        )
        connection = result.scalar_one_or_none()
        if connection is None:
            raise CalendarNotConnectedError(
                "No Google Calendar connected. Authenticate first via GET /auth/google/login."
            )
        return connection

    async def create_event(
        self,
        db: AsyncSession,
        data: EventCreate,
        idempotency_key: str | None = None,
    ) -> EventResponse:
        connection = await self._get_active_connection(db)

        if idempotency_key:
            google_event_id = derive_google_event_id(idempotency_key)
            existing = await self._get_by_google_id(db, connection.id, google_event_id)
            if existing is not None and not existing.is_deleted:
                logger.info(
                    "Idempotent replay for key=%s returning existing event %s",
                    idempotency_key,
                    existing.id,
                )
                return event_to_response(existing)
        else:
            # Always assign a stable Google-compatible ID per create request so internal
            # HTTP retries after a lost response cannot create duplicate meetings in Google.
            google_event_id = derive_google_event_id(str(uuid.uuid4()))

        access_token = await self._oauth.ensure_valid_access_token(db, connection)
        payload = self._build_create_payload(data, google_event_id)

        try:
            google_event = await self._gcal.create_event(
                access_token=access_token,
                calendar_id=connection.calendar_id,
                payload=payload,
            )
        except GoogleEventAlreadyExistsError:
            # Recover cleanly from an uncertain create (caller retry or internal HTTP retry).
            logger.info(
                "Google returned 409 for event id=%s; fetching existing event to reconcile",
                google_event_id,
            )
            google_event = await self._gcal.get_event(
                access_token=access_token,
                calendar_id=connection.calendar_id,
                google_event_id=google_event_id,
            )

        event = await self._upsert_from_google(
            db,
            connection=connection,
            google_event=google_event,
            fallback_timezone=data.timezone,
        )
        await db.commit()
        await db.refresh(event)
        logger.info("Created event local_id=%s google_id=%s", event.id, event.google_event_id)
        return event_to_response(event)

    async def list_events(
        self,
        db: AsyncSession,
        *,
        limit: int = 50,
        offset: int = 0,
        start_after: datetime | None = None,
        end_before: datetime | None = None,
        search: str | None = None,
    ) -> EventListResponse:
        filters = [Event.is_deleted.is_(False)]
        if start_after is not None:
            filters.append(Event.start_time >= start_after)
        if end_before is not None:
            filters.append(Event.end_time <= end_before)
        if search:
            pattern = f"%{search.strip()}%"
            filters.append(
                or_(
                    Event.title.ilike(pattern),
                    Event.description.ilike(pattern),
                    Event.location.ilike(pattern),
                )
            )

        count_stmt = select(func.count(Event.id)).where(*filters)
        total = (await db.execute(count_stmt)).scalar_one()

        query_stmt = (
            select(Event)
            .where(*filters)
            .order_by(Event.start_time.asc(), Event.created_at.asc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await db.execute(query_stmt)).scalars().all()
        return EventListResponse(
            items=[event_to_response(row) for row in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def get_event(self, db: AsyncSession, event_id: uuid.UUID) -> EventResponse:
        event = await self._get_active_event(db, event_id)
        return event_to_response(event)

    async def update_event(
        self,
        db: AsyncSession,
        event_id: uuid.UUID,
        data: EventUpdate,
    ) -> EventResponse:
        event = await self._get_active_event(db, event_id)
        connection = await self._get_connection_by_id(db, event.connection_id)

        fields_set = data.model_fields_set
        if not fields_set:
            return event_to_response(event)

        effective_start = data.start_time if "start_time" in fields_set and data.start_time else event.start_time
        effective_end = data.end_time if "end_time" in fields_set and data.end_time else event.end_time
        effective_tz = data.timezone if "timezone" in fields_set and data.timezone else event.timezone

        if effective_end <= effective_start:
            raise ValueError("end_time must be strictly after start_time")

        payload: dict[str, Any] = {}
        if "title" in fields_set and data.title is not None:
            payload["summary"] = data.title
        if "description" in fields_set:
            payload["description"] = data.description if data.description is not None else ""
        if "location" in fields_set:
            payload["location"] = data.location if data.location is not None else ""

        if any(k in fields_set for k in ("start_time", "end_time", "timezone", "recurrence")):
            payload["start"] = {
                "dateTime": effective_start.isoformat(),
                "timeZone": effective_tz,
            }
            payload["end"] = {
                "dateTime": effective_end.isoformat(),
                "timeZone": effective_tz,
            }

        if "recurrence" in fields_set:
            # Explicit recurrence change (or clearing to [] when set to None).
            payload["recurrence"] = build_google_recurrence(
                data.recurrence,
                existing_raw=event.raw_recurrence,
                preserve_non_rrule=False,
            )
        elif event.raw_recurrence:
            # Preserve existing recurrence (including EXDATE/RDATE entries from Google Calendar).
            payload["recurrence"] = event.raw_recurrence

        access_token = await self._oauth.ensure_valid_access_token(db, connection)
        try:
            google_event = await self._gcal.update_event(
                access_token=access_token,
                calendar_id=connection.calendar_id,
                google_event_id=event.google_event_id,
                payload=payload,
                etag=event.google_etag,
            )
        except GooglePreconditionFailedError as exc:
            await self._refresh_after_conflict(db, connection, event, access_token)
            raise EventConflictError(
                "Event was modified in Google Calendar since your last read. "
                "Local copy has been refreshed; please review and retry."
            ) from exc

        apply_google_event_to_model(event, google_event, fallback_timezone=effective_tz)
        await db.commit()
        await db.refresh(event)
        logger.info("Updated event local_id=%s google_id=%s", event.id, event.google_event_id)
        return event_to_response(event)

    async def delete_event(self, db: AsyncSession, event_id: uuid.UUID) -> None:
        event = await self._get_active_event(db, event_id)
        connection = await self._get_connection_by_id(db, event.connection_id)
        access_token = await self._oauth.ensure_valid_access_token(db, connection)

        try:
            await self._gcal.delete_event(
                access_token=access_token,
                calendar_id=connection.calendar_id,
                google_event_id=event.google_event_id,
                etag=event.google_etag,
            )
        except GooglePreconditionFailedError as exc:
            await self._refresh_after_conflict(db, connection, event, access_token)
            raise EventConflictError(
                "Event was modified in Google Calendar before deletion. "
                "Local copy has been refreshed; please review and retry."
            ) from exc

        event.is_deleted = True
        event.deleted_at = datetime.now(UTC)
        await db.commit()
        logger.info("Deleted event local_id=%s google_id=%s", event.id, event.google_event_id)

    async def _refresh_after_conflict(
        self,
        db: AsyncSession,
        connection: CalendarConnection,
        event: Event,
        access_token: str,
    ) -> None:
        logger.warning(
            "ETag conflict (412) on event %s (google_id=%s); refreshing local record from Google",
            event.id,
            event.google_event_id,
        )
        latest = await self._gcal.get_event(
            access_token=access_token,
            calendar_id=connection.calendar_id,
            google_event_id=event.google_event_id,
        )
        if latest.get("status") == "cancelled":
            event.is_deleted = True
            event.deleted_at = datetime.now(UTC)
            event.google_etag = latest.get("etag")
        else:
            apply_google_event_to_model(event, latest, fallback_timezone=event.timezone)
        await db.commit()

    async def _get_active_event(self, db: AsyncSession, event_id: uuid.UUID) -> Event:
        result = await db.execute(
            select(Event).where(Event.id == event_id, Event.is_deleted.is_(False))
        )
        event = result.scalar_one_or_none()
        if event is None:
            raise EventNotFoundError(f"Event {event_id} not found")
        return event

    async def _get_connection_by_id(
        self, db: AsyncSession, connection_id: uuid.UUID
    ) -> CalendarConnection:
        result = await db.execute(
            select(CalendarConnection).where(CalendarConnection.id == connection_id)
        )
        connection = result.scalar_one_or_none()
        if connection is None:
            raise CalendarNotConnectedError("Calendar connection not found")
        return connection

    async def _get_by_google_id(
        self,
        db: AsyncSession,
        connection_id: uuid.UUID,
        google_event_id: str,
    ) -> Event | None:
        result = await db.execute(
            select(Event).where(
                Event.connection_id == connection_id,
                Event.google_event_id == google_event_id,
            )
        )
        return result.scalar_one_or_none()

    async def _upsert_from_google(
        self,
        db: AsyncSession,
        connection: CalendarConnection,
        google_event: dict[str, Any],
        fallback_timezone: str,
    ) -> Event:
        existing = await self._get_by_google_id(db, connection.id, google_event["id"])
        if existing is not None:
            apply_google_event_to_model(existing, google_event, fallback_timezone=fallback_timezone)
            return existing

        fields = extract_google_event_fields(google_event, fallback_timezone=fallback_timezone)
        event = Event(connection_id=connection.id, **fields)
        db.add(event)
        return event

    @staticmethod
    def _build_create_payload(
        data: EventCreate,
        derived_google_id: str | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "summary": data.title,
            "start": {
                "dateTime": data.start_time.isoformat(),
                "timeZone": data.timezone,
            },
            "end": {
                "dateTime": data.end_time.isoformat(),
                "timeZone": data.timezone,
            },
        }
        if derived_google_id:
            payload["id"] = derived_google_id
        if data.description is not None:
            payload["description"] = data.description
        if data.location is not None:
            payload["location"] = data.location
        if data.recurrence is not None:
            payload["recurrence"] = build_google_recurrence(data.recurrence)
        return payload
