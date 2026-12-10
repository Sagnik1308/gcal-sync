import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db.models import CalendarConnection
from app.services.exceptions import GoogleOAuthError

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/userinfo.email",
]

# Buffer before actual expiry so we refresh proactively before a request fails with 401.
TOKEN_REFRESH_BUFFER_SECONDS = 60


class GoogleOAuthService:
    def __init__(self, settings: Settings, http_client: httpx.AsyncClient) -> None:
        self._settings = settings
        self._http = http_client
        self._refresh_lock = asyncio.Lock()

    def build_authorization_url(self, state: str) -> str:
        if not self._settings.google_client_id or not self._settings.google_client_secret:
            raise GoogleOAuthError(
                "GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET must be configured in .env"
            )
        params = {
            "client_id": self._settings.google_client_id,
            "redirect_uri": self._settings.google_redirect_uri,
            "response_type": "code",
            "scope": " ".join(GOOGLE_SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"

    async def exchange_code(self, code: str) -> dict[str, Any]:
        payload = {
            "code": code,
            "client_id": self._settings.google_client_id,
            "client_secret": self._settings.google_client_secret,
            "redirect_uri": self._settings.google_redirect_uri,
            "grant_type": "authorization_code",
        }
        try:
            response = await self._http.post(GOOGLE_TOKEN_URL, data=payload)
        except httpx.HTTPError as exc:
            logger.error("OAuth code exchange network error: %s", exc)
            raise GoogleOAuthError("Failed to contact Google OAuth server") from exc

        if response.status_code != 200:
            logger.error("OAuth code exchange failed (%s): %s", response.status_code, response.text)
            raise GoogleOAuthError(f"Google OAuth token exchange failed: {response.text}")

        data = response.json()
        if "access_token" not in data:
            raise GoogleOAuthError("Google OAuth response missing access_token")

        expires_in = int(data.get("expires_in", 3600))
        token_expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)

        email = await self._fetch_user_email(data["access_token"])
        return {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token"),
            "token_expires_at": token_expires_at,
            "google_email": email,
        }

    async def _fetch_user_email(self, access_token: str) -> str | None:
        try:
            response = await self._http.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if response.status_code == 200:
                return response.json().get("email")
        except httpx.HTTPError as exc:
            logger.warning("Could not fetch Google userinfo email: %s", exc)
        return None

    async def ensure_valid_access_token(
        self,
        db: AsyncSession,
        connection: CalendarConnection,
    ) -> str:
        """Return a valid access token, refreshing and persisting it if near expiry."""
        if not self._is_expiring(connection.token_expires_at):
            return connection.access_token

        async with self._refresh_lock:
            # Re-check after acquiring lock in case another coroutine already refreshed it.
            await db.refresh(connection)
            if not self._is_expiring(connection.token_expires_at):
                return connection.access_token

            logger.info("Refreshing expired Google OAuth access token for connection %s", connection.id)
            payload = {
                "client_id": self._settings.google_client_id,
                "client_secret": self._settings.google_client_secret,
                "refresh_token": connection.refresh_token,
                "grant_type": "refresh_token",
            }
            try:
                response = await self._http.post(GOOGLE_TOKEN_URL, data=payload)
            except httpx.HTTPError as exc:
                logger.error("OAuth token refresh network error: %s", exc)
                raise GoogleOAuthError("Failed to contact Google OAuth token endpoint") from exc

            if response.status_code != 200:
                logger.error("OAuth token refresh failed (%s): %s", response.status_code, response.text)
                raise GoogleOAuthError(
                    "Google OAuth token refresh failed; please re-authenticate via /auth/google/login"
                )

            data = response.json()
            expires_in = int(data.get("expires_in", 3600))
            connection.access_token = data["access_token"]
            connection.token_expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)
            if data.get("refresh_token"):
                connection.refresh_token = data["refresh_token"]

            await db.commit()
            await db.refresh(connection)
            return connection.access_token

    @staticmethod
    def _is_expiring(token_expires_at: datetime) -> bool:
        expires = token_expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        return expires <= datetime.now(UTC) + timedelta(seconds=TOKEN_REFRESH_BUFFER_SECONDS)
