"""Local school time and Windows/IANA timezone names."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


WINDOWS_TZ_MAP: dict[str, str] = {
    "GMT STANDARD TIME": "Europe/London",
    "CHINA STANDARD TIME": "Asia/Hong_Kong",
    "TAIPEI STANDARD TIME": "Asia/Hong_Kong",
    "SINGAPORE STANDARD TIME": "Asia/Hong_Kong",
    "EASTERN STANDARD TIME": "America/New_York",
    "PACIFIC STANDARD TIME": "America/Los_Angeles",
    "CENTRAL STANDARD TIME": "America/Chicago",
    "TOKYO STANDARD TIME": "Asia/Tokyo",
    "SE ASIA STANDARD TIME": "Asia/Bangkok",
    "AUS EASTERN STANDARD TIME": "Australia/Sydney",
}


def _lookup_iana_zoneinfo(raw_name: str) -> ZoneInfo | None:
    """Resolve an IANA timezone name, handling leading-slash TZID prefixes without greedy over-matching."""
    cand = (raw_name or "").strip().strip('"')
    if not cand:
        return None
    if cand.startswith("/"):
        segs = [s for s in cand.split("/") if s]
        for k in (3, 2, 1):
            if len(segs) >= k:
                trial = "/".join(segs[-k:])
                try:
                    return ZoneInfo(trial)
                except (ZoneInfoNotFoundError, ValueError, KeyError):
                    continue
        return None
    try:
        return ZoneInfo(cand)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return None


def get_tz(tz_name: str | None = None) -> timezone | ZoneInfo:
    name = (tz_name or os.getenv("TIMEZONE") or "Asia/Hong_Kong").strip()
    mapped = WINDOWS_TZ_MAP.get(name.upper(), name)
    zi = _lookup_iana_zoneinfo(mapped)
    if zi is not None:
        return zi
    if mapped != name:
        zi = _lookup_iana_zoneinfo(name)
        if zi is not None:
            return zi
    return timezone(timedelta(hours=8), name="HKT")


def get_local_now(tz_name: str | None = None) -> datetime:
    return datetime.now(get_tz(tz_name))


def _to_local_dt(dt: datetime | None) -> datetime:
    if dt is None:
        return get_local_now()
    if dt.tzinfo is not None:
        return dt.astimezone(get_tz())
    return dt
