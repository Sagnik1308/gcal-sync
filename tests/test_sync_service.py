import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CalendarConnection, Event
from app.services.exceptions import GoogleAPIError
from app.services.sync_service import SyncService

GCAL_LIST_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"


def _sample_google_event(
    event_id: str,
    summary: str = "Standup",
    etag: str = '"etag-1"',
    recurrence: list[str] | None = None,
) -> dict:
    payload = {
        "id": event_id,
        "etag": etag,
        "status": "confirmed",
        "summary": summary,
        "description": "Daily team sync",
        "location": "Room A",
        "start": {"dateTime": "2026-12-10T10:00:00+05:30", "timeZone": "Asia/Kolkata"},
        "end": {"dateTime": "2026-12-10T10:30:00+05:30", "timeZone": "Asia/Kolkata"},
        "updated": "2026-12-09T08:00:00Z",
    }
    if recurrence is not None:
        payload["recurrence"] = recurrence
    return payload


@pytest.mark.asyncio
async def test_replay_same_sync_batch_creates_no_duplicates(
    db_session: AsyncSession,
    connection: CalendarConnection,
    sync_service: SyncService,
    mocked_google,
):
    batch_payload = {
        "timeZone": "Asia/Kolkata",
        "items": [
            _sample_google_event("evt_1", summary="Planning", etag='"v1"'),
            _sample_google_event(
                "evt_rec",
                summary="Weekly Sync",
                etag='"v1-rec"',
                recurrence=["RRULE:FREQ=WEEKLY;INTERVAL=1", "EXDATE;TZID=Asia/Kolkata:20261217T100000"],
            ),
            # All-day event from Google Calendar should be handled gracefully.
            {
                "id": "evt_allday",
                "etag": '"v1-allday"',
                "status": "confirmed",
                "summary": "Company Holiday",
                "start": {"date": "2026-12-25"},
                "end": {"date": "2026-12-26"},
                "updated": "2026-12-09T08:00:00Z",
            },
            # Single-occurrence override should be skipped so master series remains clean.
            {
                "id": "evt_rec_20261217T043000Z",
                "recurringEventId": "evt_rec",
                "status": "cancelled",
            },
        ],
        "nextSyncToken": "sync-token-1",
    }
    mocked_google.get(GCAL_LIST_URL).mock(
        return_value=httpx.Response(200, json=batch_payload)
    )

    first = await sync_service.sync_connection(db_session, connection)
    assert first == {"created": 3, "updated": 0, "deleted": 0, "skipped": 1}
    assert connection.sync_token == "sync-token-1"

    # Replay the exact same response (same ETags) -> 0 new rows, all skipped.
    second = await sync_service.sync_connection(db_session, connection)
    assert second == {"created": 0, "updated": 0, "deleted": 0, "skipped": 4}

    rows = (await db_session.execute(select(Event))).scalars().all()
    assert len(rows) == 3

    rec_event = next(r for r in rows if r.google_event_id == "evt_rec")
    assert rec_event.recurrence_config == {
        "frequency": "WEEKLY",
        "interval": 1,
        "until": None,
        "count": None,
        "by_day": None,
    }
    assert rec_event.raw_recurrence == [
        "RRULE:FREQ=WEEKLY;INTERVAL=1",
        "EXDATE;TZID=Asia/Kolkata:20261217T100000",
    ]


@pytest.mark.asyncio
async def test_sync_token_not_advanced_if_second_page_fails(
    db_session: AsyncSession,
    connection: CalendarConnection,
    sync_service: SyncService,
    mocked_google,
):
    connection.sync_token = "old-token"
    await db_session.commit()

    route = mocked_google.get(GCAL_LIST_URL)
    route.side_effect = [
        httpx.Response(
            200,
            json={
                "items": [_sample_google_event("evt_page1", summary="Page 1")],
                "nextPageToken": "page-2",
            },
        ),
        httpx.Response(500, text="Internal Server Error"),
    ]

    with pytest.raises(GoogleAPIError):
        await sync_service.sync_connection(db_session, connection)

    await db_session.refresh(connection)
    assert connection.sync_token == "old-token"

    # Page 1 was rolled back cleanly so a retry replays the batch atomically.
    rows = (await db_session.execute(select(Event))).scalars().all()
    assert len(rows) == 0


