"""Local scheduling policy. Never send a command from a timer without opt-in."""
from __future__ import annotations

from datetime import datetime

from .freshness import snapshot_time

LAST_ATTEMPT = "last_diagnostics_attempt"
LAST_DAY = "last_scheduled_day"
DEFAULTS = {
    "daily_enabled": False,
    "daily_time": "08:00",
    "age_enabled": False,
    "age_hours": 24,
    "min_hours": 12,
}


def due(options, history, data, now: datetime) -> str | None:
    """Use HA local time for scheduling and elapsed seconds for cooldown."""
    daily = options.get("daily_enabled") is True
    age = options.get("age_enabled") is True
    if not (daily or age):
        return None
    last = history.get(LAST_ATTEMPT, 0)
    minimum = options.get("min_hours", DEFAULTS["min_hours"])
    threshold = options.get("age_hours", DEFAULTS["age_hours"])
    if not (type(minimum) is int and 1 <= minimum <= 168
            and type(threshold) is int and 1 <= threshold <= 720):
        return None
    stamp = snapshot_time(data)
    current = now.timestamp()
    if current - last < minimum * 3600:
        return None
    if stamp and current - stamp.timestamp() < minimum * 3600:
        return None
    if (daily and now.strftime("%H:%M") == options.get("daily_time", "08:00")
            and history.get(LAST_DAY) != now.date().isoformat()):
        return "daily"
    if age and stamp and current - stamp.timestamp() >= threshold * 3600:
        return "age"
    return None
