import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CalendarConnection, Event
from app.services.google_calendar import derive_google_event_id

GCAL_EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"


@pytest.mark.asyncio
async def test_event_crud_and_filtering_pagination(
    api_client: httpx.AsyncClient,
    connection: CalendarConnection,
    mocked_google,
):
    # 1. Create recurring event via REST API
    create_route = mocked_google.post(GCAL_EVENTS_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "gcal_evt_1",
                "etag": '"etag-v1"',
                "status": "confirmed",
                "summary": "Weekly Architecture Review",
                "description": "Review sync design",
                "location": "Meet",
                "start": {"dateTime": "2026-12-10T10:00:00+05:30", "timeZone": "Asia/Kolkata"},
                "end": {"dateTime": "2026-12-10T11:00:00+05:30", "timeZone": "Asia/Kolkata"},
                "recurrence": [
                    "RRULE:FREQ=WEEKLY;INTERVAL=1;COUNT=4",
                    "EXDATE;TZID=Asia/Kolkata:20261217T100000",
                ],
                "updated": "2026-12-09T09:00:00Z",
            },
        )
    )

    resp = await api_client.post(
        "/events",
        json={
            "title": "Weekly Architecture Review",
            "description": "Review sync design",
            "start_time": "2026-12-10T10:00:00+05:30",
            "end_time": "2026-12-10T11:00:00+05:30",
            "timezone": "Asia/Kolkata",
            "location": "Meet",
            "recurrence": {"frequency": "WEEKLY", "interval": 1, "count": 4},
        },
    )
    assert resp.status_code == 201
    created = resp.json()
    event_id = created["id"]
    assert created["google_event_id"] == "gcal_evt_1"
    assert created["recurrence"]["frequency"] == "WEEKLY"
    assert created["recurrence"]["count"] == 4

    sent_payload = json.loads(create_route.calls[0].request.content)
    assert sent_payload["recurrence"] == ["RRULE:FREQ=WEEKLY;COUNT=4"]

    # 2. List with search & pagination
    list_resp = await api_client.get("/events", params={"search": "architecture", "limit": 10, "offset": 0})
    assert list_resp.status_code == 200
    body = list_resp.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == event_id

    # 3. Partial PATCH (title only) must send If-Match AND preserve EXDATE in recurrence!
    patch_route = mocked_google.patch(f"{GCAL_EVENTS_URL}/gcal_evt_1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "gcal_evt_1",
                "etag": '"etag-v2"',
                "status": "confirmed",
                "summary": "Renamed Review",
                "description": "Review sync design",
                "location": "Meet",
                "start": {"dateTime": "2026-12-10T10:00:00+05:30", "timeZone": "Asia/Kolkata"},
                "end": {"dateTime": "2026-12-10T11:00:00+05:30", "timeZone": "Asia/Kolkata"},
                "recurrence": [
                    "RRULE:FREQ=WEEKLY;INTERVAL=1;COUNT=4",
                    "EXDATE;TZID=Asia/Kolkata:20261217T100000",
                ],
                "updated": "2026-12-09T09:05:00Z",
            },
        )
    )

    patch_resp = await api_client.patch(f"/events/{event_id}", json={"title": "Renamed Review"})
    assert patch_resp.status_code == 200
    assert patch_resp.json()["title"] == "Renamed Review"
    assert patch_route.calls[0].request.headers["if-match"] == '"etag-v1"'
    patch_body = json.loads(patch_route.calls[0].request.content)
    assert "EXDATE;TZID=Asia/Kolkata:20261217T100000" in patch_body["recurrence"]

    # 4. Delete entire recurring series
    delete_route = mocked_google.delete(f"{GCAL_EVENTS_URL}/gcal_evt_1").mock(
        return_value=httpx.Response(204)
    )
    del_resp = await api_client.delete(f"/events/{event_id}")
    assert del_resp.status_code == 204
    assert delete_route.calls[0].request.headers["if-match"] == '"etag-v2"'

    # 5. GET after delete returns 404
    get_resp = await api_client.get(f"/events/{event_id}")
    assert get_resp.status_code == 404


