"""Calendar rules shared by schedule calculation and class synchronization."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any


def format_date_spans(iso_dates: list[str]) -> str:
    """Group only truly consecutive ISO dates into start..end ranges and join disjoint spans with ', '."""
    parsed: list[date] = []
    for raw in sorted(set(iso_dates or [])):
        try:
            parsed.append(date.fromisoformat(str(raw).strip()))
        except ValueError:
            continue
    if not parsed:
        return ""
    spans: list[str] = []
    start = end = parsed[0]
    for cur in parsed[1:]:
        if (cur - end).days == 1:
            end = cur
        else:
            spans.append(f"{start.isoformat()}..{end.isoformat()}" if start != end else start.isoformat())
            start = end = cur
    spans.append(f"{start.isoformat()}..{end.isoformat()}" if start != end else start.isoformat())
    return ", ".join(spans)


def calibration_cycle_length(
    school: Mapping[str, Any] | None,
    grid: Mapping[str, Any],
    template: dict[str, Any] | None = None,
) -> int:
    """Official cycle lengths take priority. Placeholder directory schools defer to the timetable template."""
    school = school or {}
    cfg = school.get("offline_config") or {}
    if school.get("calendar_mode") == "weekly":
        return 5
    if school.get("calendar_mode") == "odd_even" or cfg.get("anchor_week"):
        return 10
    is_placeholder = bool(
        cfg.get("cycle_length_placeholder")
        or cfg.get("directory_source") in ("ics_events", "web_calendar", "ics_events_only", "web_calendar_only")
    )
    length = int(school.get("cycle_length") or cfg.get("cycle_length") or 0)
    if not length or is_placeholder:
        last_day = max((int(k) for k in grid if str(k).isdecimal()), default=0)
        tpl_len = int((template or {}).get("cycle_length") or 0)
        inferred = max(tpl_len, last_day)
        length = inferred if inferred >= 2 else (length or 6)
    return max(2, min(14, length))
