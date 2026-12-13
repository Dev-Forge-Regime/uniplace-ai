from datetime import date, datetime
from zoneinfo import ZoneInfo


SEOUL = ZoneInfo("Asia/Seoul")


def seoul_today() -> date:
    return datetime.now(SEOUL).date()


def parse_seoul_datetime(value) -> datetime | None:
    if not isinstance(value, str) or len(value) <= 10 or value[10] not in ("T", " "):
        return None
    # Python 3.10 expects an explicit UTC offset where Java Instant writes a trailing Z.
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=SEOUL)
        return parsed.astimezone(SEOUL)
    except (ValueError, OverflowError):
        return None
