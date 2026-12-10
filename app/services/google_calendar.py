import asyncio
import base64
import hashlib
import logging
from typing import Any
from urllib.parse import quote

import httpx

from app.services.exceptions import (
    GoogleAPIError,
    GoogleEventAlreadyExistsError,
    GooglePreconditionFailedError,
    SyncTokenExpiredError,
)

logger = logging.getLogger(__name__)

GOOGLE_CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def derive_google_event_id(idempotency_key: str) -> str:
    """Derive a deterministic Google Calendar event ID from a client idempotency key.

    Google Calendar requires event IDs to use lowercase base32hex characters ([a-v0-9])
    and be between 5 and 1024 characters long.
    """
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).digest()
    encoded = base64.b32hexencode(digest).decode("ascii").rstrip("=").lower()
    return encoded[:32]


class GoogleCalendarClient:
    """Async Google Calendar API v3 client built on httpx.AsyncClient."""

    def __init__(self, http_client: httpx.AsyncClient, max_retries: int = 3) -> None:
        self._http = http_client
        self._max_retries = max(1, max_retries)

    async def _request(
        self,
        method: str,
        path: str,
        access_token: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        url = f"{GOOGLE_CALENDAR_API_BASE}{path}"
        headers = {"Authorization": f"Bearer {access_token}"}
        if extra_headers:
            headers.update(extra_headers)

        last_exc: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                response = await self._http.request(
                    method=method,
                    url=url,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    backoff = 0.5 * (2 ** (attempt - 1))
                    logger.warning(
                        "Google API %s %s transport error (attempt %d/%d): %s; retrying in %.1fs",
                        method,
                        path,
                        attempt,
                        self._max_retries,
                        exc,
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    continue
                raise GoogleAPIError(
                    f"Google Calendar API unreachable after {self._max_retries} attempts",
                    status_code=503,
                ) from exc

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                backoff = 0.5 * (2 ** (attempt - 1))
                logger.warning(
                    "Google API %s %s returned %d (attempt %d/%d); retrying in %.1fs",
                    method,
                    path,
                    response.status_code,
                    attempt,
                    self._max_retries,
                    backoff,
                )
                await asyncio.sleep(backoff)
                continue

            return response

        raise GoogleAPIError("Google Calendar API request failed", status_code=503) from last_exc

    async def create_event(
        self,
        access_token: str,
        calendar_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        cal_id = quote(calendar_id, safe="")
        response = await self._request(
            "POST",
            f"/calendars/{cal_id}/events",
            access_token,
            json_body=payload,
        )
        if response.status_code == 409:
            raise GoogleEventAlreadyExistsError("Event with this Google ID already exists")
        if response.status_code not in (200, 201):
            raise GoogleAPIError(
                f"Google Calendar create failed ({response.status_code}): {response.text}",
                status_code=502,
            )
        return response.json()

    async def get_event(
        self,
        access_token: str,
        calendar_id: str,
        google_event_id: str,
    ) -> dict[str, Any]:
        cal_id = quote(calendar_id, safe="")
        evt_id = quote(google_event_id, safe="")
        response = await self._request(
            "GET",
            f"/calendars/{cal_id}/events/{evt_id}",
            access_token,
        )
        if response.status_code != 200:
            raise GoogleAPIError(
                f"Google Calendar get failed ({response.status_code}): {response.text}",
                status_code=502,
            )
        return response.json()

    async def update_event(
        self,
        access_token: str,
        calendar_id: str,
        google_event_id: str,
        payload: dict[str, Any],
        etag: str | None = None,
    ) -> dict[str, Any]:
        cal_id = quote(calendar_id, safe="")
        evt_id = quote(google_event_id, safe="")
        extra_headers = {"If-Match": etag} if etag else None
        response = await self._request(
            "PATCH",
            f"/calendars/{cal_id}/events/{evt_id}",
            access_token,
            json_body=payload,
            extra_headers=extra_headers,
        )
        if response.status_code == 412:
            raise GooglePreconditionFailedError("Event was modified in Google Calendar")
        if response.status_code != 200:
            raise GoogleAPIError(
                f"Google Calendar update failed ({response.status_code}): {response.text}",
                status_code=502,
            )
        return response.json()

    async def delete_event(
        self,
        access_token: str,
        calendar_id: str,
        google_event_id: str,
        etag: str | None = None,
    ) -> None:
        cal_id = quote(calendar_id, safe="")
        evt_id = quote(google_event_id, safe="")
        extra_headers = {"If-Match": etag} if etag else None
        response = await self._request(
            "DELETE",
            f"/calendars/{cal_id}/events/{evt_id}",
            access_token,
            extra_headers=extra_headers,
        )
        if response.status_code == 412:
            raise GooglePreconditionFailedError("Event was modified in Google Calendar")
        if response.status_code in (200, 204, 404, 410):
            return
        raise GoogleAPIError(
            f"Google Calendar delete failed ({response.status_code}): {response.text}",
            status_code=502,
        )

    async def list_events_page(
        self,
        access_token: str,
        calendar_id: str,
        *,
        sync_token: str | None = None,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        cal_id = quote(calendar_id, safe="")
        params: dict[str, Any] = {
            # Keep recurring events as master series with RRULE instead of expanding instances.
            "singleEvents": "false",
            "maxResults": 250,
        }
        if sync_token:
            params["syncToken"] = sync_token
            params["showDeleted"] = "true"
        else:
            params["showDeleted"] = "false"

        if page_token:
            params["pageToken"] = page_token

        response = await self._request(
            "GET",
            f"/calendars/{cal_id}/events",
            access_token,
            params=params,
        )
        if response.status_code == 410:
            raise SyncTokenExpiredError("Google Calendar syncToken expired (410 Gone)")
        if response.status_code != 200:
            raise GoogleAPIError(
                f"Google Calendar list failed ({response.status_code}): {response.text}",
                status_code=502,
            )
        return response.json()

    async def watch_events(
        self,
        access_token: str,
        calendar_id: str,
        channel_id: str,
        token: str,
        webhook_url: str,
    ) -> dict[str, Any]:
        cal_id = quote(calendar_id, safe="")
        payload = {
            "id": channel_id,
            "type": "web_hook",
            "address": webhook_url,
            "token": token,
        }
        response = await self._request(
            "POST",
            f"/calendars/{cal_id}/events/watch",
            access_token,
            json_body=payload,
        )
        if response.status_code != 200:
            raise GoogleAPIError(
                f"Google Calendar watch registration failed ({response.status_code}): {response.text}",
                status_code=502,
            )
        return response.json()

    async def stop_channel(
        self,
        access_token: str,
        channel_id: str,
        resource_id: str,
    ) -> None:
        response = await self._request(
            "POST",
            "/channels/stop",
            access_token,
            json_body={"id": channel_id, "resourceId": resource_id},
        )
        if response.status_code not in (200, 204, 404):
            logger.warning(
                "Failed to stop watch channel %s (%s): %s",
                channel_id,
                response.status_code,
                response.text,
            )
