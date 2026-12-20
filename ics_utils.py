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
    "mid-autumn",
    "假期",
    "放假",
    "公眾假期",
    "教師發展日",
    "補假",
)

_NON_HOLIDAY_SCHOOL_EVENT_RE = re.compile(
    r"\b(?:party|mass|service|assembly|celebration|fair|ceremony|concert|carnival|eve|rehearsal|competition)\b"
    r"|聯歡|联欢|崇拜|早會|早会|典禮|典礼|慶祝|庆祝|晚會|晚会|嘉年華|嘉年华|花市|升旗",
    re.I,
)

_EXPLICIT_HOLIDAY_RE = re.compile(
    r"\b(?:holiday|holidays|vacation|break|day\s+after|day\s+following|no\s+school|school\s+off|staff\s+development)\b"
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
    r"(?:[1-9]|1[0-4])\s*(?:[-–—~]|to|至)\s*(?:day\s*)?(?:[1-9]|1[0-4])|"
    r"(?:VIII|VII|VI|IV|IX|III|II|I|V|X)\s*(?:[-–—~]|to|至)\s*(?:day\s*)?(?:VIII|VII|VI|IV|IX|III|II|I|V|X)|"
    r"[A-H]\s*(?:[-–—~]|to|至)\s*(?:day\s*)?[A-H]"
    r")\b",
    re.I,
)
_PURE_CYCLE_MARKER_RE = re.compile(
    r"^(?:"
    r"(?:Cycle\s*\d*\s*[-:/]?\s*)?Day\s*(?:[1-9]|1[0-4]|VIII|VII|VI|IV|IX|III|II|I|V|X|[A-H])|"
    r"(?:C(?:ycle)?\s*)?\d{1,2}\s*[-/]\s*(?:VIII|VII|VI|IV|IX|III|II|I|V|X)"
    r")$",
    re.I,
)

NON_CYCLE_DAY_RE = re.compile(
    r"\b(?:sports\s*day|open\s*day|speech\s*day|swimming\s*gala|athletics|camp\s*day|picnic\s*day|"
    r"parents|holiday|day\s*after|day\s*following|term\s*\d+|semester\s*\d+|first\s*day|last\s*day|"
    r"student'?s?\s*day|orientation|graduation|exam(?:ination)?s?|uniform\s*test|mid-?term\s*test|"
    r"term\s*test|study\s*tour|retreat|rehearsal|festival)\b",
    re.I,
)

ROMAN_DAY_MAP: dict[str, int] = {
    "I": 1,
    "II": 2,
    "III": 3,
    "IV": 4,
    "V": 5,
    "VI": 6,
    "VII": 7,
    "VIII": 8,
    "IX": 9,
    "X": 10,
}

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

_RESERVED_SCHOOL_KEY_PREFIXES = ("snap-", "fork-", "offline-", "weekly-", "oddeven-", "demo-")
_BYDAY_MAP = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def get_tz(tz_name: str | None = None) -> timezone | ZoneInfo:
    name = (tz_name or os.getenv("TIMEZONE") or "Asia/Hong_Kong").strip()
    if name.startswith("/"):
        m_iana = re.search(r"([A-Za-z_]+/[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)?)$", name)
        name = m_iana.group(1) if m_iana else name.lstrip("/")
    name = WINDOWS_TZ_MAP.get(name.upper(), name)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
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
    """Extract fallback TZID -> fixed timezone offset map from VTIMEZONE blocks."""
    tz_map: dict[str, timezone] = {}
    in_vtz = False
    cur_tzid = ""
    cur_offset: timezone | None = None
    for raw_line in unfolded.split("\n"):
        line = raw_line.strip()
        up = line.upper()
        if up == "BEGIN:VTIMEZONE":
            in_vtz = True
            cur_tzid = ""
            cur_offset = None
            continue
        if up == "END:VTIMEZONE":
            if in_vtz and cur_tzid and cur_offset is not None:
                tz_map[cur_tzid.upper()] = cur_offset
            in_vtz = False
            continue
        if not in_vtz:
            continue
        split = _split_ics_prop(line)
        if not split:
            continue
        k, v = split
        ku = k.upper()
        if ku == "TZID":
            cur_tzid = v.strip().strip('"')
        elif ku == "TZOFFSETTO":
            parsed_off = _parse_tz_offset(v)
            if parsed_off is not None:
                cur_offset = parsed_off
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
    if vtz_map and up in vtz_map:
        return vtz_map[up]
    cand = cleaned
    if cand.startswith("/"):
        m_iana = re.search(r"([A-Za-z_]+/[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)?)$", cand)
        cand = m_iana.group(1) if m_iana else cand.lstrip("/")
    try:
        return ZoneInfo(cand)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return None


