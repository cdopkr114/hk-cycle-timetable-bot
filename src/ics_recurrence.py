"""iCalendar date recurrence. Parse once, iterate each frequency in source time."""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

_ParseUntil = Callable[[str], tuple[date | None, datetime | None]]


_BYDAY_MAP = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def _is_existent_local_time(d: date, start_dt: datetime) -> bool:
    """Return False if wall-clock (d, start_dt.time) falls inside a DST spring-forward gap (RFC 5545 §3.3.10)."""
    if start_dt.tzinfo is None:
        return True
    try:
        cand = datetime(d.year, d.month, d.day, start_dt.hour, start_dt.minute, start_dt.second, tzinfo=start_dt.tzinfo)
        rt = cand.astimezone(timezone.utc).astimezone(start_dt.tzinfo)
        return rt.replace(tzinfo=None) == cand.replace(tzinfo=None)
    except OverflowError:
        return False


def _week_year_start_ord(y: int, wkst_wd: int) -> int:
    jan4 = date(y, 1, 4)
    return jan4.toordinal() - ((jan4.weekday() - wkst_wd) % 7)


def _week_year_for_date(d: date, wkst_wd: int) -> int:
    """Return the ISO-style week year (respecting *wkst_wd*) to which calendar date *d* belongs."""
    y = d.year
    ord_d = d.toordinal()
    if y < 9999 and ord_d >= _week_year_start_ord(y + 1, wkst_wd):
        return y + 1
    if y > 1 and ord_d < _week_year_start_ord(y, wkst_wd):
        return y - 1
    return y


def _year_weekno_dates(y: int, weeknos: list[int], wkst_wd: int) -> list[date]:
    """Expand RFC 5545 BYWEEKNO values for ISO-style week year *y* (including cross-year week days)."""
    if not (1 <= y <= 9999):
        return []
    wk1_start_ord = _week_year_start_ord(y, wkst_wd)
    if y < 9999:
        next_wk1_start_ord = _week_year_start_ord(y + 1, wkst_wd)
        num_weeks = (next_wk1_start_ord - wk1_start_ord) // 7
    else:
        num_weeks = 52
    out: set[date] = set()
    for wn in weeknos:
        resolved = wn if wn > 0 else (num_weeks + 1 + wn)
        if not (1 <= resolved <= num_weeks):
            continue
        w_start_ord = wk1_start_ord + (resolved - 1) * 7
        for off in range(7):
            ord_val = w_start_ord + off
            if 1 <= ord_val <= date.max.toordinal():
                out.add(date.fromordinal(ord_val))
    return sorted(out)


def _year_yearday_dates(y: int, yeardays: list[int]) -> list[date]:
    """Expand RFC 5545 BYYEARDAY values (1..366 / -366..-1) for year *y*."""
    if not (1 <= y <= 9999):
        return []
    total_days = 366 if calendar.isleap(y) else 365
    d0 = date(y, 1, 1)
    out: set[date] = set()
    for yd in yeardays:
        resolved = yd if yd > 0 else (total_days + 1 + yd)
        if 1 <= resolved <= total_days:
            out.add(d0 + timedelta(days=resolved - 1))
    return sorted(out)


_SUPPORTED_RRULE_KEYS: frozenset[str] = frozenset(
    {
        "FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "BYMONTH", "BYMONTHDAY",
        "BYWEEKNO", "BYYEARDAY", "BYSETPOS", "WKST", "BYHOUR", "BYMINUTE", "BYSECOND",
        "RSCALE", "SKIP",
    }
)


