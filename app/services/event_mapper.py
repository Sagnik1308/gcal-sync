from datetime import UTC, date, datetime
from typing import Any

from app.db.models import Event
from app.schemas.event import EventResponse, RecurrenceConfig
from app.services.recurrence import parse_google_recurrence


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    normalized = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def extract_google_event_fields(
    google_event: dict[str, Any],
    fallback_timezone: str = "UTC",
) -> dict[str, Any]:
    """Normalize a Google Calendar event resource into column values for the Event ORM model."""
    start_obj = google_event.get("start") or {}
    end_obj = google_event.get("end") or {}

    if "dateTime" in start_obj:
        start_time = parse_iso_datetime(start_obj["dateTime"])
        end_time = parse_iso_datetime(end_obj.get("dateTime")) or start_time
        timezone = start_obj.get("timeZone") or end_obj.get("timeZone") or fallback_timezone
        is_all_day = False
    else:
        # All-day Google Calendar events use YYYY-MM-DD in start.date / end.date.
        start_date = date.fromisoformat(start_obj["date"])
        end_date = date.fromisoformat(end_obj.get("date", start_obj["date"]))
        start_time = datetime(start_date.year, start_date.month, start_date.day, tzinfo=UTC)
        end_time = datetime(end_date.year, end_date.month, end_date.day, tzinfo=UTC)
        timezone = fallback_timezone
        is_all_day = True

    raw_recurrence: list[str] | None = google_event.get("recurrence") or None
    recurrence_config = parse_google_recurrence(raw_recurrence)

    return {
        "google_event_id": google_event["id"],
        "google_etag": google_event.get("etag"),
        "title": google_event.get("summary") or "(No title)",
        "description": google_event.get("description"),
        "start_time": start_time,
        "end_time": end_time,
        "timezone": timezone,
        "location": google_event.get("location"),
        "is_all_day": is_all_day,
        "recurrence_config": recurrence_config,
        "raw_recurrence": raw_recurrence,
        "google_updated_at": parse_iso_datetime(google_event.get("updated")),
        "is_deleted": False,
        "deleted_at": None,
    }


def apply_google_event_to_model(
    event: Event,
    google_event: dict[str, Any],
    fallback_timezone: str = "UTC",
) -> None:
    fields = extract_google_event_fields(google_event, fallback_timezone=fallback_timezone)
    for key, value in fields.items():
        setattr(event, key, value)


def event_to_response(event: Event) -> EventResponse:
    recurrence = (
        RecurrenceConfig.model_validate(event.recurrence_config)
        if event.recurrence_config
        else None
    )
    return EventResponse(
        id=event.id,
        google_event_id=event.google_event_id,
        title=event.title,
        description=event.description,
        start_time=event.start_time,
        end_time=event.end_time,
        timezone=event.timezone,
        location=event.location,
        is_all_day=event.is_all_day,
        recurrence=recurrence,
        raw_recurrence=event.raw_recurrence,
        google_updated_at=event.google_updated_at,
        created_at=event.created_at,
        updated_at=event.updated_at,
    )
