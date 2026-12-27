#!/usr/bin/env python3
"""
ics_utils.py
Pure, zero-network iCalendar (.ics) parsing, HK school cycle-day extraction,
and HTML/JS calendar link discovery helpers (extracted from schedule_engine.py
for cleaner modularity).
"""

from __future__ import annotations

import base64
import calendar
import hashlib
import html
from html.parser import HTMLParser
import ipaddress
import os
import re
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cycle_labels import ROMAN_DAY_MAP, ROMAN_PATTERN, chinese_day_number
from models import CalendarEvent
from ssrf_guard import validate_public_https_url

HOLIDAY_KEYWORDS = (
    "holiday",
    "vacation",
    "day after learning",
    "day after parents",
    "day after sports",
    "day after christmas",
    "day after mid-autumn",
    "day after open",
    "day following",
    "christmas day",
    "christmas break",
    "boxing day",
    "new year's day",
    "new year day",
    "lunar new year",
    "good friday",
    "easter monday",
    "easter break",
    "ching ming",
    "labour day",
    "staff development",
    "birthday of the buddha",
    "tuen ng",
    "establishment day",
    "chung yeung",
    "national day",
    "中秋節翌日",
    "中秋节翌日",
    "假期",
    "放假",
    "公眾假期",
    "教師發展日",
    "補假",
)

_NON_HOLIDAY_SCHOOL_EVENT_RE = re.compile(
    r"\b(?:party|mass|service|assembly|celebration|fair|ceremony|concert|carnival|eve|rehearsal|competition"
    r"|no\s+school\s+uniform|dress\s+casual|casual\s+wear|homework|assignment|submission|briefing|results?|release)\b"
    r"|聯歡|联欢|崇拜|早會|早会|典禮|典礼|慶祝|庆祝|晚會|晚会|嘉年華|嘉年华|花市|升旗|便服日|功課|功课|作業|作业",
    re.I,
)

_NON_HOLIDAY_FALSE_POSITIVE_RE = re.compile(
    r"\bno\s+school\s+uniform\b|\bholiday\s+(?:homework|assignment|assignments|reading|pack|booklet|revision|project|work)\b",
    re.I,
)

_NON_EXAM_FALSE_POSITIVE_RE = re.compile(
    r"\b(?:re-?)?exam(?:ination)?s?\s*(?:results?|release|briefing|talk|orientation|info(?:rmation)?|timetable|schedule|paper\s*check(?:ing)?|review|checking)\b"
    r"|放榜|成績公佈|成绩公布|派卷|對卷|对卷|試前簡介|试前简介|考試簡介|考试简介|考試時間表|考试时间表",
    re.I,
)

_EXPLICIT_HOLIDAY_RE = re.compile(
    r"\b(?:holidays?|vacation|(?:summer|winter|spring|autumn|term|easter|christmas|new year|school)\s+break"
    r"|day\s+after|day\s+following|no\s+school(?!\s+uniform)|school\s+(?:closed|closure|off)|classes\s+suspended|staff\s+development)\b"
    r"|假期|放假|補假|补假|公眾假期|公众假期|教師發展日|教师发展日|停課|停课",
    re.I,
)

COMPRESSED_KEYWORDS = (
    "compressed",
    "壓縮",
    "压缩",
    "shortened timetable",
    "half-day timetable",
)

EXAM_KEYWORDS = (
    "examination",
    "term test",
    "考試",
    "考试",
    "統測",
    "统测",
    "測驗週",
)
_EXAM_WORD_RE = re.compile(r"\b(?:re-?)?exam(?:ination)?s?\b|\bmid-?term\s+test\b|\bterm\s+test\b", re.I)
_MULTI_CYCLE_RANGE_RE = re.compile(
    r"\bday\s*(?:"
    r"(?:[1-9]|1[0-4])\s*(?:[-–—~]|to|至)\s*(?:day\s*)?(?:[1-9]|1[0-4])(?!\s*[:/])|"
    rf"(?:{ROMAN_PATTERN})\s*(?:[-–—~]|to|至)\s*(?:day\s*)?(?:{ROMAN_PATTERN})(?!\s*[:/])|"
    r"[A-H]\s*(?:[-–—~]|to|至)\s*(?:day\s*)?[A-H](?!\s*[:/])"
    r")\b",
    re.I,
)
_PURE_CYCLE_MARKER_RE = re.compile(
    r"^(?:"
    rf"(?:Cycle\s*\d*\s*[-:/]?\s*)?Day\s*(?:[1-9]|1[0-4]|{ROMAN_PATTERN}|[A-H])|"
    rf"(?:C(?:ycle)?\s*)?\d{{1,2}}\s*[-/]\s*(?:{ROMAN_PATTERN})"
    r")$",
    re.I,
)

NON_CYCLE_DAY_RE = re.compile(
    r"\b(?:sports\s*day|open\s*day|speech\s*day|swimming\s*gala|athletics|camp\s*day|picnic\s*day|"
    r"parents|holiday|day\s*after|day\s*following|term\s*\d+|semester\s*\d+|first\s*day|last\s*day|"
    r"student'?s?\s*day|orientation|graduation|exam(?:ination)?s?|uniform\s*test|mid-?term\s*test|"
    r"term\s*test|study\s*tour|retreat|rehearsal|festival)\b"
    r"|運動會|运动会|陸運會|陆运会|水運會|水运会|開放日|开放日|活動週|活动周|聯歡|联欢|"
    r"旅行日|家長日|家长日|結業禮|结业礼|開學禮|开学礼|畢業禮|毕业礼|聖誕|圣诞|考試|考试|測驗|测验",
    re.I,
)

LETTER_DAY_MAP: dict[str, int] = {
    "A": 1,
    "B": 2,
    "C": 3,
    "D": 4,
    "E": 5,
    "F": 6,
    "G": 7,
    "H": 8,
}

DISCOVER_TIME_BUDGET_SECONDS = 12.0

_VENDOR_JS_SKIP_TOKENS = (
    "jquery",
    "bootstrap",
    "popper",
    "swiper",
    "slick",
    "owl.",
    "owl-",
    "fontawesome",
    "font-awesome",
    "fancybox",
    "lightbox",
    "moment",
    "lodash",
    "underscore",
    "axios",
    "react",
    "vue.",
    "angular",
    "elementor",
    "wp-includes/",
    "gtag",
    "analytics",
    "googletagmanager",
    "cookie",
    "lazyload",
    "modernizr",
    "polyfill",
    "gsap",
    "aos.",
    "recaptcha",
    "turnstile",
    "slider",
    "carousel",
    "wow.min",
    "animate",
    "tinymce",
    "ckeditor",
    "datatables",
    "chart.min",
    "pdf.min",
    "pdf.worker",
)

_PROMISING_JS_TOKENS = (
    "calendar",
    "fullcalendar",
    "schedule",
    "timetable",
    "event",
    "custom",
    "theme",
    "main",
    "site",
    "app",
)

_CALENDAR_PDF_NOISE_TOKENS = (
    "admission",
    "application",
    "s1-dp",
    "s1_dp",
    "tender",
    "quotation",
    "newsletter",
    "circular",
    "notice",
    "report",
    "handbook",
    "uniform",
    "booklist",
    "transfer",
    "enroll",
    "enrol",
    "bao_ming",
    "cha_ban",
    "入學",
    "中一",
    "插班",
    "報名",
    "报名",
    "申請",
    "申请",
    "招標",
    "通告",
    "書單",
    "校服",
    "報告",
    "自行分配",
)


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

_RESERVED_SCHOOL_KEY_PREFIXES = ("snap-", "fork-", "offline-", "weekly-", "oddeven-", "demo-", "pack-", "usr-")
_BYDAY_MAP = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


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


def _unescape_ics_text(text: str) -> str:
    text = re.sub(r"\\([\\,;nN])", lambda m: " " if m.group(1) in ("n", "N") else m.group(1), text)
    return re.sub(r"\s+", " ", text).strip()


def _split_ics_prop(line: str) -> tuple[str, str] | None:
    """Split an RFC 5545 property line at the first ':' outside double quotes."""
    in_quotes = False
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            return line[:idx], line[idx + 1:]
    return None


def _parse_tz_offset(raw_offset: str) -> timezone | None:
    m = re.fullmatch(r"([+-])(\d{2})(\d{2})(?:(\d{2}))?", (raw_offset or "").strip())
    if not m:
        return None
    sign = -1 if m.group(1) == "-" else 1
    hh, mm, ss = int(m.group(2)), int(m.group(3)), int(m.group(4) or 0)
    if hh > 23 or mm > 59 or ss > 59:
        return None
    return timezone(timedelta(seconds=sign * (hh * 3600 + mm * 60 + ss)))


