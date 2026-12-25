from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc


def utc_now() -> datetime:
    """Return timezone-aware current UTC datetime."""
    return datetime.now(UTC)


def ensure_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_ist(dt: datetime) -> datetime:
    """Convert a datetime to IST (Asia/Kolkata)."""
    return ensure_utc(dt).astimezone(IST)


def ist_today(reference_utc: datetime | None = None) -> date:
    """Return the current calendar date in IST."""
    ref = utc_now() if reference_utc is None else ensure_utc(reference_utc)
    return ref.astimezone(IST).date()


def is_sunday(d: date) -> bool:
    """Return True if the date falls on a Sunday (weekday == 6)."""
    return d.weekday() == 6


def validate_reattempt_date_ist(
    target_date: date,
    reference_utc: datetime | None = None,
    max_days_ahead: int = 3,
) -> tuple[bool, str | None]:
    """Validate a re-attempt date against Dellivery's IST scheduling rules.

    Rules:
    - Date must be between today (IST) and today + max_days_ahead (default 3) inclusive.
    - Sundays are not allowed.
    """
    today_ist = ist_today(reference_utc)
    max_date = today_ist + timedelta(days=max_days_ahead)

    if target_date < today_ist:
        return False, f"Date {target_date.isoformat()} is in the past (IST today is {today_ist.isoformat()})."
    if target_date > max_date:
        return False, (
            f"Date {target_date.isoformat()} exceeds the {max_days_ahead}-day IST window "
            f"(latest allowed: {max_date.isoformat()})."
        )
    if is_sunday(target_date):
        return False, f"Date {target_date.isoformat()} is a Sunday; re-attempts are not scheduled on Sundays."
    return True, None
