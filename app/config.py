from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5433/gcal_sync"

    # Google OAuth 2.0
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/auth/google/callback"
    google_calendar_id: str = "primary"

    # Sync configuration
    sync_poll_interval_seconds: int = 30
    sync_enabled: bool = True

    # Optional push notification webhook base URL (must be public HTTPS)
    webhook_base_url: str | None = None

    # HTTP / Retry settings
    google_api_timeout_seconds: float = 15.0
    google_api_max_retries: int = 3

    # Logging
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