def _parse_vtimezones(unfolded: str) -> dict[str, timezone]:
    """Extract fallback TZID -> fixed timezone offset map from VTIMEZONE blocks (preferring STANDARD over DAYLIGHT)."""
    tz_map: dict[str, timezone] = {}
    in_vtz = False
    cur_sub = ""
    cur_tzid = ""
    std_offset: timezone | None = None
    day_offset: timezone | None = None
    for raw_line in unfolded.split("\n"):
        line = raw_line.strip()
        up = line.upper()
        if up == "BEGIN:VTIMEZONE":
            in_vtz = True
            cur_sub = ""
            cur_tzid = ""
            std_offset = None
            day_offset = None
            continue
        if up == "END:VTIMEZONE":
            chosen = std_offset if std_offset is not None else day_offset
            if in_vtz and cur_tzid and chosen is not None:
                tz_map[cur_tzid.upper()] = chosen
            in_vtz = False
            cur_sub = ""
            continue
        if not in_vtz:
            continue
        if up == "BEGIN:STANDARD":
            cur_sub = "STANDARD"
            continue
        if up == "BEGIN:DAYLIGHT":
            cur_sub = "DAYLIGHT"
            continue
        if up in ("END:STANDARD", "END:DAYLIGHT"):
            cur_sub = ""
            continue
        split = _split_ics_prop(line)
        if not split:
            continue
        k, v = split
        ku = k.upper()
        if ku == "TZID" or ku.startswith("TZID;"):
            cur_tzid = v.strip().strip('"')
        elif ku == "TZOFFSETTO" or ku.startswith("TZOFFSETTO;"):
            parsed_off = _parse_tz_offset(v)
            if parsed_off is not None:
                if cur_sub == "DAYLIGHT":
                    day_offset = parsed_off
                else:
                    std_offset = parsed_off
    return tz_map


def _resolve_source_tz(tzid_raw: str, vtz_map: dict[str, timezone] | None = None) -> timezone | ZoneInfo | None:
    cleaned = (tzid_raw or "").strip().strip('"')
    if not cleaned:
        return None
    up = cleaned.upper()
    if up in {"UTC", "GMT", "ETC/UTC", "ETC/GMT"}:
        return timezone.utc
    if up in WINDOWS_TZ_MAP:
        try:
            return ZoneInfo(WINDOWS_TZ_MAP[up])
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            pass
    zi = _lookup_iana_zoneinfo(cleaned)
    if zi is not None:
        return zi
    if vtz_map and up in vtz_map:
        return vtz_map[up]
    return None


def _parse_ics_datetime_value(
    key_part: str,
    val_part: str,
    vtz_map: dict[str, timezone] | None = None,
    *,
    source_time: bool = False,
) -> tuple[date | None, bool, bool, datetime | None]:
    """
    Parse an iCalendar DTSTART/DTEND/UNTIL value.
    Returns (local_date, is_all_day, is_local_midnight, local_datetime_or_None).
    """
    val = val_part.strip()
    key_up = key_part.upper()
    has_value_date = bool(re.search(r"(?:^|;)VALUE=DATE(?:;|$)", key_up))
    is_all_day = (has_value_date and "T" not in val.upper()) or bool(re.fullmatch(r"\d{8}", val))
    if is_all_day:
        m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", val)
        if not m:
            return None, True, True, None
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))), True, True, None
        except ValueError:
            return None, True, True, None

    m_dt = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", val, re.I)
    if not m_dt:
        return None, False, False, None
    y, mo, d, hh, mm, ss, zflag = m_dt.groups()
    m_tz_q = re.search(r'TZID="([^"]+)"', key_part, re.I)
    m_tz_u = re.search(r"TZID=([^;:]+)", key_part, re.I)
    tzid_raw = (m_tz_q.group(1) if m_tz_q else (m_tz_u.group(1) if m_tz_u else "")).strip()
    tzid_up = tzid_raw.upper()
    try:
        ih, im, isec = int(hh), int(mm), int(ss)
        roll_next = ih == 24 and im == 0 and isec == 0
        base_d = date(int(y), int(mo), int(d)) + (timedelta(days=1) if roll_next else timedelta(0))
        if roll_next:
            ih = 0
        if zflag.upper() == "Z":
            src_tz: timezone | ZoneInfo | None = timezone.utc
        elif tzid_up in {"ASIA/HONG_KONG", "HKT"}:
            src_tz = get_tz("Asia/Hong_Kong")
        elif tzid_raw:
            src_tz = _resolve_source_tz(tzid_raw, vtz_map)
        else:
            src_tz = None
        if src_tz is not None:
            dt_src = datetime(base_d.year, base_d.month, base_d.day, ih, im, isec, tzinfo=src_tz)
            dt_local = dt_src if source_time else dt_src.astimezone(get_tz())
            is_mid = dt_local.hour == 0 and dt_local.minute == 0 and dt_local.second == 0
            return dt_local.date(), False, is_mid, dt_local
        is_mid = ih == 0 and im == 0 and isec == 0
        dt_local = datetime(base_d.year, base_d.month, base_d.day, ih, im, isec, tzinfo=get_tz())
        return base_d, False, is_mid, dt_local
    except (ValueError, OverflowError):
        return None, False, False, None


def _parse_ics_date_value(
    key_part: str,
    val_part: str,
    vtz_map: dict[str, timezone] | None = None,
) -> tuple[date | None, bool, bool]:
    """
    Parse an iCalendar DTSTART/DTEND value.
    Returns (local_date, is_all_day, is_local_midnight).
    """
    d_val, is_all_day, is_mid, _ = _parse_ics_datetime_value(key_part, val_part, vtz_map)
    return d_val, is_all_day, is_mid


def _parse_ics_duration_parts(raw_dur: str) -> tuple[int, int] | None:
    """Parse RFC 5545 DURATION into (calendar_days, timed_seconds) preserving wall-clock days across DST."""
    s = (raw_dur or "").strip().upper()
    m = re.fullmatch(r"\+?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", s)
    if not m or any(g and len(g) > 9 for g in m.groups()):
        return None
    if not any(m.groups()):
        return None
    weeks, days, hours, mins, secs = (int(g or 0) for g in m.groups())
    return weeks * 7 + days, hours * 3600 + mins * 60 + secs