@pytest.mark.asyncio
async def test_uncertain_create_recovery_with_idempotency_key(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    connection: CalendarConnection,
    mocked_google,
):
    idem_key = "client-req-42"
    expected_gcal_id = derive_google_event_id(idem_key)

    # Simulate: earlier attempt created the event in Google but timed out before DB write.
    # On retry with same Idempotency-Key, Google returns 409 -> backend fetches & reconciles.
    mocked_google.post(GCAL_EVENTS_URL).mock(
        return_value=httpx.Response(409, json={"error": {"message": "The requested identifier already exists."}})
    )
    mocked_google.get(f"{GCAL_EVENTS_URL}/{expected_gcal_id}").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": expected_gcal_id,
                "etag": '"etag-recovered"',
                "status": "confirmed",
                "summary": "Client Retry Meeting",
                "start": {"dateTime": "2026-12-12T15:00:00Z", "timeZone": "UTC"},
                "end": {"dateTime": "2026-12-12T16:00:00Z", "timeZone": "UTC"},
                "updated": "2026-12-09T10:00:00Z",
            },
        )
    )

    resp = await api_client.post(
        "/events",
        headers={"Idempotency-Key": idem_key},
        json={
            "title": "Client Retry Meeting",
            "start_time": "2026-12-12T15:00:00Z",
            "end_time": "2026-12-12T16:00:00Z",
            "timezone": "UTC",
        },
    )
    assert resp.status_code == 201
    assert resp.json()["google_event_id"] == expected_gcal_id

    # A second retry with the same Idempotency-Key returns the existing DB row without hitting Google again.
    replay = await api_client.post(
        "/events",
        headers={"Idempotency-Key": idem_key},
        json={
            "title": "Client Retry Meeting",
            "start_time": "2026-12-12T15:00:00Z",
            "end_time": "2026-12-12T16:00:00Z",
            "timezone": "UTC",
        },
    )
    assert replay.status_code == 201
    assert replay.json()["id"] == resp.json()["id"]

    rows = (await db_session.execute(select(Event))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_concurrent_edit_412_refreshes_local_and_returns_409(
    api_client: httpx.AsyncClient,
    connection: CalendarConnection,
    mocked_google,
):
    mocked_google.post(GCAL_EVENTS_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "gcal_conflict",
                "etag": '"etag-old"',
                "status": "confirmed",
                "summary": "Original Title",
                "start": {"dateTime": "2026-12-14T10:00:00Z", "timeZone": "UTC"},
                "end": {"dateTime": "2026-12-14T11:00:00Z", "timeZone": "UTC"},
            },
        )
    )
    created = (
        await api_client.post(
            "/events",
            json={
                "title": "Original Title",
                "start_time": "2026-12-14T10:00:00Z",
                "end_time": "2026-12-14T11:00:00Z",
                "timezone": "UTC",
            },
        )
    ).json()

    # Someone edited the event directly in Google Calendar 5 seconds ago -> PATCH gets 412
    mocked_google.patch(f"{GCAL_EVENTS_URL}/gcal_conflict").mock(
        return_value=httpx.Response(412, json={"error": {"message": "Precondition Failed"}})
    )
    mocked_google.get(f"{GCAL_EVENTS_URL}/gcal_conflict").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "gcal_conflict",
                "etag": '"etag-newer-in-gcal"',
                "status": "confirmed",
                "summary": "Edited In Google Calendar",
                "start": {"dateTime": "2026-12-14T10:00:00Z", "timeZone": "UTC"},
                "end": {"dateTime": "2026-12-14T11:00:00Z", "timeZone": "UTC"},
            },
        )
    )

    conflict_resp = await api_client.patch(
        f"/events/{created['id']}",
        json={"title": "My Stale Edit"},
    )
    assert conflict_resp.status_code == 409

    # Verify local DB was refreshed with Google's latest title
    refreshed = (await api_client.get(f"/events/{created['id']}")).json()
    assert refreshed["title"] == "Edited In Google Calendar"


@pytest.mark.asyncio
async def test_expired_oauth_token_refreshes_automatically(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    connection: CalendarConnection,
    mocked_google,
):
    connection.token_expires_at = datetime.now(UTC) - timedelta(minutes=5)
    await db_session.commit()

    mocked_google.post(GOOGLE_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={"access_token": "fresh-access-token", "expires_in": 3600},
        )
    )
    create_route = mocked_google.post(GCAL_EVENTS_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "gcal_after_refresh",
                "etag": '"e1"',
                "status": "confirmed",
                "summary": "Post-Refresh Event",
                "start": {"dateTime": "2026-12-15T10:00:00Z", "timeZone": "UTC"},
                "end": {"dateTime": "2026-12-15T11:00:00Z", "timeZone": "UTC"},
            },
        )
    )

    resp = await api_client.post(
        "/events",
        json={
            "title": "Post-Refresh Event",
            "start_time": "2026-12-15T10:00:00Z",
            "end_time": "2026-12-15T11:00:00Z",
            "timezone": "UTC",
        },
    )
    assert resp.status_code == 201
    assert create_route.calls[0].request.headers["authorization"] == "Bearer fresh-access-token"

    await db_session.refresh(connection)
    assert connection.access_token == "fresh-access-token"


@pytest.mark.asyncio
async def test_google_api_failure_returns_502_without_saving_local_row(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    connection: CalendarConnection,
    mocked_google,
):
    mocked_google.post(GCAL_EVENTS_URL).mock(
        return_value=httpx.Response(500, text="Google upstream error")
    )

    resp = await api_client.post(
        "/events",
        json={
            "title": "Should Not Persist",
            "start_time": "2026-12-16T10:00:00Z",
            "end_time": "2026-12-16T11:00:00Z",
            "timezone": "UTC",
        },
    )
    assert resp.status_code == 502

    rows = (await db_session.execute(select(Event))).scalars().all()
    assert len(rows) == 0


@pytest.mark.asyncio
async def test_create_without_idempotency_key_sends_stable_google_id(
    api_client: httpx.AsyncClient,
    connection: CalendarConnection,
    mocked_google,
):
    captured_ids: list[str] = []

    def handle_create(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "id" in body
        captured_ids.append(body["id"])
        return httpx.Response(
            200,
            json={
                "id": body["id"],
                "etag": '"etag-auto-id"',
                "status": "confirmed",
                "summary": body["summary"],
                "start": body["start"],
                "end": body["end"],
            },
        )

    mocked_google.post(GCAL_EVENTS_URL).mock(side_effect=handle_create)

    resp = await api_client.post(
        "/events",
        json={
            "title": "Auto-ID Meeting",
            "start_time": "2026-12-16T10:00:00Z",
            "end_time": "2026-12-16T11:00:00Z",
            "timezone": "UTC",
        },
    )
    assert resp.status_code == 201
    assert len(captured_ids) == 1
    assert resp.json()["google_event_id"] == captured_ids[0]