@pytest.mark.asyncio
async def test_410_gone_triggers_full_resync_and_reconciles_deleted_orphans(
    db_session: AsyncSession,
    connection: CalendarConnection,
    sync_service: SyncService,
    mocked_google,
):
    connection.sync_token = "expired-token"
    await db_session.commit()

    # Seed two local events: evt_keep still exists in Google, evt_gone was deleted while offline.
    route = mocked_google.get(GCAL_LIST_URL)
    route.side_effect = [
        httpx.Response(
            200,
            json={
                "items": [
                    _sample_google_event("evt_keep", summary="Still Here", etag='"e1"'),
                    _sample_google_event("evt_gone", summary="Deleted Offline", etag='"e2"'),
                ],
                "nextSyncToken": "expired-token",
            },
        ),
        # Next sync gets 410 Gone on expired-token
        httpx.Response(410, json={"error": {"message": "Sync token is no longer valid."}}),
        # Fallback full sync returns only evt_keep
        httpx.Response(
            200,
            json={
                "items": [_sample_google_event("evt_keep", summary="Still Here", etag='"e1"')],
                "nextSyncToken": "fresh-token-2",
            },
        ),
    ]

    # Initial population
    await sync_service.sync_connection(db_session, connection)
    assert len((await db_session.execute(select(Event).where(Event.is_deleted.is_(False)))).scalars().all()) == 2

    # Incremental sync hits 410 -> full resync reconciles evt_gone
    stats = await sync_service.sync_connection(db_session, connection)
    assert stats["deleted"] == 1
    assert connection.sync_token == "fresh-token-2"

    active = (await db_session.execute(select(Event).where(Event.is_deleted.is_(False)))).scalars().all()
    assert [e.google_event_id for e in active] == ["evt_keep"]

    gone = (
        await db_session.execute(select(Event).where(Event.google_event_id == "evt_gone"))
    ).scalar_one()
    assert gone.is_deleted is True
    assert gone.deleted_at is not None


@pytest.mark.asyncio
async def test_webhook_verifies_token_and_triggers_incremental_sync(
    db_session: AsyncSession,
    connection: CalendarConnection,
    sync_service: SyncService,
    mocked_google,
):
    connection.watch_channel_id = "chan-123"
    connection.watch_token = "secret-token-xyz"
    connection.sync_token = "tok-1"
    await db_session.commit()

    # Wrong token is rejected
    rejected = await sync_service.handle_webhook_notification(
        db_session,
        channel_id="chan-123",
        channel_token="wrong-token",
        resource_state="exists",
    )
    assert rejected is False

    # Valid push triggers incremental sync
    mocked_google.get(GCAL_LIST_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [_sample_google_event("evt_push", summary="Created in GCal")],
                "nextSyncToken": "tok-2",
            },
        )
    )
    accepted = await sync_service.handle_webhook_notification(
        db_session,
        channel_id="chan-123",
        channel_token="secret-token-xyz",
        resource_state="exists",
    )
    assert accepted is True
    await db_session.refresh(connection)
    assert connection.sync_token == "tok-2"


@pytest.mark.asyncio
async def test_sync_preserves_raw_recurrence_when_rrule_exceeds_local_bounds(
    db_session: AsyncSession,
    connection: CalendarConnection,
    sync_service: SyncService,
    mocked_google,
):
    mocked_google.get(GCAL_LIST_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    _sample_google_event(
                        "evt_large_count",
                        summary="Long Running Series",
                        recurrence=["RRULE:FREQ=DAILY;COUNT=1200"],
                    )
                ],
                "nextSyncToken": "tok-large",
            },
        )
    )

    stats = await sync_service.sync_connection(db_session, connection)
    assert stats == {"created": 1, "updated": 0, "deleted": 0, "skipped": 0}
    assert connection.sync_token == "tok-large"

    evt = (
        await db_session.execute(select(Event).where(Event.google_event_id == "evt_large_count"))
    ).scalar_one()
    assert evt.recurrence_config is None
    assert evt.raw_recurrence == ["RRULE:FREQ=DAILY;COUNT=1200"]