def _parse_ics_date_value(
    key_part: str,
    val_part: str,
    vtz_map: dict[str, timezone] | None = None,
) -> tuple[date | None, bool, bool]:
    """
    Parse an iCalendar DTSTART/DTEND value.
    Returns (local_date, is_all_day, is_local_midnight).
    """
    val = val_part.strip()
    key_up = key_part.upper()
    has_value_date = bool(re.search(r"(?:^|;)VALUE=DATE(?:;|$)", key_up))
    is_all_day = (has_value_date and "T" not in val.upper()) or bool(re.fullmatch(r"\d{8}", val))
    if is_all_day:
        m = re.match(r"(\d{4})(\d{2})(\d{2})", val)
        if not m:
            return None, True, True
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))), True, True
        except ValueError:
            return None, True, True

    m_dt = re.match(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", val, re.I)
    if not m_dt:
        return None, False, False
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
        elif tzid_raw and tzid_up not in {"ASIA/HONG_KONG", "HKT"}:
            src_tz = _resolve_source_tz(tzid_raw, vtz_map)
        else:
            src_tz = None
        if src_tz is not None:
            dt_src = datetime(base_d.year, base_d.month, base_d.day, ih, im, isec, tzinfo=src_tz)
            dt_local = dt_src.astimezone(get_tz())
            is_mid = dt_local.hour == 0 and dt_local.minute == 0 and dt_local.second == 0
            return dt_local.date(), False, is_mid
        is_mid = ih == 0 and im == 0 and isec == 0
        return base_d, False, is_mid
    except ValueError:
        return None, False, False


def _parse_ics_duration_days(raw_dur: str, is_all_day: bool) -> int | None:
    """Parse RFC 5545 DURATION into inclusive span in days."""
    s = (raw_dur or "").strip().upper()
    m = re.fullmatch(r"P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", s)
    if not m:
        return None
    weeks, days, hours, mins, secs = (int(g or 0) for g in m.groups())
    total_sec = (weeks * 7 + days) * 86400 + hours * 3600 + mins * 60 + secs
    if total_sec <= 0:
        return 1
    if is_all_day or total_sec % 86400 == 0:
        return max(1, total_sec // 86400)
    return max(1, (total_sec + 86399) // 86400)


def _expand_rrule_dates(
    start_d: date,
    rrule_str: str,
    win_start: date,
    win_end: date,
    *,
    max_instances: int = 400,
) -> list[date]:
    """Lightweight RFC 5545 RRULE expander (DAILY, WEEKLY, MONTHLY, YEARLY)."""
    parts: dict[str, str] = {}
    for item in (rrule_str or "").split(";"):
        if "=" in item:
            rk, rv = item.split("=", 1)
            parts[rk.strip().upper()] = rv.strip().upper()
    freq = parts.get("FREQ", "")
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        return [start_d]
    try:
        interval = max(1, int(parts.get("INTERVAL", "1")))
    except ValueError:
        interval = 1
    count_limit: int | None = None
    if "COUNT" in parts:
        try:
            count_limit = max(1, min(int(parts["COUNT"]), max_instances))
        except ValueError:
            pass
    until_d = win_end
    if "UNTIL" in parts:
        parsed_u, _, _ = _parse_ics_date_value("", parts["UNTIL"])
        if parsed_u is not None and parsed_u < until_d:
            until_d = parsed_u

    byday_raw = [b.strip() for b in parts.get("BYDAY", "").split(",") if b.strip()]
    byday_wds = [_BYDAY_MAP[b[-2:]] for b in byday_raw if b[-2:] in _BYDAY_MAP]

    emitted_total = 0
    results: list[date] = []

    def _emit(cand: date) -> bool:
        nonlocal emitted_total
        if cand < start_d:
            return True
        if cand > until_d or cand > win_end:
            return False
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
        while cur <= until_d and steps < 5000:
            steps += 1
            if not _emit(cur):
                break
            try:
                cur = cur + timedelta(days=interval)
            except OverflowError:
                break
    elif freq == "WEEKLY":
        wds = sorted(set(byday_wds)) if byday_wds else [start_d.weekday()]
        week_mon = start_d - timedelta(days=start_d.weekday())
        if week_mon < win_start - timedelta(days=7) and count_limit is None:
            weeks_diff = (win_start - week_mon).days // (7 * interval)
            week_mon = week_mon + timedelta(days=weeks_diff * 7 * interval)
        steps = 0
        stop = False
        while week_mon <= until_d and steps < 1000 and not stop:
            steps += 1
            for wd in wds:
                cand = week_mon + timedelta(days=wd)
                if not _emit(cand):
                    stop = True
                    break
            try:
                week_mon = week_mon + timedelta(days=7 * interval)
            except OverflowError:
                break
    elif freq == "MONTHLY":
        y, mo = start_d.year, start_d.month
        steps = 0
        while steps < 600:
            steps += 1
            max_day = calendar.monthrange(y, mo)[1]
            if start_d.day <= max_day:
                cand = date(y, mo, start_d.day)
                if not _emit(cand):
                    break
            mo += interval
            while mo > 12:
                mo -= 12
                y += 1
            if y > until_d.year + 1:
                break
    elif freq == "YEARLY":
        y = start_d.year
        steps = 0
        while y <= until_d.year and steps < 200:
            steps += 1
            max_day = calendar.monthrange(y, start_d.month)[1]
            if start_d.day <= max_day:
                cand = date(y, start_d.month, start_d.day)
                if not _emit(cand):
                    break
            y += interval

    return results


def parse_ics_events(raw_ics: str, min_date_iso: str | None = None) -> list[dict[str, str]]:
    """Parse RFC 5545 iCalendar (.ics) text into inclusive date ranges [{start, end, summary}]."""
    eff_min_iso = min_date_iso or (datetime.now(get_tz()).date() - timedelta(days=400)).isoformat()
    try:
        win_start = date.fromisoformat(eff_min_iso)
    except ValueError:
        win_start = datetime.now(get_tz()).date() - timedelta(days=400)
        eff_min_iso = win_start.isoformat()
    win_end = max(win_start + timedelta(days=550), datetime.now(get_tz()).date() + timedelta(days=550))

    normalized = (raw_ics or "").replace("\r\n", "\n").replace("\r", "\n")
    unfolded = re.sub(r"\n[ \t]", "", normalized)
    vtz_map = _parse_vtimezones(unfolded)

    # Line-anchored state machine ignoring any nested sub-components (VALARM, PARTICIPANT, VLOCATION...)
    raw_vevents: list[dict[str, Any]] = []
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
                cur_ev = {"status": "CONFIRMED", "summary": "", "uid": "", "dtstart": None, "dtend": None, "duration": "", "rrule": "", "exdates": set(), "recurrence_id": None}
            continue
        if up == "END:VEVENT" and nested_depth == 0:
            raw_vevents.append(cur_ev)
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
        elif k_upper == "DTSTART" or k_upper.startswith("DTSTART;"):
            cur_ev["dtstart"] = (k, v)
        elif k_upper == "DTEND" or k_upper.startswith("DTEND;"):
            cur_ev["dtend"] = (k, v)
        elif k_upper == "DURATION" or k_upper.startswith("DURATION;"):
            cur_ev["duration"] = v.strip()
        elif k_upper == "RRULE" or k_upper.startswith("RRULE;"):
            cur_ev["rrule"] = v.strip()
        elif k_upper == "EXDATE" or k_upper.startswith("EXDATE;"):
            for part in v.split(","):
                ex_d, _, _ = _parse_ics_date_value(k, part, vtz_map)
                if ex_d is not None:
                    cur_ev["exdates"].add(ex_d.isoformat())
        elif k_upper == "RECURRENCE-ID" or k_upper.startswith("RECURRENCE-ID;"):
            rec_d, _, _ = _parse_ics_date_value(k, v, vtz_map)
            if rec_d is not None:
                cur_ev["recurrence_id"] = rec_d.isoformat()

    # Collect UID + RECURRENCE-ID overrides/cancellations before expanding RRULE masters
    overridden_instances: set[tuple[str, str]] = set()
    for ev in raw_vevents:
        if ev["uid"] and ev["recurrence_id"]:
            overridden_instances.add((ev["uid"], ev["recurrence_id"]))

    results: list[dict[str, str]] = []
    for ev in raw_vevents:
        if ev["status"] == "CANCELLED" or not ev["summary"] or not ev["dtstart"]:
            continue
        start_d, start_all_day, _ = _parse_ics_date_value(*ev["dtstart"], vtz_map)
        if not start_d:
            continue

        span_days = 1
        if ev["dtend"]:
            end_d, end_all_day, end_is_midnight = _parse_ics_date_value(*ev["dtend"], vtz_map)
            if end_d:
                if ((start_all_day and end_all_day) or end_is_midnight) and end_d > start_d:
                    end_d = end_d - timedelta(days=1)
                elif end_d < start_d:
                    end_d = start_d
                span_days = (end_d - start_d).days + 1
        elif ev["duration"]:
            dur_days = _parse_ics_duration_days(ev["duration"], start_all_day)
            if dur_days is not None:
                span_days = dur_days

        if ev["rrule"] and not ev["recurrence_id"]:
            occ_dates = _expand_rrule_dates(start_d, ev["rrule"], win_start, win_end)
        else:
            occ_dates = [start_d]

        for occ_d in occ_dates:
            occ_iso = occ_d.isoformat()
            if occ_iso in ev["exdates"]:
                continue
            if ev["uid"] and not ev["recurrence_id"] and (ev["uid"], occ_iso) in overridden_instances:
                continue
            occ_end = occ_d + timedelta(days=span_days - 1)
            if occ_end.isoformat() < eff_min_iso:
                continue
            results.append({"start": occ_iso, "end": occ_end.isoformat(), "summary": ev["summary"]})

    results.sort(key=lambda x: (x["start"], x["end"], x["summary"]))
    return results


def _classify_event_tags(summary: str) -> list[str]:
    low = summary.lower()
    tags: list[str] = []
    is_compressed = any(kw in low for kw in COMPRESSED_KEYWORDS)
    if is_compressed:
        tags.append("compressed")
    has_holiday_kw = any(kw in low for kw in HOLIDAY_KEYWORDS) or bool(_EXPLICIT_HOLIDAY_RE.search(summary))
    if has_holiday_kw and not is_compressed:
        if _EXPLICIT_HOLIDAY_RE.search(summary) or not _NON_HOLIDAY_SCHOOL_EVENT_RE.search(summary):
            tags.append("holiday")
    if any(kw in low for kw in EXAM_KEYWORDS) or _EXAM_WORD_RE.search(low):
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
        if m_explicit and not NON_CYCLE_DAY_RE.search(summary):
            day_num = int(m_explicit.group(1))
            is_strong = True
        else:
            # Pattern 2: Roman numeral cycle markers such as '1-I', '12-VI', 'C1-IV', 'Day IV'
            m_roman_cycle = re.fullmatch(
                r"(?:C(?:ycle)?\s*)?\d{1,2}\s*[-/]\s*(VIII|VII|VI|IV|IX|III|II|I|V|X)",
                summary,
                re.I,
            )
            m_roman_day = re.match(
                r"^(?:Cycle\s*\d*\s*[-:/]?\s*)?Day\s*(VIII|VII|VI|IV|IX|III|II|I|V|X)\b",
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
    return bool(_PURE_CYCLE_MARKER_RE.fullmatch((summary or "").strip()))


def _build_event_ranges(
    events: list[dict[str, str]],
    *,
    exclude_pure_cycle_markers: bool = False,
) -> list[dict[str, Any]]:
    event_ranges: list[dict[str, Any]] = []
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
    """Linear O(N) HTML parser collecting <a>, <iframe>, and <script> references (ReDoS-safe)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[tuple[str, str]] = []
        self.iframes: list[str] = []
        self.scripts: list[str] = []
        self._cur_href: str | None = None
        self._cur_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "a" and "href" in attr_map:
            if self._cur_href is not None:
                self.anchors.append((self._cur_href, " ".join("".join(self._cur_text).split())))
            self._cur_href = attr_map["href"]
            self._cur_text = []
        elif t == "iframe" and attr_map.get("src"):
            self.iframes.append(attr_map["src"])
        elif t == "script" and attr_map.get("src"):
            self.scripts.append(attr_map["src"])

    def handle_data(self, data: str) -> None:
        if self._cur_href is not None:
            self._cur_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._cur_href is not None:
            self.anchors.append((self._cur_href, " ".join("".join(self._cur_text).split())))
            self._cur_href = None
            self._cur_text = []

    def close(self) -> None:
        super().close()
        if self._cur_href is not None:
            self.anchors.append((self._cur_href, " ".join("".join(self._cur_text).split())))
            self._cur_href = None
            self._cur_text = []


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
    padded = raw + "=" * (-len(raw) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="ignore").strip()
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
        u = html.unescape(url_str.strip().strip("'\"`")).rstrip("),;]")
        low = u.lower()
        if low.startswith("webcals://"):
            u = "https://" + u[len("webcals://"):]
        elif low.startswith("webcal://"):
            u = "https://" + u[len("webcal://"):]
        elif u.startswith("//"):
            u = "https:" + u
        elif low.startswith("http://"):
            u = "https://" + u[len("http://"):]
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
    # 1. If page_url itself is a Google Calendar embed URL (exact host match)
    if (
        page_host in {"calendar.google.com", "www.google.com"}
        and "/calendar/" in parsed_page.path.lower()
        and ("/embed" in parsed_page.path.lower() or "cid=" in parsed_page.query.lower())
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
    for raw_href, _ in parsed_html.anchors:
        href_clean = raw_href.strip()
        if re.search(r"\.ics(?:$|[?&#])", href_clean, re.I):
            _add(urllib.parse.urljoin(page_url, href_clean))

    # 3. Google Calendar embed iframes/links in HTML/JS
    for iframe_url in re.findall(
        r"(?:https?:)?//(?:calendar|www)\.google\.com/calendar/(?:u/\d+/)?(?:embed|r)\?[^\s'\"<>`\\]+",
        scan_text,
        re.I,
    ):
        unescaped = html.unescape(iframe_url).rstrip("),;]")
        if unescaped.startswith("//"):
            unescaped = "https:" + unescaped
        elif unescaped.lower().startswith("http://"):
            unescaped = "https://" + unescaped[len("http://"):]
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
        abs_url = urllib.parse.urljoin(page_url, cleaned)
        if abs_url.lower().startswith("http://"):
            abs_url = "https://" + abs_url[len("http://"):]
        try:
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
    for src in parsed_html.scripts:
        abs_js = urllib.parse.urljoin(page_url, src.strip())
        try:
            parsed = urllib.parse.urlsplit(abs_js)
        except ValueError:
            continue
        if parsed.scheme.lower() not in ("http", "https") or (parsed.hostname or "").lower() != base_host:
            continue
        if abs_js.lower().startswith("http://"):
            abs_js = "https://" + abs_js[len("http://"):]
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
    for raw_href, anchor_txt in parsed_html.anchors:
        raw_href = (raw_href or "").strip()
        if not raw_href or raw_href.lower().startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        abs_url = urllib.parse.urljoin(page_url, raw_href)
        if abs_url.lower().startswith("http://"):
            abs_url = "https://" + abs_url[len("http://"):]
        try:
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
    raw = (identifier or "").strip().lower()
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    try:
        parsed = urllib.parse.urlsplit(raw)
        host = (parsed.hostname or raw).lower()
    except ValueError:
        host = raw
    host_slug = re.sub(r"[^a-z0-9]+", "-", host).strip("-")[:24] or "school"
    if host_slug.startswith(_RESERVED_SCHOOL_KEY_PREFIXES):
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
