"""Parse individual and class calibration forms without Discord or storage."""
from __future__ import annotations

import re
from typing import Any

from calendar_rules import expand_date_ranges, normalize_week_parity, parse_date_ranges_text
from domain_errors import ErrorCode, InputError
from school_days import parse_flexible_date


def _anchor_slot(value: str, limit: int, odd_even: bool) -> tuple[int, str]:
    if odd_even:
        if value.isdecimal() and 3 <= int(value) <= 10:
            slot = int(value)
            return slot, "A" if slot <= 5 else "B"
        week = normalize_week_parity(value)
        return (1 if week == "A" else 6), week
    match = re.fullmatch(r"(?:cycle\s*day|day|d|第)?\s*(\d{1,2})\s*[日天]?", value, re.I)
    if not match:
        raise InputError(ErrorCode.DAY_FORMAT, f"請填 1 到 {limit} 之間的數字或 `Day X`（例如 `3` 或 `Day 3`）。", limit=limit)
    day = int(match.group(1))
    if not 1 <= day <= limit:
        raise InputError(ErrorCode.DAY_LIMIT, f"Day 必須介於 1 到 {limit} 之間。", limit=limit)
    return day, ""


def parse_calibration(
    *, mode: str, cycle_len: int, has_anchor_week: bool, actual: str,
    anchor: str, suspended: str, for_class: bool = False,
) -> dict[str, Any] | None:
    """Only the class form supports clearing or an unanchored cycle suspension."""
    value = actual.strip()
    weekly = mode == "weekly"
    dates = expand_date_ranges(parse_date_ranges_text(suspended, strict=True))
    if len(dates) > 366:
        raise InputError(ErrorCode.SUSPENSION_LIMIT, "停課日期總數不可超過 366 天。")
    if weekly or (for_class and not value):
        if not dates:
            if for_class:
                return None
            raise InputError(ErrorCode.SUSPENSION_REQUIRED, "請填寫至少一個停課日期（例如 2026-09-02）。")
        note = "weekly_suspension" if weekly else "suspension"
        return {
            "anchor_date": "", "anchor_day": None, "cycle_length": 5 if weekly else cycle_len,
            "suspended_dates": dates, "note": ("class_" if for_class else "") + note,
        }
    try:
        effective = parse_flexible_date(anchor.strip()).isoformat()
    except ValueError as exc:
        raise InputError(ErrorCode.DATE_FORMAT, "校準生效日無效，請填 YYYY-MM-DD。") from exc
    if effective in dates:
        raise InputError(
            ErrorCode.ANCHOR_CLOSED, f"校準生效日 {effective} 不能同時列為停課日哦（請將校準生效日設為復課當天）！",
            date=effective,
        )
    day, week = _anchor_slot(value, cycle_len, mode == "odd_even" or has_anchor_week)
    result: dict[str, Any] = {
        "anchor_date": effective, "anchor_day": day, "cycle_length": cycle_len, "suspended_dates": dates,
        "note": "class_calibration" if for_class else "manual_calibration",
    }
    if week:
        result["anchor_week"] = week
    return result
