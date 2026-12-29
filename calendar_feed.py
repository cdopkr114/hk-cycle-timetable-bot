"""Reject truncated calendar data before using any parsed events."""
from __future__ import annotations

from ics_utils import parse_ics_events


def _parse_complete_calendar(
    body: str, *, incomplete_rules: list[str] | None = None
) -> list[dict[str, str]]:
    upper = body.upper()
    if ("BEGIN:VCALENDAR" not in upper[:2000] or "END:VCALENDAR" not in upper
            or upper.count("BEGIN:VEVENT") != upper.count("END:VEVENT")):
        raise ValueError("目標連結未回傳完整的 iCalendar (.ics) 資料")
    return parse_ics_events(body, incomplete_rules=incomplete_rules)
