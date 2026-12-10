import asyncio
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.models import CalendarConnection, Event
from app.services.event_mapper import apply_google_event_to_model, extract_google_event_fields
from app.services.exceptions import GoogleAPIError, GoogleOAuthError, SyncTokenExpiredError
from app.services.google_calendar import GoogleCalendarClient
from app.services.google_oauth import GoogleOAuthService

logger = logging.getLogger(__name__)

# Renew Google watch channels when fewer than 6 hours remain before expiry.
WATCH_RENEW_BUFFER = timedelta(hours=6)


class SyncService:
    """Pulls changes from Google Calendar into PostgreSQL using incremental syncToken."""

    def __init__(
        self,
        settings: Settings,
        oauth_service: GoogleOAuthService,
        gcal_client: GoogleCalendarClient,
    ) -> None:
        self._settings = settings
        self._oauth = oauth_service
        self._gcal = gcal_client
        self._sync_lock = asyncio.Lock()

    async def sync_all_connections(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> dict[str, int]:
        async with session_factory() as db:
            result = await db.execute(select(CalendarConnection))
            connections = list(result.scalars().all())

        totals = {"created": 0, "updated": 0, "deleted": 0, "skipped": 0}
        for conn in connections:
            async with session_factory() as db:
                refreshed = await db.get(CalendarConnection, conn.id)
                if refreshed is None:
                    continue
                try:
                    stats = await self.sync_connection(db, refreshed)
                    for key in totals:
                        totals[key] += stats.get(key, 0)
                    await self.ensure_watch_channel(db, refreshed)
                except (GoogleAPIError, GoogleOAuthError) as exc:
                    logger.error("Sync failed for connection %s: %s", conn.id, exc)
                except Exception:
                    logger.exception("Unexpected error syncing connection %s", conn.id)
        return totals

    async def sync_connection(
        self,
        db: AsyncSession,
        connection: CalendarConnection,
    ) -> dict[str, int]:
        """Run one serialized sync cycle for a connection (incremental with 410 full-sync fallback)."""
        async with self._sync_lock:
            connection_id = connection.id
            access_token = await self._oauth.ensure_valid_access_token(db, connection)

            if connection.sync_token:
                try:
                    return await self._run_sync_batch(
                        db,
                        connection=connection,
                        access_token=access_token,
                        sync_token=connection.sync_token,
                    )
                except SyncTokenExpiredError:
                    logger.warning(
                        "syncToken expired (410 Gone) for connection %s; running full resync",
                        connection_id,
                    )
                    # Rollback in _run_sync_batch expires ORM attributes; refresh before reusing.
                    await db.refresh(connection)
                    connection.sync_token = None
                    await db.commit()

            return await self._run_sync_batch(
                db,
                connection=connection,
                access_token=access_token,
                sync_token=None,
            )

    async def _run_sync_batch(
        self,
        db: AsyncSession,
        *,
        connection: CalendarConnection,
        access_token: str,
        sync_token: str | None,
    ) -> dict[str, int]:
        is_full_sync = sync_token is None
        stats = {"created": 0, "updated": 0, "deleted": 0, "skipped": 0}
        seen_google_ids: set[str] = set()
        page_token: str | None = None
        next_sync_token: str | None = None
        calendar_tz = "UTC"

        try:
            while True:
                page = await self._gcal.list_events_page(
                    access_token=access_token,
                    calendar_id=connection.calendar_id,
                    sync_token=sync_token,
                    page_token=page_token,
                )
                calendar_tz = page.get("timeZone") or calendar_tz

                for item in page.get("items", []):
                    outcome = await self._apply_item(
                        db,
                        connection=connection,
                        item=item,
                        fallback_timezone=calendar_tz,
                    )
                    stats[outcome] += 1
                    if is_full_sync and item.get("status") != "cancelled" and not item.get("recurringEventId"):
                        seen_google_ids.add(item["id"])

                page_token = page.get("nextPageToken")
                if not page_token:
                    next_sync_token = page.get("nextSyncToken")
                    break

            if is_full_sync:
                # Reconcile local rows deleted in Google while offline / after 410 Gone.
                reconciled = await self._reconcile_missing_events(db, connection.id, seen_google_ids)
                stats["deleted"] += reconciled

            # Advance the syncToken bookmark ONLY after every page has been applied cleanly.
            if next_sync_token:
                connection.sync_token = next_sync_token
            connection.last_synced_at = datetime.now(UTC)
            await db.commit()

            logger.info(
                "Sync complete (%s) connection=%s created=%d updated=%d deleted=%d skipped=%d",
                "full" if is_full_sync else "incremental",
                connection.id,
                stats["created"],
                stats["updated"],
                stats["deleted"],
                stats["skipped"],
            )
            return stats
        except Exception:
            await db.rollback()
            raise

    async def _apply_item(
        self,
        db: AsyncSession,
        *,
        connection: CalendarConnection,
        item: dict[str, Any],
        fallback_timezone: str,
    ) -> str:
        google_event_id = item.get("id")
        if not google_event_id:
            return "skipped"

        # Single-occurrence overrides/cancellations reference a master series via recurringEventId.
        # This backend manages master recurring series; skip individual occurrence overrides.
        if item.get("recurringEventId"):
            logger.debug("Skipping recurring instance override %s", google_event_id)
            return "skipped"

        existing = await self._find_event(db, connection.id, google_event_id)

        if item.get("status") == "cancelled":
            if existing is None or existing.is_deleted:
                return "skipped"
            existing.is_deleted = True
            existing.deleted_at = datetime.now(UTC)
            existing.google_etag = item.get("etag")
            return "deleted"

        incoming_etag = item.get("etag")
        if existing is not None:
            if not existing.is_deleted and incoming_etag and existing.google_etag == incoming_etag:
                return "skipped"
            apply_google_event_to_model(existing, item, fallback_timezone=fallback_timezone)
            return "updated"

        fields = extract_google_event_fields(item, fallback_timezone=fallback_timezone)
        db.add(Event(connection_id=connection.id, **fields))
        return "created"

    async def _reconcile_missing_events(
        self,
        db: AsyncSession,
        connection_id: uuid.UUID,
        seen_google_ids: set[str],
    ) -> int:
        stmt = select(Event).where(
            Event.connection_id == connection_id,
            Event.is_deleted.is_(False),
        )
        local_events = (await db.execute(stmt)).scalars().all()
        now = datetime.now(UTC)
        removed = 0
        for evt in local_events:
            if evt.google_event_id not in seen_google_ids:
                evt.is_deleted = True
                evt.deleted_at = now
                removed += 1
        return removed

    async def _find_event(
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

    async def ensure_watch_channel(
        self,
        db: AsyncSession,
        connection: CalendarConnection,
    ) -> bool:
        """Register or renew an optional Google Calendar push notification channel."""
        base_url = (self._settings.webhook_base_url or "").strip().rstrip("/")
        if not base_url:
            return False

        now = datetime.now(UTC)
        if (
            connection.watch_channel_id
            and connection.watch_expires_at
            and connection.watch_expires_at > now + WATCH_RENEW_BUFFER
        ):
            return False

        access_token = await self._oauth.ensure_valid_access_token(db, connection)

        if connection.watch_channel_id and connection.watch_resource_id:
            await self._gcal.stop_channel(
                access_token=access_token,
                channel_id=connection.watch_channel_id,
                resource_id=connection.watch_resource_id,
            )

        channel_id = str(uuid.uuid4())
        watch_token = secrets.token_urlsafe(32)
        webhook_url = f"{base_url}/webhooks/google-calendar"

        try:
            watch_resp = await self._gcal.watch_events(
                access_token=access_token,
                calendar_id=connection.calendar_id,
                channel_id=channel_id,
                token=watch_token,
                webhook_url=webhook_url,
            )
        except GoogleAPIError as exc:
            logger.warning("Could not register Google watch channel (%s); polling remains active", exc)
            return False

        connection.watch_channel_id = watch_resp.get("id", channel_id)
        connection.watch_resource_id = watch_resp.get("resourceId")
        connection.watch_token = watch_token
        expiration_ms = watch_resp.get("expiration")
        if expiration_ms:
            connection.watch_expires_at = datetime.fromtimestamp(int(expiration_ms) / 1000, tz=UTC)
        await db.commit()
        logger.info(
            "Registered Google watch channel id=%s expires_at=%s",
            connection.watch_channel_id,
            connection.watch_expires_at,
        )
        return True

    async def handle_webhook_notification(
        self,
        db: AsyncSession,
        *,
        channel_id: str | None,
        channel_token: str | None,
        resource_state: str | None,
    ) -> bool:
        """Verify Google webhook headers and trigger an immediate incremental sync."""
        if not channel_id or not channel_token:
            return False

        result = await db.execute(
            select(CalendarConnection).where(CalendarConnection.watch_channel_id == channel_id)
        )
        connection = result.scalar_one_or_none()
        if connection is None or not connection.watch_token:
            return False

        if not secrets.compare_digest(connection.watch_token, channel_token):
            return False

        if resource_state == "sync":
            logger.info("Received Google webhook initial handshake for channel %s", channel_id)
            return True

        logger.info("Webhook push received (state=%s); triggering incremental sync", resource_state)
        await self.sync_connection(db, connection)
        return True

    async def run_polling_loop(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Background loop that polls Google Calendar every N seconds until cancelled."""
        interval = max(5, self._settings.sync_poll_interval_seconds)
        logger.info("Starting background Google Calendar sync poller (interval=%ds)", interval)
        try:
            while True:
                try:
                    await self.sync_all_connections(session_factory)
                except Exception:
                    logger.exception("Unhandled error in background sync poller tick")
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            logger.info("Background Google Calendar sync poller stopped")
            raise
