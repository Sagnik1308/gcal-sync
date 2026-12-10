# Google Calendar Two-Way Sync Backend

A modular, fully asynchronous **FastAPI** backend that integrates with **Google Calendar API v3** via **OAuth 2.0** and maintains automatic two-way synchronization with **PostgreSQL** using **SQLAlchemy 2.0** and **Alembic**.

---

## Features

- **Full Event CRUD (`POST`, `GET`, `PATCH`, `DELETE /events`)** with filtering and pagination (`limit`, `offset`, `start_after`, `end_before`, `search`).
- **Native Recurring Events** using RFC 5545 `RRULE` (`DAILY`, `WEEKLY`, `MONTHLY`, custom `interval`, `by_day`, `until`, or `count`). Updates and deletes operate on the master recurring series, while preserving `EXDATE`/`RDATE` entries created in Google Calendar.
- **Automatic Two-Way Synchronization** powered by Google Calendar's incremental `syncToken` API:
  - **API → Google & PostgreSQL:** Writes hit Google Calendar first, persist the confirmed result in PostgreSQL, and then return success.
  - **Google → PostgreSQL:** Background async poller runs every **30 seconds** (configurable) using `syncToken` and writes *only* to PostgreSQL—preventing sync loops by design.
  - **Optional Push Webhooks (`POST /webhooks/google-calendar`):** When `WEBHOOK_BASE_URL` is configured with a public HTTPS URL, the app automatically registers and renews a Google Calendar `events.watch` channel to trigger near-real-time sync (~1–2s) using the exact same sync engine.
- **Reliability & Consistency:**
  - **Idempotent Uncertain Creates:** Optional `Idempotency-Key` header derives a deterministic Google Calendar base32hex event ID (`[a-v0-9]`), allowing safe retries after timeouts without creating duplicate events.
  - **Optimistic Concurrency (`If-Match` / `412`):** `PATCH` and `DELETE` send the stored `google_etag` via `If-Match`. If the event was edited in Google Calendar concurrently, Google returns `412`; the backend refreshes the local row from Google and returns `409 Conflict`.
  - **Atomic `syncToken` Bookmarking & `410 Gone` Recovery:** `nextSyncToken` is committed only after all pages in a sync batch succeed. If Google invalidates the token (`410 Gone`), the app runs a full sync and soft-deletes local records absent from the completed snapshot.
  - **Automatic OAuth 2.0 Token Refresh:** Expired access tokens are transparently refreshed using `refresh_token` and persisted to PostgreSQL under an `asyncio.Lock`.
- **Automatic Alembic Migrations:** Version-controlled migrations apply automatically on startup (`alembic upgrade head`) with zero manual SQL.

---

## Architecture

### Project Structure

```text
gcal-sync/
├── app/
│   ├── main.py                  # FastAPI app, lifespan (background poller), exception handlers
│   ├── config.py                # Pydantic Settings loaded from .env
│   ├── logging_config.py        # Structured logging setup
│   ├── db/
│   │   ├── base.py              # SQLAlchemy DeclarativeBase
│   │   ├── session.py           # Async engine & AsyncSession dependency
│   │   └── models.py            # CalendarConnection & Event ORM models
│   ├── schemas/
│   │   ├── auth.py              # OAuth status & callback response schemas
│   │   └── event.py             # RecurrenceConfig, EventCreate, EventUpdate, EventResponse
│   ├── services/
│   │   ├── exceptions.py        # Domain exceptions mapped to HTTP status codes
│   │   ├── google_oauth.py      # OAuth 2.0 flow & automatic token refresh
│   │   ├── google_calendar.py   # Async httpx Google Calendar API v3 client
│   │   ├── recurrence.py        # RecurrenceConfig <-> RFC 5545 RRULE mapper
│   │   ├── event_mapper.py      # Google Calendar resource <-> Event model normalization
│   │   ├── event_service.py     # API -> Google -> PostgreSQL write path & queries
│   │   └── sync_service.py      # Google -> PostgreSQL incremental poller & webhook handler
│   └── api/
│       ├── deps.py              # FastAPI service dependencies
│       ├── auth.py              # /auth/google/login, /auth/google/callback, /auth/status
│       ├── events.py            # /events CRUD endpoints
│       └── webhooks.py          # Optional /webhooks/google-calendar endpoint
├── alembic/
│   ├── env.py                   # Async Alembic configuration bound to Base.metadata
│   └── versions/
│       └── 0001_initial_schema.py
├── scripts/
│   ├── entrypoint.sh            # Auto-runs `alembic upgrade head` then uvicorn (--workers 1)
│   └── init-test-db.sql         # Creates gcal_sync_test DB in Docker Postgres for pytest
├── tests/
│   ├── conftest.py              # PostgreSQL async fixtures & respx Google mocks
│   ├── test_recurrence.py
│   ├── test_sync_service.py
│   └── test_events_api.py
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
└── .env.example
```

