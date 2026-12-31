"""Request-local school-day calculations. Date bounds are inclusive in source calendars."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from calendar_events import event_for_grade, is_other_grade, student_grade
from hk_holidays import HK_PUBLIC_HOLIDAYS


def parse_flexible_date(raw: str) -> date:
    """Parse YYYY-MM-DD, YYYY/MM/DD, YYYY.MM.DD, YYYY年MM月DD日, or unpadded variants safely."""
    s = (raw or "").strip()
    m = re.fullmatch(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?", s)
    if not m:
        raise ValueError(f"日期格式無效：{raw!r}（請使用 YYYY-MM-DD，例如 2026-09-02）")
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _safe_parse_date(raw: Any) -> date | None:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        return parse_flexible_date(s)
    except ValueError:
        return None


class _SchoolDays:
    """Count teaching days in half-open intervals without iterating over calendar years."""

    def __init__(
        self,
        cfg: dict[str, Any],
        closures: list[tuple[int, int]],
        *,
        extra_school_days: set[int] | None = None,
    ) -> None:
        self.weekdays = set(cfg.get("school_weekdays") or range(5)) & set(range(7))
        self.start = (_safe_parse_date(cfg.get("term_start")) or date.min).toordinal()
        self.end = (_safe_parse_date(cfg.get("term_end")) or date.max).toordinal() + 1
        self.closures: list[tuple[int, int]] = []
        # Holidays, exams and suspensions frequently overlap. Count each date only once.
        for start, end in sorted(closures):
            if self.closures and start <= self.closures[-1][1]:
                last_start, last_end = self.closures[-1]
                self.closures[-1] = (last_start, max(last_end, end))
            else:
                self.closures.append((start, end))
        # Explicit make-up teaching days outside standard weekdays (e.g., Saturday make-up class)
        self.extra_days: tuple[int, ...] = tuple(
            sorted(
                n
                for n in (extra_school_days or set())
                if self.start <= n < self.end
                and (n - 1) % 7 not in self.weekdays
                and not any(left <= n < right for left, right in self.closures)
            )
        )

    def __call__(self, d: date) -> bool:
        n = d.toordinal()
        if not (self.start <= n < self.end):
            return False
        if any(start <= n < end for start, end in self.closures):
            return False
        return d.weekday() in self.weekdays or n in self.extra_days

    def _weekdays_between(self, start: int, end: int) -> int:
        weeks, extra = divmod(max(0, end - start), 7)
        # Ordinal 1 is Monday.
        return weeks * len(self.weekdays) + sum((start - 1 + i) % 7 in self.weekdays for i in range(extra))

    def offset(self, anchor: date, target: date) -> int:
        start, end = sorted((anchor.toordinal(), target.toordinal()))
        start, end = max(self.start, start), min(self.end, end)
        count = self._weekdays_between(start, end)
        for left, right in self.closures:
            if right > start and left < end:
                count -= self._weekdays_between(max(left, start), min(right, end))
        if self.extra_days:
            count += sum(1 for n in self.extra_days if start <= n < end)
        return count if target >= anchor else -count


def _extract_explicit_makeup_ordinals(cycle_days: dict[str, Any] | None) -> set[int]:
    """Collect ordinals for explicit weekend/non-standard make-up cycle days from a calendar map."""
    out: set[int] = set()
    if not isinstance(cycle_days, dict):
        return out
    for raw_d, raw_day in cycle_days.items():
        if raw_day is None or isinstance(raw_day, bool):
            continue
        parsed = _safe_parse_date(raw_d)
        if parsed is not None:
            out.add(parsed.toordinal())
    return out


_Event = tuple[date, date, str, set[str]]
_DayContext = tuple[_SchoolDays, list[str], set[str]]


def _compile_calendar(
    first: date, last: date, offline_cfg: dict[str, Any], calibration: dict[str, Any] | None,
    ics_events: list[dict[str, Any]] | None, extra_school_days: set[int] | None,
    *, grade: int | None = None,
) -> tuple[_SchoolDays, list[_Event]]:
    """Count all closures for anchor offsets, but only keep labels inside the requested window."""
    closures: list[tuple[int, int]] = []
    relevant: list[_Event] = []

    def include(start: date, end: date, label: str, flags: set[str]) -> None:
        if end < start:
            start, end = end, start
        if flags & {"holiday", "exam"}:
            closures.append((start.toordinal(), end.toordinal() + 1))
        if start <= last and end >= first:
            relevant.append((start, end, label, flags))

    for raw in (calibration or {}).get("suspended_dates") or []:
        suspended = _safe_parse_date(raw)
        if suspended:
            include(suspended, suspended, "🌀 颱風／黑雨／特別停課校準日", {"holiday"})

    public = HK_PUBLIC_HOLIDAYS if offline_cfg.get("use_hk_holidays", True) else []
    for ranges, tag in (
        (public, "holiday"),
        (offline_cfg.get("holidays"), "holiday"),
        (offline_cfg.get("exams"), "exam"),
        (offline_cfg.get("compressed"), "compressed"),
        (ics_events, ""),
    ):
        for ev in ranges or []:
            if not isinstance(ev, dict):
                continue
            start = _safe_parse_date(ev.get("start"))
            end = _safe_parse_date(ev.get("end", ev.get("start")))
            if start and end:
                label = str(ev.get("label") or ev.get("summary") or "").strip()
                flags = {tag} if tag else set(ev.get("tags") or [])
                # Calendar JSON mirrors named holiday/exam ranges into both the
                # offline settings and the event cache. Apply the same scope here.
                if tag in ("exam", "holiday") and grade is not None and is_other_grade(label, grade):
                    flags = {"school_event"}
                include(start, end, label, flags)

    return _SchoolDays(offline_cfg, closures, extra_school_days=extra_school_days), relevant


class CalendarWindow:
    """One immutable input calendar per lookup. Never shared across profiles or requests."""

    def __init__(self, cal: dict[str, Any], first: date, last: date, *, class_name: str = "") -> None:
        self.first = first
        self.last = last
        self.grade = student_grade(class_name)
        self.events = [
            event_for_grade(ev, self.grade) for ev in (cal.get("event_ranges") or [])
            if isinstance(ev, dict) and isinstance(ev.get("start"), str) and isinstance(ev.get("end"), str)
        ]
        self.makeup_days = _extract_explicit_makeup_ordinals(cal.get("cycle_days"))
        self._compiled: dict[bool, tuple[_SchoolDays, list[_Event]]] = {}

    def context(
        self, offline_cfg: dict[str, Any], calibration: dict[str, Any] | None, extra_school_days: set[int] | None,
    ) -> tuple[_SchoolDays, list[_Event]]:
        # Crossing a calibration anchor can switch between fixed-week rules and
        # a cycle with explicit Saturday makeups. Keep the two masks independent.
        use_makeups = bool(extra_school_days)
        if use_makeups not in self._compiled:
            self._compiled[use_makeups] = _compile_calendar(
                self.first, self.last, offline_cfg, calibration, self.events, extra_school_days, grade=self.grade,
            )
        return self._compiled[use_makeups]


def _prepare_calendar_context(
    target_date: date, offline_cfg: dict[str, Any], calibration: dict[str, Any] | None = None,
    *, ics_events: list[dict[str, Any]] | None = None, extra_school_days: set[int] | None = None,
    _window: CalendarWindow | None = None,
) -> _DayContext:
    if _window is None:
        days, ranges = _compile_calendar(target_date, target_date, offline_cfg, calibration, ics_events, extra_school_days)
    else:
        days, ranges = _window.context(offline_cfg, calibration, extra_school_days)
    labels: dict[str, None] = {}
    tags: set[str] = set()
    for start, end, label, flags in ranges:
        if start <= target_date <= end:
            if label:
                labels[label] = None
            tags.update(flags)
    return days, list(labels), tags
