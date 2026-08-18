from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re


RECENT_WINDOW_HOURS = 24
CN_TZ = timezone(timedelta(hours=8))
DATE_ONLY_RE = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}$")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_datetime(value: str | None, *, default_tz=CN_TZ) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=default_tz)
    return parsed.astimezone(timezone.utc)


def recent_cutoff(*, now: datetime | None = None, hours: int = RECENT_WINDOW_HOURS) -> datetime:
    current = (now or now_utc()).astimezone(timezone.utc)
    return current - timedelta(hours=hours)


def is_recent_datetime(value: str | None, *, now: datetime | None = None, hours: int = RECENT_WINDOW_HOURS) -> bool:
    parsed = parse_datetime(value)
    if not parsed:
        return False
    current = (now or now_utc()).astimezone(timezone.utc)
    return recent_cutoff(now=current, hours=hours) <= parsed <= current


def is_date_only_timestamp(value: str | None) -> bool:
    if not value:
        return False
    text = value.strip()
    if not text:
        return False
    if DATE_ONLY_RE.fullmatch(text):
        return True
    parsed = parse_datetime(text)
    if not parsed:
        return False
    local = parsed.astimezone(CN_TZ)
    return local.hour == 0 and local.minute == 0 and local.second == 0 and local.microsecond == 0


def is_recent_window_match(
    value: str | None,
    *,
    since_dt: datetime | None = None,
    date_only: bool = False,
    now: datetime | None = None,
    hours: int = RECENT_WINDOW_HOURS,
) -> bool:
    parsed = parse_datetime(value)
    if not parsed:
        return False
    current = (now or now_utc()).astimezone(timezone.utc)
    if not date_only:
        cutoff = since_dt.astimezone(timezone.utc) if since_dt else recent_cutoff(now=current, hours=hours)
        return cutoff <= parsed <= current

    current_date = current.astimezone(CN_TZ).date()
    earliest_date = current_date - timedelta(days=1)
    if since_dt:
        requested_date = since_dt.astimezone(CN_TZ).date()
        if requested_date > earliest_date:
            earliest_date = requested_date
    value_date = parsed.astimezone(CN_TZ).date()
    return earliest_date <= value_date <= current_date


def effective_since(value: str | None, *, now: datetime | None = None, hours: int = RECENT_WINDOW_HOURS) -> datetime:
    cutoff = recent_cutoff(now=now, hours=hours)
    requested = parse_datetime(value)
    if requested and requested > cutoff:
        return requested
    return cutoff


def format_for_log(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()
