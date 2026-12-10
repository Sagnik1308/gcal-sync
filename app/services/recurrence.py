from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from app.schemas.event import RecurrenceConfig

SUPPORTED_FREQUENCIES = {"DAILY", "WEEKLY", "MONTHLY"}
VALID_WEEKDAYS = {"MO", "TU", "WE", "TH", "FR", "SA", "SU"}


def build_rrule(config: RecurrenceConfig) -> str:
    """Convert a validated RecurrenceConfig into an RFC 5545 RRULE string for Google Calendar."""
    parts = [f"FREQ={config.frequency}"]

    if config.interval > 1:
        parts.append(f"INTERVAL={config.interval}")

    if config.by_day:
        parts.append(f"BYDAY={','.join(config.by_day)}")

    if config.count is not None:
        parts.append(f"COUNT={config.count}")
    elif config.until is not None:
        until_utc = config.until.astimezone(UTC)
        parts.append(f"UNTIL={until_utc.strftime('%Y%m%dT%H%M%SZ')}")

    return f"RRULE:{';'.join(parts)}"


def build_google_recurrence(
    config: RecurrenceConfig | None,
    existing_raw: list[str] | None = None,
    *,
    preserve_non_rrule: bool = False,
) -> list[str]:
    """Build Google's `recurrence` array.

    If `config` is None, returns an empty list (which clears recurrence in Google Calendar).
    Optionally preserves EXDATE/RDATE entries from `existing_raw`.
    """
    if config is None:
        return []

    rules = [build_rrule(config)]
    if preserve_non_rrule and existing_raw:
        non_rrule = [line for line in existing_raw if not line.upper().startswith("RRULE:")]
        rules.extend(non_rrule)
    return rules


def parse_google_recurrence(raw_recurrence: list[str] | None) -> dict[str, Any] | None:
    """Parse the RRULE entry from Google Calendar's `recurrence` array into a RecurrenceConfig dict.

    Returns None if there is no RRULE or if it uses a frequency outside DAILY/WEEKLY/MONTHLY
    (while raw_recurrence is still stored verbatim on the Event row).
    """
    if not raw_recurrence:
        return None

    rrule_line = next(
        (line for line in raw_recurrence if line.upper().startswith("RRULE:")),
        None,
    )
    if not rrule_line:
        return None

    body = rrule_line.split(":", 1)[1].strip()
    pairs: dict[str, str] = {}
    for token in body.split(";"):
        if "=" in token:
            key, val = token.split("=", 1)
            pairs[key.upper().strip()] = val.strip()

    freq = pairs.get("FREQ", "").upper()
    if freq not in SUPPORTED_FREQUENCIES:
        return None

    interval = 1
    if "INTERVAL" in pairs:
        try:
            interval = max(1, int(pairs["INTERVAL"]))
        except ValueError:
            interval = 1

    count: int | None = None
    if "COUNT" in pairs:
        try:
            count = int(pairs["COUNT"])
        except ValueError:
            count = None

    until: datetime | None = None
    if "UNTIL" in pairs and count is None:
        until = _parse_rrule_until(pairs["UNTIL"])

    by_day: list[str] | None = None
    if "BYDAY" in pairs:
        days = [d.strip().upper() for d in pairs["BYDAY"].split(",") if d.strip().upper() in VALID_WEEKDAYS]
        if days:
            by_day = days

    try:
        config = RecurrenceConfig(
            frequency=freq,  # type: ignore[arg-type]
            interval=interval,
            count=count,
            until=until,
            by_day=by_day,  # type: ignore[arg-type]
        )
    except ValidationError:
        # Preserve raw_recurrence on the Event row without blocking sync on rules
        # that exceed local API input bounds (e.g. COUNT > 1000 created in Google Calendar).
        return None
    return config.model_dump(mode="json")


def _parse_rrule_until(raw_until: str) -> datetime | None:
    raw = raw_until.strip()
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y%m%dT%H%M%S", "%Y%m%d"):
        try:
            parsed = datetime.strptime(raw, fmt)
            return parsed.replace(tzinfo=UTC)
        except ValueError:
            continue
    return None
