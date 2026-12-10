# Google Calendar Two-Way Sync

FastAPI backend that keeps a PostgreSQL database and Google Calendar in sync both ways. Events created, updated, or deleted through the REST API are pushed to Google Calendar and saved in PostgreSQL, and changes made directly in Google Calendar are pulled back into PostgreSQL automatically.

## Tech Stack

- Python 3.12, FastAPI, Pydantic v2
- PostgreSQL 16, SQLAlchemy 2.0 (async via `asyncpg`), Alembic
- Google Calendar API v3 over `httpx.AsyncClient` + OAuth 2.0
- Docker / Docker Compose, `pytest`

## Google Calendar OAuth Setup

Before running the app, create OAuth 2.0 credentials in Google Cloud:

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create or select a project.
2. Go to **APIs & Services -> Library**, search for **Google Calendar API**, and enable it.
3. Go to **Google Auth Platform -> Overview / OAuth consent screen**, choose **External**, fill in an app name and email, and add your Google account under **Audience -> Test users**.
4. Under **Data Access / Scopes**, include:
   - `https://www.googleapis.com/auth/calendar`
   - `https://www.googleapis.com/auth/userinfo.email`
5. Go to **Clients -> Create client**, pick **Web application**, and add this Authorized redirect URI:
   ```text
   http://localhost:8000/auth/google/callback
   ```
6. Copy the generated Client ID and Client Secret for the next step.

## Quick Start (Docker Compose)

1. Copy the sample env file and fill in `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` (by default `GOOGLE_CALENDAR_ID=primary` uses your main calendar):

   ```bash
   cp .env.example .env
   ```

2. Build and start PostgreSQL + the API server:

   ```bash
   docker compose up --build
   ```

   On startup, `scripts/entrypoint.sh` automatically runs `alembic upgrade head` against PostgreSQL before launching Uvicorn (`--workers 1`), so no manual table setup is needed.

3. Connect your Google account once by opening this in your browser:

   ```text
   http://localhost:8000/auth/google/login
   ```

   After granting permission, Google redirects to `/auth/google/callback`, stores the OAuth tokens in PostgreSQL, and runs the initial sync.

4. Open Swagger UI to test the endpoints:

   ```text
   http://localhost:8000/docs
   ```

   (Visiting `http://localhost:8000/` also redirects straight to `/docs`.)

## Running Locally (Alternative to Docker App)