def _month_rule_candidates(
    y: int,
    mo: int,
    default_day: int,
    byday_rules: list[tuple[int | None, int]],
    bymonthday: list[int],
) -> list[date]:
    if not (1 <= y <= 9999 and 1 <= mo <= 12):
        return []
    max_day = calendar.monthrange(y, mo)[1]
    day_set: set[int] | None = None

    if byday_rules:
        wd_days: set[int] = set()
        for ord_val, target_wd in byday_rules:
            matches = [d for d in range(1, max_day + 1) if date(y, mo, d).weekday() == target_wd]
            if ord_val is None:
                wd_days.update(matches)
            elif ord_val > 0 and ord_val <= len(matches):
                wd_days.add(matches[ord_val - 1])
            elif ord_val < 0 and abs(ord_val) <= len(matches):
                wd_days.add(matches[ord_val])
        day_set = wd_days

    if bymonthday:
        md_days: set[int] = set()
        for md in bymonthday:
            if md > 0 and 1 <= md <= max_day:
                md_days.add(md)
            elif md < 0:
                resolved = max_day + 1 + md
                if 1 <= resolved <= max_day:
                    md_days.add(resolved)
        day_set = md_days if day_set is None else (day_set & md_days)

    if day_set is None:
        return [date(y, mo, default_day)] if 1 <= default_day <= max_day else []
    return [date(y, mo, d) for d in sorted(day_set)]


def _year_byday_candidates(y: int, byday_rules: Sequence[tuple[int | None, int]]) -> list[date]:
    if not (1 <= y <= 9999):
        return []
    out: set[date] = set()
    d0 = date(y, 1, 1)
    total_days = 366 if calendar.isleap(y) else 365
    for ord_val, target_wd in byday_rules:
        first_off = (target_wd - d0.weekday()) % 7
        matches = [d0 + timedelta(days=offset) for offset in range(first_off, total_days, 7)]
        if ord_val is None:
            out.update(matches)
        elif ord_val > 0 and ord_val <= len(matches):
            out.add(matches[ord_val - 1])
        elif ord_val < 0 and abs(ord_val) <= len(matches):
            out.add(matches[ord_val])
    return sorted(out)


def _parse_frequency(rrule_str: str, start_dt: datetime | None) -> tuple[dict[str, str], str, int, int | None]:
    parts: dict[str, str] = {}
    for item in (rrule_str or "").split(";"):
        if "=" in item:
            rk, rv = item.split("=", 1)
            parts[rk.strip().upper()] = rv.strip().upper()
    unsupported_keys = sorted(k for k in parts if k and k not in _SUPPORTED_RRULE_KEYS)
    if unsupported_keys:
        raise ValueError(f"Unsupported RRULE parameter(s): {', '.join(unsupported_keys)}")
    if "RSCALE" in parts and parts["RSCALE"] != "GREGORIAN":
        raise ValueError(f"Unsupported RRULE RSCALE: {parts['RSCALE']}")
    if "SKIP" in parts and parts["SKIP"] != "OMIT":
        raise ValueError(f"Unsupported RRULE SKIP: {parts['SKIP']}")
    # Allow single-value BYHOUR/BYMINUTE/BYSECOND matching DTSTART wall-clock (common in Outlook/Google exports);
    # reject multi-value or mismatched sub-day expansion that cannot be represented accurately here.
    for sub_key, expected_val in (
        ("BYHOUR", start_dt.hour if start_dt is not None else None),
        ("BYMINUTE", start_dt.minute if start_dt is not None else None),
        ("BYSECOND", start_dt.second if start_dt is not None else None),
    ):
        if sub_key in parts:
            raw_vals = [tok.strip() for tok in parts[sub_key].split(",") if tok.strip()]
            if (
                expected_val is None
                or len(raw_vals) != 1
                or not raw_vals[0].isdigit()
                or int(raw_vals[0]) != expected_val
            ):
                raise ValueError(f"Unsupported RRULE sub-day modifier: {sub_key}={parts[sub_key]}")
    freq = parts.get("FREQ", "")
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        raise ValueError(f"Unsupported RRULE frequency: {freq or '(missing)'}")
    if "BYWEEKNO" in parts and freq != "YEARLY":
        raise ValueError("RRULE BYWEEKNO is only valid with FREQ=YEARLY")
    if "INTERVAL" in parts:
        raw_int = parts["INTERVAL"]
        if not re.fullmatch(r"\d{1,6}", raw_int) or int(raw_int) < 1:
            raise ValueError(f"Invalid RRULE INTERVAL: {raw_int}")
        interval = int(raw_int)
    else:
        interval = 1
    count_limit: int | None = None
    if "COUNT" in parts:
        raw_cnt = parts["COUNT"]
        if not re.fullmatch(r"\d{1,9}", raw_cnt) or int(raw_cnt) < 1:
            raise ValueError(f"Invalid RRULE COUNT: {raw_cnt}")
        count_limit = min(int(raw_cnt), 50000)
    return parts, freq, interval, count_limit


