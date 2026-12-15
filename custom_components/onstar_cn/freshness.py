"""Vehicle snapshot time is independent of the last successful HA poll."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

STALE_AFTER = timedelta(hours=24)


def snapshot_time(data: dict | None) -> datetime | None:
    raw = ((data or {}).get("_meta") or {}).get("updated")
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.removesuffix("Z") + ("+00:00" if raw.endswith("Z") else ""))
        if dt.tzinfo is None:
            return None
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def is_stale(data: dict | None, now: datetime | None = None) -> bool | None:
    stamp = snapshot_time(data)
    if stamp is None:
        return None
    age = (now or datetime.now(timezone.utc)) - stamp
    if age < -timedelta(minutes=5):
        return None
    return age >= STALE_AFTER
