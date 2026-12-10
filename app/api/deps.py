from fastapi import Request

from app.services.event_service import EventService
from app.services.google_oauth import GoogleOAuthService
from app.services.sync_service import SyncService


def get_oauth_service(request: Request) -> GoogleOAuthService:
    return request.app.state.oauth_service


def get_event_service(request: Request) -> EventService:
    return request.app.state.event_service


def get_sync_service(request: Request) -> SyncService:
    return request.app.state.sync_service