def _until(
    parts: dict[str, str], win_end: date, start_dt: datetime | None, parse_until: _ParseUntil,
) -> tuple[date, datetime | None, datetime | None] | None:
    until_d = win_end
    until_dt: datetime | None = None
    until_utc_dt: datetime | None = None
    if "UNTIL" in parts:
        raw_until = parts["UNTIL"]
        parsed_u, parsed_u_dt = parse_until(raw_until)
        if parsed_u is None:
            raise ValueError(f"Invalid RRULE UNTIL: {raw_until}")
        if parsed_u_dt is not None and start_dt is not None:
            try:
                if raw_until.endswith("Z") and start_dt.tzinfo:
                    until_utc_dt = parsed_u_dt.astimezone(timezone.utc)
                    parsed_u_dt = parsed_u_dt.astimezone(start_dt.tzinfo)
                else:
                    parsed_u_dt = parsed_u_dt.replace(tzinfo=start_dt.tzinfo)
                parsed_u = parsed_u_dt.date()
            except OverflowError:
                return None
        if parsed_u < until_d:
            until_d = parsed_u
        if parsed_u_dt is not None:
            until_dt = parsed_u_dt
    return until_d, until_dt, until_utc_dt


def _weekdays(parts: dict[str, str]) -> list[tuple[int | None, int]]:
    byday_rules: list[tuple[int | None, int]] = []
    if "BYDAY" in parts:
        raw_byday = [tok.strip() for tok in parts["BYDAY"].split(",")]
        if not raw_byday or any(not tok for tok in raw_byday):
            raise ValueError(f"Invalid RRULE BYDAY: {parts['BYDAY']}")
        for b in raw_byday:
            m_b = re.fullmatch(r"([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)", b)
            if not m_b or len(b) > 5:
                raise ValueError(f"Invalid RRULE BYDAY token: {b}")
            ord_val = int(m_b.group(1)) if m_b.group(1) else None
            if ord_val is not None and not (1 <= abs(ord_val) <= 53):
                raise ValueError(f"Invalid RRULE BYDAY ordinal: {b}")
            rule = (ord_val, _BYDAY_MAP[m_b.group(2)])
            if rule not in byday_rules:
                byday_rules.append(rule)
    return byday_rules


def _numbers(parts: dict[str, str], key: str, limit: int, signed: bool = True) -> list[int]:
    if key not in parts:
        return []
    raw_tokens = [tok.strip() for tok in parts[key].split(",")]
    if not raw_tokens or any(not tok for tok in raw_tokens):
        raise ValueError(f"Invalid RRULE {key}: {parts[key]}")
    parsed_nums: set[int] = set()
    for token in raw_tokens:
        if not re.fullmatch(r"[+-]?[0-9]{1,3}", token):
            raise ValueError(f"Invalid RRULE {key} token: {token}")
        val = int(token)
        if not (1 <= abs(val) <= limit) or (not signed and val <= 0):
            raise ValueError(f"Out-of-range RRULE {key} value: {token}")
        parsed_nums.add(val)
    return sorted(parsed_nums)