def _parse_ics_duration_days(raw_dur: str, is_all_day: bool, *, start_time_sec: int | None = None) -> int | None:
    """Parse RFC 5545 DURATION (including +P.. and cross-midnight timed spans) into inclusive days."""
    parts = _parse_ics_duration_parts(raw_dur)
    if parts is None:
        return None
    cal_days, time_sec = parts
    total_sec = cal_days * 86400 + time_sec
    if total_sec <= 0:
        return 1
    if not is_all_day and start_time_sec is not None:
        return max(1, ((start_time_sec + total_sec - 1) // 86400) + 1)
    if is_all_day or total_sec % 86400 == 0:
        return max(1, total_sec // 86400)
    return max(1, (total_sec + 86399) // 86400)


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


def _local_inclusive_range_from_datetimes(start_dt: datetime, end_dt: datetime) -> tuple[date, date]:
    """Convert aware start/end datetimes to an inclusive HKT local (start_date, end_date) pair."""
    tz = get_tz()
    try:
        s_loc = start_dt.astimezone(tz)
    except OverflowError:
        s_d = date.min if start_dt.year <= 1 else date.max
        return s_d, s_d
    s_d = s_loc.date()
    try:
        e_loc = end_dt.astimezone(tz)
    except OverflowError:
        return s_d, date.max if end_dt.year >= 9999 else s_d
    if e_loc <= s_loc:
        return s_d, s_d
    e_d = e_loc.date()
    if e_loc.hour == 0 and e_loc.minute == 0 and e_loc.second == 0 and e_d > s_d:
        e_d = e_d - timedelta(days=1)
    return s_d, max(s_d, e_d)


def _apply_duration_to_source(
    start_d: date,
    start_dt: datetime | None,
    is_all_day: bool,
    dur_parts: tuple[int, int],
) -> tuple[date, date]:
    """Apply RFC 5545 DURATION (calendar days in source TZ, then elapsed seconds) to yield local (start, end) dates."""
    cal_days, time_sec = dur_parts
    if is_all_day or start_dt is None:
        total_days = max(1, cal_days + ((time_sec + 86399) // 86400))
        return start_d, _shift_date(start_d, total_days - 1)
    try:
        s_loc_d = start_dt.astimezone(get_tz()).date()
    except OverflowError:
        s_loc_d = date.min if start_dt.year <= 1 else date.max
    end_wall_d = _shift_date(start_dt.date(), cal_days)
    try:
        end_src = datetime(
            end_wall_d.year, end_wall_d.month, end_wall_d.day,
            start_dt.hour, start_dt.minute, start_dt.second,
            tzinfo=start_dt.tzinfo,
        )
        end_utc = end_src.astimezone(timezone.utc) + timedelta(seconds=time_sec)
    except OverflowError:
        return s_loc_d, date.max
    return _local_inclusive_range_from_datetimes(start_dt, end_utc)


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


def _year_byday_candidates(y: int, byday_rules: list[tuple[int | None, int]]) -> list[date]:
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


def _expand_rrule_dates(
    start_d: date,
    rrule_str: str,
    win_start: date,
    win_end: date,
    *,
    max_instances: int = 400,
    start_dt: datetime | None = None,
    vtz_map: dict[str, timezone] | None = None,
) -> list[date]:
    """Lightweight RFC 5545 RRULE expander (DAILY, WEEKLY, MONTHLY, YEARLY with BYDAY/BYMONTH/BYMONTHDAY/WKST/UNTIL time)."""
    if win_start > win_end or start_d > win_end or max_instances <= 0:
        return []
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
    until_d = win_end
    until_dt: datetime | None = None
    until_utc_dt: datetime | None = None
    if "UNTIL" in parts:
        raw_until = parts["UNTIL"]
        parsed_u, _, _, parsed_u_dt = _parse_ics_datetime_value("", raw_until, vtz_map)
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
                return []
        if parsed_u < until_d:
            until_d = parsed_u
        if parsed_u_dt is not None:
            until_dt = parsed_u_dt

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
    byday_wds = [wd for _, wd in byday_rules]
    byday_wd_set = set(byday_wds)

    def _numbers(key: str, limit: int, signed: bool = True) -> list[int]:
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

    if "WKST" in parts and parts["WKST"] not in _BYDAY_MAP:
        raise ValueError(f"Invalid RRULE WKST: {parts['WKST']}")

    bymonth = _numbers("BYMONTH", 12, signed=False)
    bymonthday = _numbers("BYMONTHDAY", 31)
    byweekno = _numbers("BYWEEKNO", 53)
    byyearday = _numbers("BYYEARDAY", 366)
    positions = _numbers("BYSETPOS", 366)

    def _filtered(cand: date) -> bool:
        if bymonth and cand.month not in bymonth:
            return False
        if bymonthday and cand.day not in bymonthday:
            last = calendar.monthrange(cand.year, cand.month)[1]
            if cand.day - last - 1 not in bymonthday:
                return False
        if byyearday:
            total_y = 366 if calendar.isleap(cand.year) else 365
            yd_pos = cand.timetuple().tm_yday
            yd_neg = yd_pos - total_y - 1
            if yd_pos not in byyearday and yd_neg not in byyearday:
                return False
        return True

    def _positioned(candidates: list[date]) -> list[date]:
        valid = [c for c in candidates if start_dt is None or _is_existent_local_time(c, start_dt)]
        if not positions:
            return valid
        return sorted({valid[p - 1 if p > 0 else p] for p in positions if abs(p) <= len(valid)})

    wkst_wd = _BYDAY_MAP.get(parts.get("WKST", "MO"), 0)

    emitted_total = 0
    seen_emitted: set[date] = set()
    results: list[date] = []
    start_time_of_day = start_dt.timetz() if start_dt is not None else None

    def _emit(cand: date) -> bool:
        nonlocal emitted_total
        if cand < start_d:
            return True
        if cand in seen_emitted:
            return True
        if cand > until_d or cand > win_end:
            return False
        if start_dt is not None and not _is_existent_local_time(cand, start_dt):
            # RFC 5545 §3.3.10: skip nonexistent DST gap times without consuming COUNT
            return True
        if until_dt is not None and start_time_of_day is not None and cand == until_d:
            cand_dt = datetime(
                cand.year, cand.month, cand.day,
                start_time_of_day.hour, start_time_of_day.minute, start_time_of_day.second,
                tzinfo=start_dt.tzinfo,
            )
            if until_utc_dt is not None:
                if cand_dt.astimezone(timezone.utc) > until_utc_dt:
                    return False
            elif cand_dt > until_dt:
                return False
        seen_emitted.add(cand)
        emitted_total += 1
        if cand >= win_start:
            results.append(cand)
        if count_limit is not None and emitted_total >= count_limit:
            return False
        if len(results) >= max_instances:
            return False
        return True

    if freq == "DAILY":
        cur = start_d
        if cur < win_start and count_limit is None:
            skip = ((win_start - cur).days // interval) * interval
            cur = cur + timedelta(days=skip)
        steps = 0
        while cur <= until_d and steps < 20000:
            steps += 1
            if (not byday_wd_set or cur.weekday() in byday_wd_set) and _filtered(cur) and _positioned([cur]):
                if not _emit(cur):
                    break
            try:
                cur = cur + timedelta(days=interval)
            except OverflowError:
                break
    elif freq == "WEEKLY":
        wds = sorted(set(byday_wds)) if byday_wds else [start_d.weekday()]
        rel_offsets = sorted({(wd - wkst_wd) % 7 for wd in wds})
        # Ordinals allow a partial first week even when WKST falls before date.min.
        first = start_d.toordinal() - ((start_d.weekday() - wkst_wd) % 7)
        if count_limit is None:
            first += max(0, (win_start.toordinal() - first) // (7 * interval)) * 7 * interval
        for index in range(4000):
            week = first + index * 7 * interval
            if week > until_d.toordinal():
                break
            candidates = [
                date.fromordinal(week + rel) for rel in rel_offsets
                if 1 <= week + rel <= date.max.toordinal()
            ]
            if any(not _emit(c) for c in _positioned([c for c in candidates if _filtered(c)])):
                break
    elif freq == "MONTHLY":
        y, mo = start_d.year, start_d.month
        if count_limit is None and start_d < win_start:
            months = (win_start.year - y) * 12 + win_start.month - mo
            add_years, mo_idx = divmod(mo - 1 + months // interval * interval, 12)
            y, mo = y + add_years, mo_idx + 1
        steps = 0
        stop = False
        while steps < 2000 and not stop:
            steps += 1
            if not bymonth or mo in bymonth:
                for cand in _positioned(_month_rule_candidates(y, mo, start_d.day, byday_rules, bymonthday)):
                    if not _emit(cand):
                        stop = True
                        break
            y_add, mo_idx = divmod(mo - 1 + interval, 12)
            y += y_add
            mo = mo_idx + 1
            if y > min(until_d.year + 1, 9999):
                break
    elif freq == "YEARLY":
        base_y = _week_year_for_date(start_d, wkst_wd) if byweekno else start_d.year
        y = base_y
        steps = 0
        stop = False
        if count_limit is None and start_d < win_start:
            target_start_y = _week_year_for_date(win_start, wkst_wd) if byweekno else win_start.year
            if target_start_y > y:
                y += (target_start_y - y) // interval * interval
        end_year_limit = min(
            max(until_d.year, _week_year_for_date(until_d, wkst_wd)) if byweekno else until_d.year,
            9999,
        )
        months_list = bymonth or (list(range(1, 13)) if bymonthday else [start_d.month])
        while y <= end_year_limit and steps < 400 and not stop:
            steps += 1
            if byweekno:
                cands = _year_weekno_dates(y, byweekno, wkst_wd)
                if byday_rules:
                    plain_wds = {wd for ord_v, wd in byday_rules if ord_v is None}
                    ord_rules = [(ord_v, wd) for ord_v, wd in byday_rules if ord_v is not None]
                    allowed_ord = set(_year_byday_candidates(y, ord_rules)) if ord_rules else set()
                    cands = [c for c in cands if (c.weekday() in plain_wds or c in allowed_ord)]
                elif not bymonthday and not byyearday:
                    cands = [c for c in cands if c.weekday() == start_d.weekday()]
                cands = [c for c in cands if _filtered(c)]
            elif byyearday:
                cands = _year_yearday_dates(y, byyearday)
                if byday_rules:
                    if bymonth:
                        allowed: set[date] = set()
                        for mo in bymonth:
                            allowed.update(_month_rule_candidates(y, mo, start_d.day, byday_rules, []))
                    else:
                        allowed = set(_year_byday_candidates(y, byday_rules))
                    cands = [c for c in cands if c in allowed]
                cands = [c for c in cands if _filtered(c)]
            elif byday_rules and not bymonth:
                cands = [c for c in _year_byday_candidates(y, byday_rules) if _filtered(c)]
            else:
                cands = []
                for mo in months_list:
                    cands.extend(_month_rule_candidates(y, mo, start_d.day, byday_rules, bymonthday))
                cands = [c for c in cands if _filtered(c)]
            for cand in _positioned(cands):
                if not _emit(cand):
                    stop = True
                    break
            y += interval

    return results


_MAX_FEED_EVENTS = 12000
_MAX_EXPANDED_TEXT = 2_000_000


def _shift_date(day: date, delta: int) -> date:
    return date.fromordinal(min(date.max.toordinal(), max(1, day.toordinal() + delta)))


def _safe_utc_timestamp(dt: datetime) -> int | None:
    try:
        return int(dt.astimezone(timezone.utc).timestamp())
    except OverflowError:
        return None


def _safe_local_date(dt: datetime) -> date | None:
    try:
        return dt.astimezone(get_tz()).date()
    except OverflowError:
        return None


def _ics_instance_key(d: date, is_all_day: bool, dt: datetime | None) -> tuple[str, Any]:
    """Identify an iCalendar recurrence instance precisely (date for all-day, UTC timestamp for timed)."""
    if is_all_day or dt is None:
        return ("D", d.isoformat())
    ts = _safe_utc_timestamp(dt)
    if ts is None:
        return ("D", d.isoformat())
    return ("T", ts)


def _ics_instance_sort_ts(d: date, is_all_day: bool, dt: datetime | None) -> int:
    if not is_all_day and dt is not None:
        ts = _safe_utc_timestamp(dt)
        if ts is not None:
            return ts
    try:
        return int(datetime(d.year, d.month, d.day, tzinfo=get_tz()).astimezone(timezone.utc).timestamp())
    except OverflowError:
        return -62135596800 if d.year <= 1 else 253402300799


def parse_ics_events(
    raw_ics: str,
    min_date_iso: str | None = None,
    *,
    incomplete_rules: list[str] | None = None,
) -> list[dict[str, str]]:
    """Parse RFC 5545 iCalendar (.ics) text into inclusive date ranges [{start, end, summary}]."""
    today = datetime.now(get_tz()).date()
    try:
        win_start = date.fromisoformat(min_date_iso or "")
    except (TypeError, ValueError):
        win_start = _shift_date(today, -400)
    win_end = _shift_date(max(win_start, today), 550)

    normalized = (raw_ics or "").replace("\r\n", "\n").replace("\r", "\n")
    unfolded = re.sub(r"\n[ \t]", "", normalized)
    vtz_map = _parse_vtimezones(unfolded)

    # Line-anchored state machine ignoring any nested sub-components (VALARM, PARTICIPANT, VLOCATION...)
    revisions: dict[tuple[str | int, tuple[str, Any] | None], dict[str, Any]] = {}
    seen_events = 0
    in_vevent = False
    nested_depth = 0
    cur_ev: dict[str, Any] = {}

    for raw_line in unfolded.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        up = line.upper()
        if not in_vevent:
            if up == "BEGIN:VEVENT":
                in_vevent = True
                nested_depth = 0
                cur_ev = {
                    "status": "CONFIRMED",
                    "summary": "",
                    "uid": "",
                    "sequence": 0,
                    "dtstart": None,
                    "dtend": None,
                    "duration": "",
                    "rrule": "",
                    "rdates": [],
                    "exdates": set(),
                    "recurrence_id": None,
                    "recurrence_meta": None,
                    "this_and_future": False,
                }
            continue
        if up == "END:VEVENT" and nested_depth == 0:
            seen_events += 1
            if seen_events > _MAX_FEED_EVENTS:
                raise ValueError("Too many VEVENT components")
            if cur_ev.get("bad_recurrence_id"):
                if incomplete_rules is not None:
                    incomplete_rules.append("Invalid RECURRENCE-ID value")
                in_vevent = False
                continue
            # A cancellation may omit both DTSTART and SUMMARY. Select revisions
            # first so an old active copy cannot revive a cancelled event.
            revision_key = (cur_ev["uid"] or seen_events, cur_ev["recurrence_id"])
            old = revisions.get(revision_key)
            if old is None or cur_ev["sequence"] >= old["sequence"]:
                revisions[revision_key] = cur_ev
            in_vevent = False
            continue
        if up.startswith("BEGIN:"):
            nested_depth += 1
            continue
        if up.startswith("END:"):
            if nested_depth > 0:
                nested_depth -= 1
            continue
        if nested_depth > 0:
            continue

        split = _split_ics_prop(line)
        if not split:
            continue
        k, v = split
        k_upper = k.upper()
        v_upper = v.strip().upper()
        if k_upper == "STATUS" or k_upper.startswith("STATUS;"):
            cur_ev["status"] = v_upper
        elif k_upper == "SUMMARY" or k_upper.startswith("SUMMARY;"):
            cur_ev["summary"] = _unescape_ics_text(v)
        elif k_upper == "UID" or k_upper.startswith("UID;"):
            cur_ev["uid"] = v.strip()
        elif k_upper == "SEQUENCE" or k_upper.startswith("SEQUENCE;"):
            if re.fullmatch(r"[0-9]{1,10}", v.strip()):
                cur_ev["sequence"] = int(v)
        elif k_upper == "DTSTART" or k_upper.startswith("DTSTART;"):
            cur_ev["dtstart"] = (k, v)
        elif k_upper == "DTEND" or k_upper.startswith("DTEND;"):
            cur_ev["dtend"] = (k, v)
        elif k_upper == "DURATION" or k_upper.startswith("DURATION;"):
            cur_ev["duration"] = v.strip()
        elif k_upper == "RRULE" or k_upper.startswith("RRULE;"):
            cur_ev["rrule"] = v.strip()
        elif k_upper == "RDATE" or k_upper.startswith("RDATE;"):
            is_period = bool(re.search(r"(?:^|;)VALUE=PERIOD(?:;|$)", k_upper))
            for part in v.split(","):
                part_s = part.strip()
                if not part_s:
                    continue
                if "/" in part_s:
                    left_s, right_s = part_s.split("/", 1)
                    rd_d, rd_all_day, _, rd_src_dt = _parse_ics_datetime_value(k, left_s.strip(), vtz_map, source_time=True)
                    if rd_d is None:
                        continue
                    right_clean = right_s.strip()
                    if right_clean.upper().startswith(("P", "+P")):
                        p_spec: Any = ("dur", _parse_ics_duration_parts(right_clean))
                    else:
                        end_d_p, end_all_day_p, _, end_src_dt_p = _parse_ics_datetime_value(
                            k, right_clean, vtz_map, source_time=True
                        )
                        p_spec = ("end", end_d_p, end_all_day_p, end_src_dt_p) if end_d_p is not None else None
                    cur_ev["rdates"].append((rd_d, rd_all_day and not is_period, rd_src_dt, p_spec))
                else:
                    rd_d, rd_all_day, _, rd_src_dt = _parse_ics_datetime_value(k, part_s, vtz_map, source_time=True)
                    if rd_d is not None:
                        cur_ev["rdates"].append((rd_d, rd_all_day, rd_src_dt, None))
        elif k_upper == "EXDATE" or k_upper.startswith("EXDATE;"):
            for part in v.split(","):
                ex_d, ex_all_day, _, ex_dt = _parse_ics_datetime_value(k, part, vtz_map)
                if ex_d is not None:
                    cur_ev["exdates"].add(_ics_instance_key(ex_d, ex_all_day, ex_dt))
        elif k_upper == "RECURRENCE-ID" or k_upper.startswith("RECURRENCE-ID;"):
            rec_d, rec_all_day, _, rec_src_dt = _parse_ics_datetime_value(k, v, vtz_map, source_time=True)
            rec_ok = False
            if rec_d is not None:
                rec_local_d = _safe_local_date(rec_src_dt) if (rec_src_dt and not rec_all_day) else rec_d
                if rec_local_d is not None:
                    cur_ev["recurrence_id"] = _ics_instance_key(rec_local_d, rec_all_day, rec_src_dt)
                    cur_ev["recurrence_meta"] = (rec_d, rec_all_day, rec_src_dt, rec_local_d)
                    if re.search(r'(?:^|;)RANGE="?THISANDFUTURE"?(?:;|$)', k_upper):
                        cur_ev["this_and_future"] = True
                    rec_ok = True
            if not rec_ok:
                cur_ev["bad_recurrence_id"] = True

    def _compute_ev_span(ev_obj: dict[str, Any]) -> tuple[date | None, bool, datetime | None, int, timedelta | None, tuple[int, int] | None]:
        """Compute (start_src_d, is_all_day, start_src_dt, all_day_span_days, timed_elapsed, dur_parts)."""
        if not ev_obj.get("dtstart"):
            return None, True, None, 1, None, None
        s_src_d, s_all_day, _, s_src_dt = _parse_ics_datetime_value(*ev_obj["dtstart"], vtz_map, source_time=True)
        if s_src_d is None:
            return None, True, None, 1, None, None
        if not s_all_day and s_src_dt is not None:
            if _safe_local_date(s_src_dt) is None or _safe_utc_timestamp(s_src_dt) is None:
                return None, True, None, 1, None, None
        span_days = 1
        elapsed: timedelta | None = None
        dur_parts: tuple[int, int] | None = None
        if ev_obj["dtend"]:
            e_src_d, e_all_day, _, e_src_dt = _parse_ics_datetime_value(*ev_obj["dtend"], vtz_map, source_time=True)
            if e_src_dt is not None and s_src_dt is not None and not s_all_day:
                try:
                    diff = e_src_dt.astimezone(timezone.utc) - s_src_dt.astimezone(timezone.utc)
                    elapsed = diff if diff > timedelta(0) else timedelta(0)
                except OverflowError:
                    elapsed = None
            if e_src_d is not None:
                if s_all_day and e_all_day and e_src_d > s_src_d:
                    end_d_inc = e_src_d - timedelta(days=1)
                elif not s_all_day and e_src_dt is not None and s_src_dt is not None:
                    s_loc_d, end_d_inc = _local_inclusive_range_from_datetimes(s_src_dt, e_src_dt)
                    span_days = max(1, (end_d_inc - s_loc_d).days + 1)
                    return s_src_d, s_all_day, s_src_dt, span_days, elapsed, dur_parts
                else:
                    end_d_inc = max(s_src_d, e_src_d)
                span_days = max(1, (end_d_inc - s_src_d).days + 1)
        elif ev_obj["duration"]:
            dur_parts = _parse_ics_duration_parts(ev_obj["duration"])
            if dur_parts is not None:
                if s_all_day:
                    span_days = max(1, dur_parts[0] + ((dur_parts[1] + 86399) // 86400))
                elif s_src_dt is not None:
                    s_loc, e_loc = _apply_duration_to_source(s_src_d, s_src_dt, False, dur_parts)
                    span_days = max(1, (e_loc - s_loc).days + 1)
        return s_src_d, s_all_day, s_src_dt, span_days, elapsed, dur_parts

    def _range_for_occurrence(
        occ_src_d: date,
        occ_all_day: bool,
        occ_src_dt: datetime | None,
        span_days: int,
        elapsed: timedelta | None,
        dur_parts: tuple[int, int] | None,
        period_spec: Any = None,
    ) -> tuple[date, date]:
        if period_spec is not None:
            if period_spec[0] == "dur" and period_spec[1] is not None:
                return _apply_duration_to_source(occ_src_d, occ_src_dt, occ_all_day, period_spec[1])
            if period_spec[0] == "end":
                _, p_end_d, p_end_all_day, p_end_dt = period_spec
                if not occ_all_day and occ_src_dt is not None and p_end_dt is not None:
                    return _local_inclusive_range_from_datetimes(occ_src_dt, p_end_dt)
                end_inc = p_end_d - timedelta(days=1) if (p_end_all_day and p_end_d > occ_src_d) else max(occ_src_d, p_end_d)
                return occ_src_d, end_inc
        if not occ_all_day and occ_src_dt is not None:
            if dur_parts is not None:
                return _apply_duration_to_source(occ_src_d, occ_src_dt, False, dur_parts)
            if elapsed is not None:
                try:
                    end_utc = occ_src_dt.astimezone(timezone.utc) + elapsed
                except OverflowError:
                    s_loc_d = _safe_local_date(occ_src_dt) or occ_src_d
                    return s_loc_d, date.max
                return _local_inclusive_range_from_datetimes(occ_src_dt, end_utc)
            s_loc_d = _safe_local_date(occ_src_dt) or occ_src_d
            return s_loc_d, _shift_date(s_loc_d, span_days - 1)
        return occ_src_d, _shift_date(occ_src_d, span_days - 1)

    # Build master cancellation sequence & master span index so cancelled series don't resurrect old overrides
    master_cancel_seq: dict[str, int] = {}
    master_spans: dict[str, tuple[int, timedelta | None, tuple[int, int] | None]] = {}
    for ev in revisions.values():
        if ev["uid"] and not ev["recurrence_id"]:
            if ev["status"] == "CANCELLED":
                prev_seq = master_cancel_seq.get(ev["uid"], -1)
                if ev["sequence"] > prev_seq:
                    master_cancel_seq[ev["uid"]] = ev["sequence"]
            elif ev.get("dtstart"):
                m_d, _, _, m_span_days, m_elapsed, m_dur = _compute_ev_span(ev)
                if m_d is not None:
                    master_spans[ev["uid"]] = (m_span_days, m_elapsed, m_dur)

    # Collect UID + RECURRENCE-ID overrides/cancellations and RANGE=THISANDFUTURE rules before expanding masters
    overridden_instances: set[tuple[str, tuple[str, Any]]] = set()
    thisandfuture_rules: dict[str, list[dict[str, Any]]] = {}
    for ev in revisions.values():
        if ev["uid"] and ev["recurrence_id"] and ev["recurrence_meta"]:
            if ev["uid"] in master_cancel_seq and ev["sequence"] <= master_cancel_seq[ev["uid"]]:
                continue
            is_taf = bool(ev.get("this_and_future"))
            # Validate non-cancelled overrides before suppressing the original master instance
            if ev["status"] == "CANCELLED":
                overridden_instances.add((ev["uid"], ev["recurrence_id"]))
            elif is_taf:
                if ev["summary"] and ev["dtstart"] and _compute_ev_span(ev)[0] is not None:
                    overridden_instances.add((ev["uid"], ev["recurrence_id"]))
            else:
                if ev["summary"] and ev["dtstart"] and _compute_ev_span(ev)[0] is not None:
                    overridden_instances.add((ev["uid"], ev["recurrence_id"]))
            if is_taf:
                rec_d, rec_all_day, rec_src_dt, rec_local_d = ev["recurrence_meta"]
                taf_sort = _ics_instance_sort_ts(rec_local_d, rec_all_day, rec_src_dt)
                is_cancel = ev["status"] == "CANCELLED"
                shift_days = 0
                shift_td: timedelta | None = None
                has_explicit_span = bool(ev.get("dtend") or ev.get("duration"))
                taf_span = (1, None, None)
                if not is_cancel and ev.get("dtstart"):
                    t_d, t_all_day, t_dt, t_span_days, t_elapsed, t_dur = _compute_ev_span(ev)
                    if t_d is not None:
                        if not rec_all_day and not t_all_day and rec_src_dt is not None and t_dt is not None:
                            try:
                                shift_td = t_dt.astimezone(timezone.utc) - rec_src_dt.astimezone(timezone.utc)
                            except OverflowError:
                                shift_days = (t_d - rec_d).days
                        else:
                            shift_days = (t_d - rec_d).days
                        taf_span = (t_span_days, t_elapsed, t_dur)
                thisandfuture_rules.setdefault(ev["uid"], []).append(
                    {
                        "sort_ts": taf_sort,
                        "rec_key": ev["recurrence_id"],
                        "cancelled": is_cancel,
                        "summary": ev["summary"],
                        "shift_days": shift_days,
                        "shift_td": shift_td,
                        "has_explicit_span": has_explicit_span,
                        "span": taf_span,
                    }
                )
    for uid_k in thisandfuture_rules:
        thisandfuture_rules[uid_k].sort(key=lambda r: r["sort_ts"])

    results: list[dict[str, str]] = []
    expanded_text = 0
    for ev in revisions.values():
        if ev["status"] == "CANCELLED" or not ev["summary"] or not ev["dtstart"]:
            continue
        if ev["uid"] and ev["recurrence_id"] and ev["uid"] in master_cancel_seq and ev["sequence"] <= master_cancel_seq[ev["uid"]]:
            continue
        source_d, start_all_day, source_dt, span_days, elapsed, dur_parts = _compute_ev_span(ev)
        if source_d is None:
            continue
        # THISANDFUTURE anchor without explicit DTEND/DURATION inherits its master series span
        if (
            ev.get("this_and_future")
            and ev["uid"] in master_spans
            and not ev.get("dtend")
            and not ev.get("duration")
        ):
            span_days, elapsed, dur_parts = master_spans[ev["uid"]]

        # Collect candidate instances as (inst_key, occ_src_d, occ_all_day, occ_src_dt, period_spec)
        instances: dict[tuple[str, Any], tuple[date, bool, datetime | None, Any]] = {}

        taf_list = thisandfuture_rules.get(ev["uid"], []) if (ev["uid"] and not ev["recurrence_id"]) else []
        max_eff_span = max([span_days] + [r["span"][0] for r in taf_list if r["has_explicit_span"]], default=span_days)
        first_possible = _shift_date(win_start, 1 - max(max_eff_span, 1))
        for rd_d, rd_all_day, rd_src_dt, rd_pspec in ev["rdates"]:
            if rd_src_dt and not rd_all_day:
                rd_loc_d = _safe_local_date(rd_src_dt)
                if rd_loc_d is None or _safe_utc_timestamp(rd_src_dt) is None:
                    continue
            else:
                rd_loc_d = rd_d
            r_key = _ics_instance_key(rd_loc_d, rd_all_day, rd_src_dt)
            prev_inst = instances.get(r_key)
            if prev_inst is None or (prev_inst[3] is None and rd_pspec is not None):
                instances[r_key] = (rd_d, rd_all_day, rd_src_dt, rd_pspec)

        if ev["rrule"] and not ev["recurrence_id"]:
            # Compute expansion window padding dynamically from actual THISANDFUTURE shifts
            max_fwd_shift = 2
            max_bwd_shift = 2
            for rule in taf_list:
                if rule["cancelled"]:
                    continue
                if rule["shift_td"] is not None:
                    sd = int(rule["shift_td"].total_seconds() // 86400)
                else:
                    sd = int(rule["shift_days"])
                if sd > 0:
                    max_fwd_shift = max(max_fwd_shift, sd + 2)
                elif sd < 0:
                    max_bwd_shift = max(max_bwd_shift, abs(sd) + 2)
            # BYDAY and local clock times refer to DTSTART's timezone, including DST.
            try:
                candidates = _expand_rrule_dates(
                    source_d, ev["rrule"],
                    _shift_date(first_possible, -max_fwd_shift),
                    _shift_date(win_end, max_bwd_shift),
                    max_instances=_MAX_FEED_EVENTS + 1, start_dt=source_dt, vtz_map=vtz_map,
                )
            except ValueError as rrule_err:
                if incomplete_rules is None:
                    raise
                incomplete_rules.append(str(rrule_err))
                candidates = [source_d]
            for cand_d in candidates:
                if source_dt is not None and not start_all_day:
                    try:
                        cand_dt = datetime(
                            cand_d.year, cand_d.month, cand_d.day,
                            source_dt.hour, source_dt.minute, source_dt.second,
                            tzinfo=source_dt.tzinfo,
                        )
                        cand_loc_d = cand_dt.astimezone(get_tz()).date()
                    except OverflowError:
                        continue
                    c_key = _ics_instance_key(cand_loc_d, False, cand_dt)
                    instances.setdefault(c_key, (cand_d, False, cand_dt, None))
                else:
                    c_key = _ics_instance_key(cand_d, True, None)
                    instances.setdefault(c_key, (cand_d, True, None, None))
        else:
            if source_dt and not start_all_day:
                s_loc_d = _safe_local_date(source_dt)
                if s_loc_d is None:
                    continue
            else:
                s_loc_d = source_d
            s_key = _ics_instance_key(s_loc_d, start_all_day, source_dt)
            instances.setdefault(s_key, (source_d, start_all_day, source_dt, None))
        for inst_key, (occ_src_d, occ_all_day, occ_src_dt, p_spec) in instances.items():
            if occ_src_dt and not occ_all_day:
                occ_loc_d = _safe_local_date(occ_src_dt)
                if occ_loc_d is None:
                    continue
            else:
                occ_loc_d = occ_src_d
            date_only_key = ("D", occ_loc_d.isoformat())
            if inst_key in ev["exdates"] or (not occ_all_day and date_only_key in ev["exdates"]):
                continue
            if ev["uid"] and not ev["recurrence_id"]:
                if (ev["uid"], inst_key) in overridden_instances or (
                    not occ_all_day and (ev["uid"], date_only_key) in overridden_instances
                ):
                    continue

            eff_summary = ev["summary"]
            eff_src_d = occ_src_d
            eff_src_dt = occ_src_dt
            eff_span_days = span_days
            eff_elapsed = elapsed
            eff_dur_parts = dur_parts

            eff_p_spec = p_spec
            if taf_list:
                occ_ts = _ics_instance_sort_ts(occ_loc_d, occ_all_day, occ_src_dt)
                active_taf = None
                for rule in taf_list:
                    if occ_ts >= rule["sort_ts"]:
                        active_taf = rule
                    else:
                        break
                if active_taf is not None:
                    if active_taf["cancelled"]:
                        continue
                    if active_taf["summary"]:
                        eff_summary = active_taf["summary"]
                    if active_taf["shift_td"] is not None and eff_src_dt is not None and not occ_all_day:
                        try:
                            shifted_utc = eff_src_dt.astimezone(timezone.utc) + active_taf["shift_td"]
                            eff_src_dt = shifted_utc.astimezone(eff_src_dt.tzinfo)
                            eff_src_d = eff_src_dt.date()
                            if eff_p_spec is not None and eff_p_spec[0] == "end":
                                _, pe_d, pe_all_day, pe_dt = eff_p_spec
                                if pe_dt is not None:
                                    pe_shifted = (pe_dt.astimezone(timezone.utc) + active_taf["shift_td"]).astimezone(pe_dt.tzinfo)
                                    eff_p_spec = ("end", pe_shifted.date(), pe_all_day, pe_shifted)
                                else:
                                    eff_p_spec = ("end", _shift_date(pe_d, int(active_taf["shift_td"].total_seconds() // 86400)), pe_all_day, None)
                        except OverflowError:
                            continue
                    elif active_taf["shift_days"]:
                        eff_src_d = _shift_date(eff_src_d, active_taf["shift_days"])
                        if eff_src_dt is not None and not occ_all_day:
                            eff_src_dt = datetime(
                                eff_src_d.year, eff_src_d.month, eff_src_d.day,
                                eff_src_dt.hour, eff_src_dt.minute, eff_src_dt.second,
                                tzinfo=eff_src_dt.tzinfo,
                            )
                        if eff_p_spec is not None and eff_p_spec[0] == "end":
                            _, pe_d, pe_all_day, pe_dt = eff_p_spec
                            new_pe_d = _shift_date(pe_d, active_taf["shift_days"])
                            new_pe_dt = (
                                datetime(new_pe_d.year, new_pe_d.month, new_pe_d.day, pe_dt.hour, pe_dt.minute, pe_dt.second, tzinfo=pe_dt.tzinfo)
                                if pe_dt is not None else None
                            )
                            eff_p_spec = ("end", new_pe_d, pe_all_day, new_pe_dt)
                    if active_taf["has_explicit_span"]:
                        eff_span_days, eff_elapsed, eff_dur_parts = active_taf["span"]

            occ_start_d, occ_end_d = _range_for_occurrence(
                eff_src_d, occ_all_day, eff_src_dt, eff_span_days, eff_elapsed, eff_dur_parts, eff_p_spec
            )
            if occ_end_d < win_start or occ_start_d > win_end:
                continue
            expanded_text += len(eff_summary)
            if len(results) >= _MAX_FEED_EVENTS or expanded_text > _MAX_EXPANDED_TEXT:
                raise ValueError("Calendar exceeds expansion limits")
            results.append({"start": occ_start_d.isoformat(), "end": occ_end_d.isoformat(), "summary": eff_summary})

    results.sort(key=lambda x: (x["start"], x["end"], x["summary"]))
    return results


def _classify_event_tags(summary: str) -> list[str]:
    low = summary.lower()
    tags: list[str] = []
    is_compressed = any(kw in low for kw in COMPRESSED_KEYWORDS)
    if is_compressed:
        tags.append("compressed")
    has_holiday_kw = any(kw in low for kw in HOLIDAY_KEYWORDS) or bool(_EXPLICIT_HOLIDAY_RE.search(summary))
    if has_holiday_kw and not is_compressed and not _NON_HOLIDAY_FALSE_POSITIVE_RE.search(summary):
        if _EXPLICIT_HOLIDAY_RE.search(summary) or not _NON_HOLIDAY_SCHOOL_EVENT_RE.search(summary):
            tags.append("holiday")
    if (any(kw in low for kw in EXAM_KEYWORDS) or _EXAM_WORD_RE.search(low)) and not _NON_EXAM_FALSE_POSITIVE_RE.search(summary):
        tags.append("exam")
    if not tags:
        tags.append("school_event")
    return tags


def _extract_cycle_days_from_events(events: list[dict[str, str]]) -> dict[str, int]:
    cycle_days: dict[str, int] = {}
    strong_dates: set[str] = set()
    for ev in events:
        summary = ev["summary"].strip()
        if _MULTI_CYCLE_RANGE_RE.search(summary):
            continue
        try:
            d_cur = date.fromisoformat(ev["start"])
            d_end = date.fromisoformat(ev["end"])
        except ValueError:
            continue
        # A single Cycle Day marker cannot legitimately span multiple calendar days (avoids weekly range banners overwriting Day 2..6)
        if d_end > d_cur:
            continue
        day_num: int | None = None
        is_strong = False

        # Pattern 1: Explicit 'Day 1', 'Cycle Day 3', 'Cycle 2 Day 4' (excluding Sports Day / Exam Day etc.)
        m_explicit = re.match(r"^(?:Cycle\s*\d*\s*[-:/]?\s*)?Day\s*([1-9]|1[0-4])\b", summary, re.I)
        zh_day = chinese_day_number(summary)
        if zh_day is not None:
            day_num = zh_day
            is_strong = True
        elif m_explicit and not NON_CYCLE_DAY_RE.search(summary):
            day_num = int(m_explicit.group(1))
            is_strong = True
        else:
            # Pattern 2: Roman numeral cycle markers such as '1-I', '12-VI', 'C1-IV', 'Day IV'
            m_roman_cycle = re.fullmatch(
                rf"(?:C(?:ycle)?\s*)?\d{{1,2}}\s*[-/]\s*({ROMAN_PATTERN})",
                summary,
                re.I,
            )
            m_roman_day = re.match(
                rf"^(?:Cycle\s*\d*\s*[-:/]?\s*)?Day\s*({ROMAN_PATTERN})\b",
                summary,
                re.I,
            )
            # Pattern 3: Letter cycle markers such as 'Day A'..'Day H' or 'Cycle 1 Day B'
            m_letter_day = re.match(
                r"^(?:Cycle\s*\d*\s*[-:/]?\s*)?Day\s*([A-H])(?:\b|$)",
                summary,
                re.I,
            )
            if m_roman_cycle:
                day_num = ROMAN_DAY_MAP.get(m_roman_cycle.group(1).upper())
                is_strong = True
            elif m_roman_day and not NON_CYCLE_DAY_RE.search(summary):
                day_num = ROMAN_DAY_MAP.get(m_roman_day.group(1).upper())
                is_strong = True
            elif m_letter_day and not NON_CYCLE_DAY_RE.search(summary):
                day_num = LETTER_DAY_MAP.get(m_letter_day.group(1).upper())
                is_strong = True
            else:
                if NON_CYCLE_DAY_RE.search(summary):
                    continue
                m = re.search(r"\bDay\s*([1-9]|1[0-4])\b", summary, re.I)
                if not m:
                    continue
                day_num = int(m.group(1))

        if day_num is None or not (1 <= day_num <= 14):
            continue
        iso = d_cur.isoformat()
        if iso in strong_dates and not is_strong:
            continue
        cycle_days[iso] = day_num
        if is_strong:
            strong_dates.add(iso)
    return cycle_days


def _is_pure_cycle_marker_event(summary: str) -> bool:
    """Return True if *summary* is solely a bare cycle-day marker (e.g. 'Day 1', 'Cycle 2 Day 3', '1-IV')."""
    label = (summary or "").strip()
    zh_day = chinese_day_number(label)
    return bool(_PURE_CYCLE_MARKER_RE.fullmatch(label)) or (zh_day is not None and 1 <= zh_day <= 14)


def _build_event_ranges(
    events: list[dict[str, str]],
    *,
    exclude_pure_cycle_markers: bool = False,
) -> list[CalendarEvent]:
    event_ranges: list[CalendarEvent] = []
    seen: set[tuple[str, str, str]] = set()
    for ev in events:
        if exclude_pure_cycle_markers and _is_pure_cycle_marker_event(ev["summary"]):
            continue
        key = (ev["start"], ev["end"], ev["summary"])
        if key in seen:
            continue
        seen.add(key)
        event_ranges.append(
            {
                "start": ev["start"],
                "end": ev["end"],
                "summary": ev["summary"],
                "tags": _classify_event_tags(ev["summary"]),
            }
        )
    return event_ranges


class _LinkExtractor(HTMLParser):
    """Linear O(N) HTML parser collecting <base>, <a> (with title/aria-label/img alt), <iframe>, and <script> refs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.base_href: str = ""
        self.anchors: list[tuple[str, str]] = []
        self.iframes: list[str] = []
        self.scripts: list[str] = []
        self._cur_href: str | None = None
        self._cur_text: list[str] = []
        self._cur_fallback_label: str = ""

    def _flush_anchor(self) -> None:
        if self._cur_href is not None:
            label = " ".join("".join(self._cur_text).split()) or self._cur_fallback_label
            self.anchors.append((self._cur_href, label))
            self._cur_href = None
            self._cur_text = []
            self._cur_fallback_label = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "base" and not self.base_href and attr_map.get("href"):
            self.base_href = attr_map["href"].strip()
        elif t == "a" and "href" in attr_map:
            self._flush_anchor()
            self._cur_href = attr_map["href"]
            self._cur_text = []
            self._cur_fallback_label = (attr_map.get("aria-label") or attr_map.get("title") or "").strip()
        elif t == "img" and self._cur_href is not None and attr_map.get("alt"):
            self._cur_text.append(f" {attr_map['alt']} ")
        elif t == "iframe" and attr_map.get("src"):
            self.iframes.append(attr_map["src"])
        elif t == "script" and attr_map.get("src"):
            self.scripts.append(attr_map["src"])

    def handle_data(self, data: str) -> None:
        if self._cur_href is not None:
            self._cur_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a":
            self._flush_anchor()

    def close(self) -> None:
        super().close()
        self._flush_anchor()


def _effective_base_url(page_url: str, base_href: str) -> str:
    if not base_href:
        return page_url
    try:
        joined = urllib.parse.urljoin(page_url, base_href)
        parsed = urllib.parse.urlsplit(joined)
        if parsed.scheme.lower() in ("http", "https") and parsed.hostname:
            return joined
    except ValueError:
        pass
    return page_url


def _upgrade_http_to_https(url_str: str) -> str:
    u = url_str
    low = u.lower()
    if low.startswith("webcals://"):
        u = "https://" + u[len("webcals://"):]
    elif low.startswith("webcal://"):
        u = "https://" + u[len("webcal://"):]
    elif u.startswith("//"):
        u = "https:" + u
    elif low.startswith("http://"):
        u = "https://" + u[len("http://"):]
    else:
        return u
    try:
        parsed = urllib.parse.urlsplit(u)
        if parsed.scheme.lower() == "https" and parsed.port == 80 and parsed.hostname:
            host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            return urllib.parse.urlunsplit(("https", host, parsed.path, parsed.query, parsed.fragment))
    except ValueError:
        pass
    return u


def _parse_html_links(body_text: str) -> _LinkExtractor:
    parser = _LinkExtractor()
    try:
        parser.feed(body_text or "")
        parser.close()
    except Exception:
        pass
    return parser


def _google_cal_id_to_ics(cal_id: str) -> str:
    cleaned = urllib.parse.unquote(cal_id.strip())
    encoded = urllib.parse.quote(cleaned, safe="")
    return f"https://calendar.google.com/calendar/ical/{encoded}/public/basic.ics"


def _decode_google_cid(cid_val: str) -> str | None:
    raw = urllib.parse.unquote((cid_val or "").strip())
    if not raw:
        return None
    if "@" in raw:
        return raw
    # parse_qs converts unencoded '+' to ' ' in base64 query values; restore it before decoding
    b64_cand = raw.replace(" ", "+").replace("-", "+").replace("_", "/")
    padded = b64_cand + "=" * (-len(b64_cand) % 4)
    try:
        decoded = base64.b64decode(padded.encode("ascii")).decode("utf-8", errors="ignore").strip()
    except Exception:
        return None
    return decoded if "@" in decoded and "." in decoded else None


def _extract_candidate_ics_urls(
    page_url: str,
    body_text: str,
    *,
    validator: Callable[..., Any] = validate_public_https_url,
) -> list[str]:
    """Extract candidate public .ics URLs from an HTML page or Google Calendar embed URL."""
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(url_str: str) -> None:
        raw_unescaped = html.unescape(url_str).strip()
        raw_clean = re.split(r"[\s'\"<>`\\]", raw_unescaped.lstrip("'\"`"), maxsplit=1)[0]
        u = _upgrade_http_to_https(raw_clean.rstrip("),;]"))
        if not u or u in seen:
            return
        try:
            validator(u, resolve_dns=False)
        except Exception:
            return
        seen.add(u)
        candidates.append(u)

    def _extract_google_params(query_str: str) -> None:
        qs = urllib.parse.parse_qs(query_str)
        for src in qs.get("src", []):
            _add(_google_cal_id_to_ics(src))
        for cid in qs.get("cid", []):
            cal_id = _decode_google_cid(cid)
            if cal_id:
                _add(_google_cal_id_to_ics(cal_id))

    try:
        parsed_page = urllib.parse.urlsplit(page_url)
    except ValueError:
        parsed_page = urllib.parse.urlsplit("")
    page_host = (parsed_page.hostname or "").lower()
    page_path_low = parsed_page.path.lower()
    page_query_low = parsed_page.query.lower()
    # 1. If page_url itself is a Google Calendar embed/htmlembed/cid URL (exact host match)
    if (
        page_host in {"calendar.google.com", "www.google.com"}
        and (
            "/calendar" in page_path_low
            and (
                "/embed" in page_path_low
                or "/htmlembed" in page_path_low
                or "cid=" in page_query_low
                or "src=" in page_query_low
            )
        )
    ):
        _extract_google_params(parsed_page.query)

    # Unescape JSON-escaped slashes & unicode separators on a working copy
    scan_text = (
        (body_text or "")
        .replace("\\/", "/")
        .replace("\\u0026", "&")
        .replace("\\u003d", "=")
        .replace("\\u003D", "=")
    )

    # 2. Direct .ics or webcal:// links (including query-param forms like dl.php?file=cycle.ics&token=...)
    for raw_m in re.findall(r"(?:https?|webcals?)://[^\s'\"<>`\\]+?\.ics(?:[?&][^\s'\"<>`\\]*)?", scan_text, re.I):
        _add(raw_m)
    parsed_html = _parse_html_links(body_text)
    base_url = _effective_base_url(page_url, parsed_html.base_href)
    for raw_href, _ in parsed_html.anchors:
        href_clean = raw_href.strip()
        if re.search(r"\.ics(?:$|[?&#])", href_clean, re.I):
            try:
                _add(urllib.parse.urljoin(base_url, href_clean))
            except ValueError:
                continue

    # 3. Google Calendar embed/htmlembed/cid iframes/links in HTML/JS
    for iframe_url in re.findall(
        r"(?:https?:)?//(?:calendar|www)\.google\.com/calendar(?:/u/\d+)?(?:/(?:embed|htmlembed|r))?\?[^\s'\"<>`\\]+",
        scan_text,
        re.I,
    ):
        unescaped_raw = html.unescape(iframe_url).strip()
        unescaped_head = re.split(r"[\s'\"<>`\\]", unescaped_raw.lstrip("'\"`"), maxsplit=1)[0]
        unescaped = _upgrade_http_to_https(unescaped_head.rstrip("),;]"))
        try:
            _extract_google_params(urllib.parse.urlsplit(unescaped).query)
        except ValueError:
            pass

    # 4. Raw Google calendar IDs in HTML/JS (skipping generic contact mailto:/@gmail.com emails outside calendar context)
    for cal_id in re.findall(
        r"['\"]([A-Za-z0-9._%+-]+@(?:group\.calendar|import\.calendar)\.google\.com)['\"]",
        scan_text,
    ):
        _add(_google_cal_id_to_ics(cal_id))
    for cal_id in re.findall(
        r"(?:googleCalendarId|calendarId)['\"]?\s*[:=]\s*['\"]([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})['\"]",
        scan_text,
        re.I,
    ):
        if not cal_id.lower().startswith("mailto:"):
            _add(_google_cal_id_to_ics(cal_id))

    return candidates


def _find_same_origin_calendar_subpages(page_url: str, body_text: str, limit: int = 3) -> list[str]:
    """Find up to *limit* same-origin HTML subpage URLs (<a> links or <iframe> embeds) likely to hold the school's calendar."""
    try:
        base_host = (urllib.parse.urlsplit(page_url).hostname or "").lower()
    except ValueError:
        return []
    norm_self = page_url.rstrip("/")
    links: list[str] = []
    seen: set[str] = {norm_self}

    def _try_add(raw_target: str, label_text: str = "") -> None:
        if len(links) >= limit:
            return
        cleaned = html.unescape((raw_target or "").strip())
        cleaned = re.split(r"['\"]\s*\+|\+\s*['\"]", cleaned, maxsplit=1)[0].strip()
        cleaned = re.sub(r"[?&][A-Za-z0-9_]+=$", "", cleaned).rstrip("?&")
        if not cleaned or cleaned.lower().startswith(("#", "javascript:", "mailto:", "tel:")):
            return
        combined = f"{cleaned.lower()} {label_text.lower()}"
        if not any(kw in combined for kw in ("school-calendar", "school_calendar", "calendar", "校曆", "校历", "行事曆", "行事历", "學年曆", "学年历")):
            return
        if any(bad in combined for bad in ("login", "eclass", "intranet", "webmail")):
            return
        try:
            abs_url = _upgrade_http_to_https(urllib.parse.urljoin(base_url, cleaned))
            parsed = urllib.parse.urlsplit(abs_url)
        except ValueError:
            return
        if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != base_host:
            return
        if parsed.path.lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".gif", ".doc", ".docx", ".xls", ".xlsx")):
            return
        clean_url = urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path, parsed.query, ""))
        if clean_url.rstrip("/") in seen:
            return
        seen.add(clean_url.rstrip("/"))
        links.append(clean_url)

    parsed_html = _parse_html_links(body_text)
    base_url = _effective_base_url(page_url, parsed_html.base_href)
    for src in parsed_html.iframes:
        _try_add(src, "")
    # Also catch inline JS document.write('<iframe src="calendar.htm?rnd=' + ts + '">')
    for m in re.finditer(r"<iframe[^>]+src\s*=\s*([\"'])(.*?)\1", body_text or "", re.I):
        _try_add(m.group(2), "")
    for href, anchor_txt in parsed_html.anchors:
        _try_add(href, anchor_txt)

    return links


def _filter_promising_script_urls(page_url: str, body_text: str, limit: int = 4) -> list[str]:
    """Select up to *limit* same-origin script URLs, skipping vendor libs and prioritizing calendar/site scripts."""
    try:
        base_host = (urllib.parse.urlsplit(page_url).hostname or "").lower()
    except ValueError:
        return []
    priority: list[str] = []
    regular: list[str] = []
    seen: set[str] = set()

    parsed_html = _parse_html_links(body_text)
    base_url = _effective_base_url(page_url, parsed_html.base_href)
    for src in parsed_html.scripts:
        try:
            abs_js = urllib.parse.urljoin(base_url, src.strip())
            parsed = urllib.parse.urlsplit(abs_js)
        except ValueError:
            continue
        if parsed.scheme.lower() not in ("http", "https") or (parsed.hostname or "").lower() != base_host:
            continue
        abs_js = _upgrade_http_to_https(abs_js)
        if abs_js in seen:
            continue
        low = abs_js.lower()
        if any(tok in low for tok in _VENDOR_JS_SKIP_TOKENS):
            continue
        if ("wp-content/plugins/" in low or "/modules/" in low) and not any(
            k in low for k in ("calendar", "fullcalendar", "event", "schedule", "timetable", "ical")
        ):
            continue
        seen.add(abs_js)
        if any(tok in low for tok in _PROMISING_JS_TOKENS):
            priority.append(abs_js)
        else:
            regular.append(abs_js)

    return (priority + regular)[:limit]


def _find_calendar_pdf_links(
    page_url: str,
    body_text: str,
    *,
    on_calendar_subpage: bool = False,
    limit: int = 2,
) -> list[str]:
    """Extract likely school-calendar PDF links from HTML while excluding unrelated notices/admissions."""
    scored: list[tuple[int, str]] = []
    seen: set[str] = set()

    parsed_html = _parse_html_links(body_text)
    base_url = _effective_base_url(page_url, parsed_html.base_href)
    for raw_href, anchor_txt in parsed_html.anchors:
        raw_href = (raw_href or "").strip()
        if not raw_href or raw_href.lower().startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        try:
            abs_url = _upgrade_http_to_https(urllib.parse.urljoin(base_url, raw_href))
            parsed = urllib.parse.urlsplit(abs_url)
        except ValueError:
            continue
        if parsed.scheme.lower() != "https":
            continue
        if not parsed.path.lower().endswith(".pdf"):
            continue

        decoded_path = urllib.parse.unquote(parsed.path)
        combined = f"{decoded_path} {anchor_txt}".lower()

        if any(bad in combined for bad in _CALENDAR_PDF_NOISE_TOKENS):
            continue

        has_cal_kw = any(k in combined for k in ("calendar", "校曆", "校历", "行事曆", "行事历", "學年曆", "学年历"))
        has_year_kw = bool(re.search(r"\b(?:202[4-9]|2[4-9]-2[5-9])\b", combined))
        if not has_cal_kw and not (on_calendar_subpage and has_year_kw):
            continue

        clean_url = urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path, parsed.query, ""))
        if clean_url in seen:
            continue
        seen.add(clean_url)

        score = 0
        if has_cal_kw:
            score += 4
        elif on_calendar_subpage and has_year_kw:
            score += 2
        if any(k in combined for k in ("student", "學生", "学生", "2026", "2027", "26-27", "25-26")):
            score += 2
        scored.append((score, clean_url))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [u for _, u in scored[:limit]]


def make_school_key(identifier: str) -> str:
    raw = (identifier or "").strip()
    canonical = raw
    try:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme and parsed.hostname:
            scheme = parsed.scheme.lower()
            host = parsed.hostname.strip().lower().rstrip(".")
            netloc = f"[{host}]" if ":" in host else host
            port = parsed.port
            if port is not None and not (
                (scheme in ("https", "webcals") and port == 443)
                or (scheme in ("http", "webcal") and port == 80)
            ):
                netloc = f"{netloc}:{port}"
            canonical = urllib.parse.urlunsplit((scheme, netloc, parsed.path, parsed.query, parsed.fragment))
        else:
            host = raw.lower()
            canonical = raw
    except ValueError:
        host = raw.lower()
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    host_slug = re.sub(r"[^a-z0-9]+", "-", host).strip("-")[:24] or "school"
    if any(host_slug == p.rstrip("-") or host_slug.startswith(p) for p in _RESERVED_SCHOOL_KEY_PREFIXES):
        host_slug = f"sch-{host_slug}"[:24].rstrip("-")
    return f"{host_slug}-{digest}"


def _build_www_fallback_url(url: str) -> str | None:
    """Return https://www.<host>... if *url* is a bare apex hostname eligible for www. fallback."""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host.startswith("www.") or "." not in host:
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    if parsed.username or parsed.password:
        return None
    netloc = f"www.{host}"
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, ""))


def _clean_school_title(raw_title: str) -> str:
    cleaned = re.sub(r"\s+", " ", html.unescape(raw_title or "")).strip()
    cleaned = re.sub(
        r"^(?:home(?:page)?|welcome|主頁|首頁)\s*[|\-–—:]\s*",
        "",
        cleaned,
        flags=re.I,
    ).strip()
    return cleaned[:64]