### Database Schema

1. **`calendar_connections`**
   - Stores the OAuth 2.0 credentials (`access_token`, `refresh_token`, `token_expires_at`), target `calendar_id` (default `"primary"`), incremental sync bookmark (`sync_token`, `last_synced_at`), and optional webhook watch channel metadata (`watch_channel_id`, `watch_resource_id`, `watch_token`, `watch_expires_at`).
2. **`events`**
   - `id` (UUID PK), `connection_id` (FK → `calendar_connections.id`, `ON DELETE CASCADE`), `google_event_id`, `google_etag`, `title`, `description`, `start_time` (`TIMESTAMPTZ`), `end_time` (`TIMESTAMPTZ`), `timezone`, `location`, `is_all_day`, `recurrence_config` (`JSONB`), `raw_recurrence` (`JSONB`), `google_updated_at`, `is_deleted`, `deleted_at`, `created_at`, `updated_at`.
   - **Constraints & Indexes:**
     - `UNIQUE (connection_id, google_event_id)` prevents duplicate records during sync or retries.
     - Composite index `(connection_id, is_deleted, start_time)` optimizes listing and date-range filtering.

---

## Synchronization Mechanism & Expected Delay

| Direction | Mechanism | Expected Delay |
|---|---|---|
| **REST API → Google Calendar & DB** | Synchronous non-blocking `httpx.AsyncClient` call to Google Calendar, followed by PostgreSQL commit. | **Immediate** (within the HTTP request) |
| **Google Calendar → PostgreSQL (Default)** | Background `asyncio` poller invoking `events.list(syncToken=..., singleEvents=false, showDeleted=true)`. | **Up to 30 seconds** (configurable via `SYNC_POLL_INTERVAL_SECONDS`; longer during Google outages/retries) |
| **Google Calendar → PostgreSQL (Optional Webhook)** | Google push notification to `POST /webhooks/google-calendar` triggers the same `syncToken` incremental sync immediately; 30s poller acts as a safety net and channel renewer. | **~1–3 seconds** (requires public HTTPS `WEBHOOK_BASE_URL`) |

### How Sync Loops & Duplicates Are Prevented

1. **Strict Directional Separation:** API writes push to Google and save to PostgreSQL; the poller *only* reads from Google and writes to PostgreSQL—it never writes back to Google.
2. **Unique Constraint:** `(connection_id, google_event_id)` makes duplicate rows impossible even if a sync batch is replayed.
3. **ETag Short-Circuiting:** When the poller sees an event whose `etag` matches `events.google_etag` already saved from our own API write, it skips the redundant DB update.
4. **Single-Flight Execution:** The server runs a single worker (`--workers 1`) and wraps sync execution in an `asyncio.Lock` so only one sync cycle can advance the `sync_token` bookmark at a time.

---

## Google Cloud OAuth 2.0 Setup

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create (or select) a project.
2. Go to **APIs & Services → Library**, search for **Google Calendar API**, and click **Enable**.
3. Go to **APIs & Services → OAuth consent screen**:
   - Choose **External** (or Internal if using Google Workspace) and fill in the app name and email.
   - Add scopes:
     - `https://www.googleapis.com/auth/calendar`
     - `https://www.googleapis.com/auth/userinfo.email`
   - Under **Test users**, add the Google account email you will use for testing.
4. Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
   - Application type: **Web application**
   - Authorized redirect URI: `http://localhost:8000/auth/google/callback`
5. Copy the **Client ID** and **Client Secret** into your local `.env` file.
6. *(Recommended)* Create a dedicated test calendar in Google Calendar (Settings → Add calendar → Create new calendar), copy its **Calendar ID** (under *Integrate calendar*), and set `GOOGLE_CALENDAR_ID` in `.env` so test events stay separate from your personal calendar.

---

## Installation & Running

### Option A: Docker Compose (Recommended)