@dataclass(frozen=True, slots=True)
class _Filters:
    weekdays: list[tuple[int | None, int]]
    months: list[int]
    month_days: list[int]
    week_numbers: list[int]
    year_days: list[int]
    positions: list[int]
    week_start: int
    start_dt: datetime | None

    @classmethod
    def parse(cls, parts: dict[str, str], start_dt: datetime | None) -> _Filters:
        weekdays = _weekdays(parts)
        if "WKST" in parts and parts["WKST"] not in _BYDAY_MAP:
            raise ValueError(f"Invalid RRULE WKST: {parts['WKST']}")
        return cls(
            weekdays, _numbers(parts, "BYMONTH", 12, signed=False),
            _numbers(parts, "BYMONTHDAY", 31), _numbers(parts, "BYWEEKNO", 53),
            _numbers(parts, "BYYEARDAY", 366), _numbers(parts, "BYSETPOS", 366),
            _BYDAY_MAP.get(parts.get("WKST", "MO"), 0), start_dt,
        )

    def matches(self, cand: date) -> bool:
        if self.months and cand.month not in self.months:
            return False
        if self.month_days and cand.day not in self.month_days:
            last = calendar.monthrange(cand.year, cand.month)[1]
            if cand.day - last - 1 not in self.month_days:
                return False
        if self.year_days:
            total_y = 366 if calendar.isleap(cand.year) else 365
            yd_pos = cand.timetuple().tm_yday
            yd_neg = yd_pos - total_y - 1
            if yd_pos not in self.year_days and yd_neg not in self.year_days:
                return False
        return True

    def positioned(self, candidates: list[date]) -> list[date]:
        valid = [c for c in candidates if self.start_dt is None or _is_existent_local_time(c, self.start_dt)]
        if not self.positions:
            return valid
        return sorted({valid[p - 1 if p > 0 else p] for p in self.positions if abs(p) <= len(valid)})

