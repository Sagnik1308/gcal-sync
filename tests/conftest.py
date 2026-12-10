import os
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
import respx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from app.db.base import Base
from app.db.models import CalendarConnection
from app.db.session import get_db
from app.main import create_app
from app.services.google_calendar import GoogleCalendarClient
from app.services.google_oauth import GoogleOAuthService
from app.services.sync_service import SyncService

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5433/gcal_sync_test",
)


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        database_url=TEST_DATABASE_URL,
        google_client_id="test-client-id",
        google_client_secret="test-client-secret",
        google_redirect_uri="http://localhost:8000/auth/google/callback",
        google_calendar_id="primary",
        sync_enabled=False,
        google_api_max_retries=1,
    )


@pytest_asyncio.fixture
async def db_engine():
    engine = create_async_engine(TEST_DATABASE_URL, echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest_asyncio.fixture
async def session_factory(db_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=db_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture
async def db_session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncSession, None]:
    async with session_factory() as session:
        yield session
        await session.rollback()
    async with session_factory() as cleanup:
        await cleanup.execute(text("TRUNCATE TABLE events, calendar_connections CASCADE"))
        await cleanup.commit()


@pytest_asyncio.fixture
async def connection(db_session: AsyncSession) -> CalendarConnection:
    conn = CalendarConnection(
        google_email="tester@example.com",
        calendar_id="primary",
        access_token="valid-access-token",
        refresh_token="valid-refresh-token",
        token_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    db_session.add(conn)
    await db_session.commit()
    await db_session.refresh(conn)
    return conn


@pytest.fixture
def mocked_google():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest_asyncio.fixture
async def sync_service(
    test_settings: Settings,
    mocked_google: respx.MockRouter,
) -> AsyncGenerator[SyncService, None]:
    async with httpx.AsyncClient() as http_client:
        oauth = GoogleOAuthService(test_settings, http_client)
        gcal = GoogleCalendarClient(http_client, max_retries=1)
        yield SyncService(test_settings, oauth, gcal)


@pytest_asyncio.fixture
async def api_client(
    test_settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    mocked_google: respx.MockRouter,
) -> AsyncGenerator[httpx.AsyncClient, None]:
    async with httpx.AsyncClient() as google_http:
        test_app = create_app(settings=test_settings, http_client=google_http)

        async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
            async with session_factory() as session:
                yield session

        test_app.dependency_overrides[get_db] = override_get_db

        async with test_app.router.lifespan_context(test_app):
            transport = httpx.ASGITransport(app=test_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield client
