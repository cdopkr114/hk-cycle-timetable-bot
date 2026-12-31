"""Calendar parsing and calibration rules shared by UI, imports and calculation."""
from __future__ import annotations

from domain_errors import ErrorCode, InputError

import re
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any
from school_days import _safe_parse_date, parse_flexible_date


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


def normalize_week_parity(raw: str) -> str:
    """Normalize odd/even week labels such as 'A', 'Week A', 'A週', 'Odd Week', '單周', 'Even' into 'A' or 'B'."""
    tok = re.sub(r"[\s_\-]+", "", (raw or "").strip().upper())
    tok = re.sub(r"^(?:WEEK|WK|周|週)|(?:WEEK|WK|周|週)$", "", tok)
    if tok in {"A", "1", "ODD", "單", "單周", "單週", "单", "单周"}:
        return "A"
    if tok in {"B", "2", "EVEN", "雙", "雙周", "雙週", "双", "双周"}:
        return "B"
    raise InputError(ErrorCode.WEEK, f"無法識別單雙周標記：{raw!r}（請填 Week A / Week B 或 單周 / 雙周）")


def parse_date_ranges_text(
    raw_text: str,
    default_label: str = "學校假期",
    *,
    strict: bool = False,
) -> list[dict[str, str]]:
    """
    Parse user-entered date or range strings, e.g.:
      '2026-12-21..2027-01-01 聖誕假期, 2027-2-2 學校旅行日'
    into [{'start': 'YYYY-MM-DD', 'end': 'YYYY-MM-DD', 'label': '...'}].
    When *strict* is True, raises ValueError on any unparseable non-empty token.
    """
    text = (raw_text or "").strip()
    if not text:
        return []
    items: list[dict[str, str]] = []
    # Split on newlines, or punctuation followed by another date token (including short MM-DD so strict mode catches missing years!)
    tokens = [
        t.strip()
        for t in re.split(r"\n+|(?:[,，、;；]+(?=\s*\d{1,4}[-/.年]))", text)
        if t.strip()
    ]
    _DATE_ATOM = r"\d{4}[-/.年]\d{1,2}[-/.月](?:\d{1,2}日|\d{1,2}(?!日))"
    for tok in tokens:
        m = re.match(
            rf"^({_DATE_ATOM})\s*(?:\.\.|~|～|至|到|to|[-–—])\s*({_DATE_ATOM})(?:\s+(.*)|(?=[^\d\s./\-–—~～至到])(.*))?$",
            tok,
            re.I,
        )
        if m:
            try:
                d1 = parse_flexible_date(m.group(1))
                d2 = parse_flexible_date(m.group(2))
            except ValueError as err:
                if strict:
                    raise InputError(ErrorCode.DATE_FORMAT, f"{str(err)[:120]}") from err
                continue
            if d2 < d1:
                d1, d2 = d2, d1
            if (d2 - d1).days > 180:
                if strict:
                    raise InputError(ErrorCode.RANGE_LIMIT, f"日期區間 `{d1}..{d2}` 超過 180 天上限，請檢查年份是否輸入有誤。")
                try:
                    d2 = d1 + timedelta(days=180)
                except OverflowError:
                    d2 = date.max
            lbl = (m.group(3) or m.group(4) or default_label).strip()
            items.append({"start": d1.isoformat(), "end": d2.isoformat(), "label": lbl})
            continue
        m_single = re.match(rf"^({_DATE_ATOM})(?:\s+(.+)|(?=[^\d\s./\-–—~～至到])(.+))?$", tok)
        if m_single:
            try:
                d1 = parse_flexible_date(m_single.group(1))
            except ValueError as err:
                if strict:
                    raise InputError(ErrorCode.DATE_FORMAT, f"{str(err)[:120]}") from err
                continue
            raw_lbl = (m_single.group(2) or m_single.group(3) or "").strip()
            if re.match(r"^(?:\.\.|[-–—~～至到]|to\b)", raw_lbl, re.I):
                if strict:
                    raise InputError(ErrorCode.DATE_RANGE, f"未能識別日期區間：{tok[:80]!r}（區間請用完整年份 YYYY-MM-DD..YYYY-MM-DD）")
                continue
            lbl = raw_lbl or default_label
            items.append({"start": d1.isoformat(), "end": d1.isoformat(), "label": lbl})
            continue
        if strict:
            raise InputError(ErrorCode.DATE_FORMAT, f"未能識別日期格式：{tok[:80]!r}（請填完整年份 YYYY-MM-DD，區間用 .. 連接）")
    return items


def expand_date_ranges(ranges: list[dict[str, str]], max_days_per_range: int = 181) -> list[str]:
    """Expand inclusive date range dicts into sorted deduplicated ISO date strings."""
    dates: set[str] = set()
    for r in ranges:
        cur = parse_flexible_date(r["start"])
        end = parse_flexible_date(r["end"])
        if end < cur:
            cur, end = end, cur
        steps = 0
        while cur <= end and steps < max_days_per_range:
            dates.add(cur.isoformat())
            if cur == date.max:
                break
            cur += timedelta(days=1)
            steps += 1
    return sorted(dates)


def _build_date_lookup(ranges: list[dict[str, str]], *, max_days_per_range: int = 180) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in ranges:
        cur = _safe_parse_date(r.get("start"))
        end = _safe_parse_date(r.get("end"))
        if cur is None or end is None:
            continue
        if end < cur:
            cur, end = end, cur
        lbl = str(r.get("label") or "").strip()
        steps = 0
        while cur <= end and steps <= max_days_per_range:
            iso_c = cur.isoformat()
            out.setdefault(iso_c, [])
            if lbl and lbl not in out[iso_c]:
                out[iso_c].append(lbl)
            if cur == date.max:
                break
            cur += timedelta(days=1)
            steps += 1
    return out