@dataclass(frozen=True, slots=True)
class _Series:
    start: date
    window_start: date
    until: date
    interval: int
    count: int | None
    filters: _Filters

    def daily(self) -> Iterator[date]:
        weekdays = {wd for _, wd in self.filters.weekdays}
        cur = self.start
        if cur < self.window_start and self.count is None:
            skip = ((self.window_start - cur).days // self.interval) * self.interval
            cur += timedelta(days=skip)
        for _ in range(20000):
            if cur > self.until:
                break
            if (not weekdays or cur.weekday() in weekdays) and self.filters.matches(cur):
                yield from self.filters.positioned([cur])
            try:
                cur += timedelta(days=self.interval)
            except OverflowError:
                break

    def weekly(self) -> Iterator[date]:
        wds = {wd for _, wd in self.filters.weekdays} or {self.start.weekday()}
        week_start = self.filters.week_start
        offsets = sorted({(wd - week_start) % 7 for wd in wds})
        # The first week can start before date.min.
        first = self.start.toordinal() - ((self.start.weekday() - week_start) % 7)
        step = 7 * self.interval
        if self.count is None:
            first += max(0, (self.window_start.toordinal() - first) // step) * step
        for index in range(4000):
            week = first + index * step
            if week > self.until.toordinal():
                break
            candidates = [date.fromordinal(week + offset) for offset in offsets
                          if 1 <= week + offset <= date.max.toordinal()]
            yield from self.filters.positioned([c for c in candidates if self.filters.matches(c)])

    def monthly(self) -> Iterator[date]:
        year, month = self.start.year, self.start.month
        if self.count is None and self.start < self.window_start:
            months = (self.window_start.year - year) * 12 + self.window_start.month - month
            add_years, index = divmod(month - 1 + months // self.interval * self.interval, 12)
            year, month = year + add_years, index + 1
        for _ in range(2000):
            if not self.filters.months or month in self.filters.months:
                candidates = _month_rule_candidates(
                    year, month, self.start.day, self.filters.weekdays, self.filters.month_days,
                )
                yield from self.filters.positioned(candidates)
            add_years, index = divmod(month - 1 + self.interval, 12)
            year, month = year + add_years, index + 1
            if year > min(self.until.year + 1, 9999):
                break

    def yearly(self) -> Iterator[date]:
        rules = self.filters
        y = _week_year_for_date(self.start, rules.week_start) if rules.week_numbers else self.start.year
        if self.count is None and self.start < self.window_start:
            first = (_week_year_for_date(self.window_start, rules.week_start)
                     if rules.week_numbers else self.window_start.year)
            if first > y:
                y += (first - y) // self.interval * self.interval
        last = self.until.year
        if rules.week_numbers:
            last = max(last, _week_year_for_date(self.until, rules.week_start))
        months_list = rules.months or (list(range(1, 13)) if rules.month_days else [self.start.month])
        for _ in range(400):
            if y > min(last, 9999):
                break
            if rules.week_numbers:
                cands = _year_weekno_dates(y, rules.week_numbers, rules.week_start)
                if rules.weekdays:
                    plain_wds = {wd for ord_v, wd in rules.weekdays if ord_v is None}
                    ord_rules = [(ord_v, wd) for ord_v, wd in rules.weekdays if ord_v is not None]
                    allowed_ord = set(_year_byday_candidates(y, ord_rules)) if ord_rules else set()
                    cands = [c for c in cands if (c.weekday() in plain_wds or c in allowed_ord)]
                elif not rules.month_days and not rules.year_days:
                    cands = [c for c in cands if c.weekday() == self.start.weekday()]
                cands = [c for c in cands if rules.matches(c)]
            elif rules.year_days:
                cands = _year_yearday_dates(y, rules.year_days)
                if rules.weekdays:
                    if rules.months:
                        allowed: set[date] = set()
                        for mo in rules.months:
                            allowed.update(_month_rule_candidates(y, mo, self.start.day, rules.weekdays, []))
                    else:
                        allowed = set(_year_byday_candidates(y, rules.weekdays))
                    cands = [c for c in cands if c in allowed]
                cands = [c for c in cands if rules.matches(c)]
            elif rules.weekdays and not rules.months:
                cands = [c for c in _year_byday_candidates(y, rules.weekdays) if rules.matches(c)]
            else:
                cands = []
                for mo in months_list:
                    cands.extend(_month_rule_candidates(y, mo, self.start.day, rules.weekdays, rules.month_days))
                cands = [c for c in cands if rules.matches(c)]
            yield from rules.positioned(cands)
            y += self.interval


def expand_dates(
    start_d: date, rrule_str: str, win_start: date, win_end: date, *,
    max_instances: int, start_dt: datetime | None, parse_until: _ParseUntil,
) -> list[date]:
    """Apply COUNT before the requested window, and BYSETPOS after removing DST gaps."""
    if win_start > win_end or start_d > win_end or max_instances <= 0:
        return []
    parts, freq, interval, count_limit = _parse_frequency(rrule_str, start_dt)
    cutoff = _until(parts, win_end, start_dt, parse_until)
    if cutoff is None:
        return []
    until_d, until_dt, until_utc_dt = cutoff
    series = _Series(start_d, win_start, until_d, interval, count_limit, _Filters.parse(parts, start_dt))
    candidates = {
        "DAILY": series.daily, "WEEKLY": series.weekly,
        "MONTHLY": series.monthly, "YEARLY": series.yearly,
    }[freq]()
    seen: set[date] = set()
    results: list[date] = []
    for cand in candidates:
        if cand < start_d or cand in seen:
            continue
        if cand > until_d:
            break
        if until_dt is not None and start_dt is not None and cand == until_d:
            cand_dt = datetime(
                cand.year, cand.month, cand.day, start_dt.hour, start_dt.minute, start_dt.second,
                tzinfo=start_dt.tzinfo,
            )
            if until_utc_dt is not None:
                if cand_dt.astimezone(timezone.utc) > until_utc_dt:
                    break
            elif cand_dt > until_dt:
                break
        seen.add(cand)
        if cand >= win_start:
            results.append(cand)
        if (count_limit is not None and len(seen) >= count_limit) or len(results) >= max_instances:
            break
    return results