If you prefer running Uvicorn directly on your machine instead of the `app` container, start only Postgres from Docker Compose (mapped to host port `5433` so it won't clash with a local Postgres on `5432`) and reuse the `.env` file you created above:

```bash
docker compose up -d db
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

## API Endpoints

Full interactive documentation is served at `http://localhost:8000/docs`.

| Method | Path | What it does |
|---|---|---|
| `GET` | `/health` | Health check |
| `GET` | `/auth/google/login` | Redirects to Google OAuth consent screen (`?redirect=false` returns JSON URL) |
| `GET` | `/auth/google/callback` | Exchanges auth code, saves tokens, triggers initial sync |
| `GET` | `/auth/status` | Shows connected Google account, calendar ID, and last sync time |
| `POST` | `/events` | Create a normal or recurring event (optional `Idempotency-Key` header) |
| `GET` | `/events` | List events (`limit`, `offset`, `start_after`, `end_before`, `search`) |
| `GET` | `/events/{id}` | Fetch a single event by local UUID |
| `PATCH` | `/events/{id}` | Update an event or recurring series |
| `DELETE` | `/events/{id}` | Delete an event or entire recurring series |
| `POST` | `/webhooks/google-calendar` | Optional Google push notification receiver |

Example: create a recurring event:

```bash
curl -X POST http://localhost:8000/events \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: weekly-standup-001" \
  -d '{
    "title": "Team Standup",
    "description": "Weekly sync",
    "start_time": "2026-12-14T10:00:00+05:30",
    "end_time": "2026-12-14T10:30:00+05:30",
    "timezone": "Asia/Kolkata",
    "location": "Google Meet",
    "recurrence": {
      "frequency": "WEEKLY",
      "interval": 1,
      "by_day": ["MO", "WE", "FR"],
      "count": 6
    }
  }'
```

To verify two-way sync right away, rename the series in Google Calendar, wait ~30 seconds for the next poll, and call `GET /events/{id}` with the `id` from the create response. You should see the updated title returned from PostgreSQL.

## How Two-Way Sync Works

### Outbound (API -> Google Calendar & PostgreSQL)
- `POST`, `PATCH`, and `DELETE` call Google Calendar first over `httpx.AsyncClient` (non-blocking) and only commit to PostgreSQL after Google confirms the change. If Google is unreachable, the API returns `502`/`503` instead of leaving un-synced local state.
- `GET /events` and `GET /events/{id}` read directly from PostgreSQL.
- `POST /events` accepts an optional `Idempotency-Key` header and derives a deterministic base32hex Google event ID so retrying after a network timeout does not create a duplicate event.
- `PATCH` and `DELETE` send the stored `google_etag` in an `If-Match` header. If someone edited the event in Google Calendar in the meantime, Google returns `412 Precondition Failed`; the server fetches the latest version into PostgreSQL and returns `409 Conflict`.

### Inbound (Google Calendar -> PostgreSQL)
- A background `asyncio` task runs inside FastAPI's lifespan every **30 seconds** (`SYNC_POLL_INTERVAL_SECONDS`) and calls `events.list` with `singleEvents=false` and the saved `sync_token`.
- **Expected sync delay:** API writes appear in both systems immediately. Edits made directly in Google Calendar show up in PostgreSQL within ~30 seconds (or longer if Google is temporarily down and being retried).
- **Optional webhooks:** If `WEBHOOK_BASE_URL` is set to a public HTTPS URL, the app registers a Google Calendar `events.watch` channel and verifies `X-Goog-Channel-ID` + `X-Goog-Channel-Token` on `POST /webhooks/google-calendar`. Notifications trigger the exact same incremental sync (~1-3s delay), while the 30s poller stays on as a fallback and renews expiring channels.

### Preventing Sync Loops, Duplicates, and Stale State
- **One-way poller:** The poller only reads from Google and writes to PostgreSQL. It never pushes back to Google, so there is no loop.
- **Unique constraint + ETag check:** `(connection_id, google_event_id)` is unique at the database level. When the poller sees an event we just created or edited via our own API, the `etag` matches `events.google_etag` and the row is skipped.
- **Atomic sync bookmark:** `nextSyncToken` is only saved after all pages of a sync batch succeed. If a later page fails, the transaction rolls back and the next tick replays the batch safely.
- **`410 Gone` recovery:** If Google invalidates an old `sync_token`, the poller clears it, runs a full sync, and soft-deletes any local rows missing from the snapshot.
- **OAuth token refresh:** Access tokens expiring within 60 seconds are refreshed automatically using `refresh_token` under an `asyncio.Lock` and persisted back to PostgreSQL.

## Architecture and Database Schema

```text
app/
├── main.py                  # FastAPI app, lifespan poller, exception handlers
├── config.py                # Env configuration (pydantic-settings)
├── db/
│   ├── base.py              # DeclarativeBase
│   ├── session.py           # Async engine & AsyncSession dependency
│   └── models.py            # CalendarConnection and Event ORM models
├── schemas/                 # Pydantic request/response models & validation
├── services/
│   ├── google_oauth.py      # OAuth 2.0 flow & token refresh
│   ├── google_calendar.py   # Async httpx client for Google Calendar v3
│   ├── recurrence.py        # RecurrenceConfig <-> RFC 5545 RRULE helpers
│   ├── event_mapper.py      # Normalizes Google event JSON to DB fields
│   ├── event_service.py     # API CRUD, filtering/pagination, conflict handling
│   └── sync_service.py      # Incremental syncToken poller & webhook lifecycle
└── api/                     # Thin FastAPI routers (auth, events, webhooks)
```

Two tables in PostgreSQL:

1. `calendar_connections` stores OAuth tokens (`access_token`, `refresh_token`, `token_expires_at`), `calendar_id`, `sync_token`, `last_synced_at`, and optional webhook watch metadata (`watch_channel_id`, `watch_resource_id`, `watch_token`, `watch_expires_at`).
2. `events` stores `id` (UUID PK), `connection_id` (FK to `calendar_connections.id`), `google_event_id`, `google_etag`, event fields (`title`, `description`, `start_time`, `end_time`, `timezone`, `location`, `is_all_day`), `recurrence_config` (`JSONB`), `raw_recurrence` (`JSONB` so `EXDATE`/`RDATE` lines from Google survive partial edits), `google_updated_at`, and soft-delete fields (`is_deleted`, `deleted_at`).
   - Unique constraint on `(connection_id, google_event_id)`
   - Composite index on `(connection_id, is_deleted, start_time)`

## Database Migrations (Alembic)

Migrations are applied automatically when the Docker container starts (`alembic upgrade head`). After changing `app/db/models.py`, generate and apply a new migration with:

```bash
alembic revision --autogenerate -m "add column"
alembic upgrade head
```

## Running Tests

Tests run against a real PostgreSQL test database (`gcal_sync_test`, created automatically by Docker Compose) with Google API calls mocked via `respx`.

```bash
docker compose up -d db
pytest -v
```

## Known Limitations and Assumptions

- **Single worker:** The background poller runs inside FastAPI's lifespan with an in-process `asyncio.Lock` (`--workers 1`). Scaling horizontally across multiple workers would require moving the poller to a dedicated worker or coordinating with a Postgres advisory lock.
- **Whole-series recurring edits:** `PATCH` and `DELETE` target the master recurring event in Google Calendar. Individual occurrence overrides (`recurringEventId` items created in Google Calendar) are skipped during sync, while `EXDATE`/`RDATE` entries on the master series are preserved.
- **Single active calendar per API call:** Although `calendar_connections` can store multiple accounts, `/events` targets the most recent connection since there is no user login/multi-tenancy layer.
- **Token storage:** OAuth tokens are stored in PostgreSQL and app secrets live in `.env`. In production, tokens at rest should be encrypted (e.g. KMS / Fernet).
- **Webhooks require HTTPS:** Leave `WEBHOOK_BASE_URL` empty on localhost; Google only delivers push notifications to public HTTPS URLs.
