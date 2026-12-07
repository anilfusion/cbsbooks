"""Time zone helpers.

Every timestamp is stored in UTC. Each user has their own time zone (set by an admin when the
account is created). Times are shown in the viewer's zone, times typed into a form are read in
the typist's zone, and "today" means today in that zone.
"""

from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo, available_timezones

DEFAULT_TIMEZONE = "UTC"
DATETIME_FORMAT = "%Y-%m-%d %H:%M"
AUDIT_FORMAT = "%Y-%m-%d %H:%M:%S"
_EXCLUDED_PREFIXES = ("Etc/", "SystemV/", "US/", "Canada/", "Brazil/", "Chile/", "Mexico/")


@lru_cache(maxsize=1)
def timezone_names() -> tuple[str, ...]:
    names = {n for n in available_timezones()
             if "/" in n and not n.startswith(_EXCLUDED_PREFIXES)}
    names.add("UTC")
    return tuple(sorted(names))


def timezone_options() -> list[tuple[str, str]]:
    return [(name, name) for name in timezone_names()]


def validate_timezone(name: str | None) -> str:
    value = (name or "").strip()
    if value not in timezone_names():
        raise ValueError("Choose a time zone from the list")
    return value


def zone(name: str | None) -> ZoneInfo:
    return ZoneInfo(name or DEFAULT_TIMEZONE)


def _aware(value: datetime) -> datetime:
    # Stored values come back timezone-aware; anything naive is treated as UTC.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def as_local(value: datetime | None, tz_name: str | None) -> datetime | None:
    if value is None:
        return None
    return _aware(value).astimezone(zone(tz_name))


def format_local(value: datetime | date | None, tz_name: str | None,
                 fmt: str = DATETIME_FORMAT) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return _aware(value).astimezone(zone(tz_name)).strftime(fmt)
    return value.strftime(fmt)


def from_local_input(raw: str, tz_name: str | None) -> datetime:
    """Read a form value such as 2026-12-06T18:30 as a time in the given zone; return UTC."""
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone(tz_name))
    return parsed.astimezone(UTC)


def today_in(tz_name: str | None) -> date:
    return datetime.now(zone(tz_name)).date()


def start_of_day_utc(day: date, tz_name: str | None) -> datetime:
    """The first instant of a calendar day in the given zone, expressed in UTC."""
    return datetime.combine(day, time.min, tzinfo=zone(tz_name)).astimezone(UTC)


def day_range_utc(start: date, end: date, tz_name: str | None) -> tuple[datetime, datetime]:
    """Half-open UTC range covering the calendar days start..end inclusive in the zone."""
    return (start_of_day_utc(start, tz_name),
            start_of_day_utc(end + timedelta(days=1), tz_name))