1. Copy `.env.example` to `.env` and fill in `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`:
   ```bash
   cp .env.example .env
   ```
2. Start PostgreSQL and the FastAPI app (Alembic migrations run automatically on startup):
   ```bash
   docker compose up --build
   ```
3. Open your browser and complete OAuth once:
   - Visit `http://localhost:8000/auth/google/login`
   - Grant calendar access; Google redirects back to `/auth/google/callback`, persists tokens in PostgreSQL, and runs the initial sync.
4. Open Swagger UI at `http://localhost:8000/docs`.

### Option B: Local Development (`uv` or `venv`)

1. Start PostgreSQL (e.g., `docker compose up -d db` or a local Postgres instance with a `gcal_sync` database).
2. Create a virtual environment and install dependencies:
   ```bash
   uv venv && source .venv/bin/activate
   uv pip install -e ".[dev]"
   ```
3. Copy `.env.example` to `.env` and set your credentials.
4. Apply migrations and start the server:
   ```bash
   alembic upgrade head
   uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
   ```

---

## Database Migrations (Alembic)

- **Automatic on startup:** `scripts/entrypoint.sh` executes `alembic upgrade head` before starting Uvicorn, so launching against an empty PostgreSQL database creates the full schema automatically.
- **Generating a new migration after editing `app/db/models.py`:**
  ```bash
  alembic revision --autogenerate -m "describe change"
  alembic upgrade head
  ```

---

## API Overview

Interactive OpenAPI / Swagger documentation is served automatically at **`http://localhost:8000/docs`** (and ReDoc at `/redoc`).

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/health` | Health check |
| `GET` | `/auth/google/login` | Start Google OAuth 2.0 flow (`?redirect=false` returns JSON URL) |
| `GET` | `/auth/google/callback` | OAuth callback; stores tokens & runs initial sync |
| `GET` | `/auth/status` | View connected calendar, last sync timestamp, and webhook state |
| `POST` | `/events` | Create a normal or recurring event (supports `Idempotency-Key` header) |
| `GET` | `/events` | List events (`limit`, `offset`, `start_after`, `end_before`, `search`) |
| `GET` | `/events/{id}` | Retrieve a single event by local UUID |
| `PATCH` | `/events/{id}` | Update an event or recurring series (`If-Match` conflict detection) |
| `DELETE` | `/events/{id}` | Delete an event or entire recurring series (`If-Match` conflict detection) |
| `POST` | `/webhooks/google-calendar` | Optional Google Calendar push notification receiver |

### Example: Create a Recurring Event

```bash
curl -X POST http://localhost:8000/events \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: weekly-standup-001" \
  -d '{
    "title": "Team Standup",
    "description": "Weekly sync",
    "start_time": "2026-12-10T10:00:00+05:30",
    "end_time": "2026-12-10T10:30:00+05:30",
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

---

## Running Tests

Tests run against a real PostgreSQL test database (`gcal_sync_test`) with Google API HTTP calls mocked via `respx`.

```bash
# Ensure PostgreSQL is running (Docker Compose creates gcal_sync_test automatically)
docker compose up -d db

# Run the test suite
pytest -v
```

---

## Known Limitations & Assumptions

- **Single-worker process model:** The background `syncToken` poller runs inside FastAPI's `lifespan` with an in-process `asyncio.Lock`. For multi-worker horizontal scaling in production, the poller should be moved to a dedicated worker process or coordinated with a PostgreSQL advisory lock (`pg_advisory_lock`).
- **Master recurring series scope:** Updates and deletes apply to the entire recurring event series (master event). Individual-occurrence overrides (`recurringEventId` items created in Google Calendar) are intentionally skipped during sync so master records remain clean, while `EXDATE`/`RDATE` entries on the master `recurrence` array are preserved across partial API edits.
- **Single active Google Calendar connection per API write:** While the `calendar_connections` schema supports multiple connections, `/events` currently targets the most recently connected calendar without requiring a user authentication/multi-tenancy layer.
- **OAuth token storage:** OAuth tokens are stored in PostgreSQL and credentials are loaded from environment variables. In a production multi-tenant deployment, tokens at rest should be encrypted with envelope encryption (e.g., KMS / Fernet).
- **Webhooks require HTTPS:** Google Calendar `events.watch` only accepts publicly reachable HTTPS endpoints. Leave `WEBHOOK_BASE_URL` empty for local development to rely purely on 30-second `syncToken` polling.
