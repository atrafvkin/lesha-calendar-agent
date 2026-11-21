"""User-facing offsets; IANA identifiers remain in stored calendar rules."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfoNotFoundError

from app.event_rules import NeedsField, local_instant, zone


def timezone_label(name, reference=None):
    try:
        tz = zone(name)
        at = datetime.fromisoformat(reference) if isinstance(reference, str) else reference
        at = at or datetime.now(UTC)
        if at.tzinfo is None:
            at = local_instant(at.date().isoformat(), at.strftime("%H:%M"), tz)
        minutes = int(at.astimezone(tz).utcoffset().total_seconds() // 60)
    except (ValueError, TypeError, ZoneInfoNotFoundError, NeedsField):
        return None
    hours, remainder = divmod(abs(minutes), 60)
    suffix = f":{remainder:02d}" if remainder else ""
    return f"(utc{'+' if minutes >= 0 else '-'}{hours}{suffix})"
