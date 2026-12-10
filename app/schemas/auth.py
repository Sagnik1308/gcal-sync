import uuid
from datetime import datetime

from pydantic import BaseModel


class AuthStatusResponse(BaseModel):
    connected: bool
    connection_id: uuid.UUID | None = None
    google_email: str | None = None
    calendar_id: str | None = None
    last_synced_at: datetime | None = None
    webhook_active: bool = False
    watch_expires_at: datetime | None = None


class AuthCallbackResponse(BaseModel):
    message: str
    connection_id: uuid.UUID
    google_email: str | None
    calendar_id: str
