from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.schemas.event import RecurrenceConfig
from app.services.recurrence import (
    build_google_recurrence,
    build_rrule,
    parse_google_recurrence,
)


def test_build_and_parse_daily_with_count():
    cfg = RecurrenceConfig(frequency="DAILY", interval=2, count=5)
    rrule = build_rrule(cfg)
    assert rrule == "RRULE:FREQ=DAILY;INTERVAL=2;COUNT=5"

    parsed = parse_google_recurrence([rrule])
    assert parsed is not None
    assert parsed["frequency"] == "DAILY"
    assert parsed["interval"] == 2
    assert parsed["count"] == 5
    assert parsed["until"] is None


def test_build_and_parse_weekly_with_by_day_and_until():
    until = datetime(2026, 12, 31, 18, 0, 0, tzinfo=UTC)
    cfg = RecurrenceConfig(
        frequency="WEEKLY",
        interval=1,
        by_day=["MO", "WE", "FR"],
        until=until,
    )
    rrule = build_rrule(cfg)
    assert rrule == "RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;UNTIL=20261231T180000Z"

    parsed = parse_google_recurrence([rrule])
    assert parsed is not None
    assert parsed["frequency"] == "WEEKLY"
    assert parsed["by_day"] == ["MO", "WE", "FR"]
    assert parsed["until"] == "2026-12-31T18:00:00Z"


def test_recurrence_rejects_both_until_and_count():
    with pytest.raises(ValidationError):
        RecurrenceConfig(
            frequency="MONTHLY",
            count=3,
            until=datetime(2026, 12, 31, 0, 0, 0, tzinfo=UTC),
        )


def test_preserve_exdate_when_rebuilding_recurrence():
    existing_raw = [
        "RRULE:FREQ=WEEKLY;INTERVAL=1",
        "EXDATE;TZID=Asia/Kolkata:20261216T100000",
    ]
    new_cfg = RecurrenceConfig(frequency="WEEKLY", interval=2, count=10)
    rebuilt = build_google_recurrence(new_cfg, existing_raw=existing_raw, preserve_non_rrule=True)
    assert rebuilt == [
        "RRULE:FREQ=WEEKLY;INTERVAL=2;COUNT=10",
        "EXDATE;TZID=Asia/Kolkata:20261216T100000",
    ]


def test_parse_google_recurrence_ignores_unsupported_yearly_gracefully():
    assert parse_google_recurrence(["RRULE:FREQ=YEARLY;INTERVAL=1"]) is None


def test_parse_google_recurrence_handles_out_of_range_count_gracefully():
    assert parse_google_recurrence(["RRULE:FREQ=DAILY;COUNT=1200"]) is None
    assert parse_google_recurrence(["RRULE:FREQ=DAILY;INTERVAL=500"]) is None
