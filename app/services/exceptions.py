class AppError(Exception):
    """Base application exception."""


class CalendarNotConnectedError(AppError):
    """Raised when no Google Calendar OAuth connection has been configured yet."""


class EventNotFoundError(AppError):
    """Raised when an event is not found in the local database."""


class EventConflictError(AppError):
    """Raised when an optimistic concurrency check (ETag / If-Match) fails."""


class GooglePreconditionFailedError(AppError):
    """Internal exception raised when Google Calendar returns HTTP 412."""


class GoogleEventAlreadyExistsError(AppError):
    """Internal exception raised when Google Calendar returns HTTP 409 on insert."""


class SyncTokenExpiredError(AppError):
    """Internal exception raised when Google Calendar returns HTTP 410 Gone."""


class GoogleOAuthError(AppError):
    """Raised when OAuth token exchange or refresh fails."""


class GoogleAPIError(AppError):
    """Raised when Google Calendar API returns an unexpected error or is unreachable."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code
