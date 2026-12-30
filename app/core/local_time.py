"""Sri Lanka local time (Asia/Colombo, a fixed UTC+5:30 with no daylight saving)."""
from datetime import date, datetime, timedelta, timezone

SRI_LANKA_TZ = timezone(timedelta(hours=5, minutes=30))


def sri_lanka_date(moment: datetime) -> date:
    """Calendar date in Sri Lanka. Naive datetimes are read as UTC, as they are stored."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(SRI_LANKA_TZ).date()


def sri_lanka_today() -> date:
    return sri_lanka_date(datetime.now(timezone.utc))
