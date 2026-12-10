import uuid
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

RecurrenceFrequency = Literal["DAILY", "WEEKLY", "MONTHLY"]
WeekdayCode = Literal["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def _validate_iana_timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid IANA timezone: {value!r}") from exc
    return value


def _validate_tz_aware(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware (include UTC offset or 'Z')")
    return value


class RecurrenceConfig(BaseModel):
    frequency: RecurrenceFrequency
    interval: int = Field(default=1, ge=1, le=365)
    until: datetime | None = None
    count: int | None = Field(default=None, ge=1, le=1000)
    by_day: list[WeekdayCode] | None = None

    @field_validator("until")
    @classmethod
    def validate_until_tz(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            return _validate_tz_aware(value, "until")
        return value

    @field_validator("by_day")
    @classmethod
    def deduplicate_by_day(cls, value: list[WeekdayCode] | None) -> list[WeekdayCode] | None:
        if value is None:
            return None
        if len(value) == 0:
            return None
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def validate_end_condition(self) -> "RecurrenceConfig":
        if self.until is not None and self.count is not None:
            raise ValueError("Specify either 'until' or 'count', not both (RFC 5545)")
        return self


class EventCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=8000)
    start_time: datetime
    end_time: datetime
    timezone: str = Field(default="UTC", max_length=100)
    location: str | None = Field(default=None, max_length=500)
    recurrence: RecurrenceConfig | None = None

    @field_validator("start_time")
    @classmethod
    def validate_start_tz(cls, value: datetime) -> datetime:
        return _validate_tz_aware(value, "start_time")

    @field_validator("end_time")
    @classmethod
    def validate_end_tz(cls, value: datetime) -> datetime:
        return _validate_tz_aware(value, "end_time")

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        return _validate_iana_timezone(value)

    @model_validator(mode="after")
    def validate_time_range(self) -> "EventCreate":
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be strictly after start_time")
        return self


class EventUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=8000)
    start_time: datetime | None = None
    end_time: datetime | None = None
    timezone: str | None = Field(default=None, max_length=100)
    location: str | None = Field(default=None, max_length=500)
    recurrence: RecurrenceConfig | None = None

    @field_validator("start_time")
    @classmethod
    def validate_start_tz(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            return _validate_tz_aware(value, "start_time")
        return value

    @field_validator("end_time")
    @classmethod
    def validate_end_tz(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            return _validate_tz_aware(value, "end_time")
        return value

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            return _validate_iana_timezone(value)
        return value

    @model_validator(mode="after")
    def validate_time_range(self) -> "EventUpdate":
        if self.start_time is not None and self.end_time is not None:
            if self.end_time <= self.start_time:
                raise ValueError("end_time must be strictly after start_time")
        return self


class EventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    google_event_id: str
    title: str
    description: str | None
    start_time: datetime
    end_time: datetime
    timezone: str
    location: str | None
    is_all_day: bool
    recurrence: RecurrenceConfig | None
    raw_recurrence: list[str] | None
    google_updated_at: datetime | None
    created_at: datetime
    updated_at: datetime


class EventListResponse(BaseModel):
    items: list[EventResponse]
    total: int
    limit: int
    offset: int
