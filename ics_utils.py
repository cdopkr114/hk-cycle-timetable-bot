#!/usr/bin/env python3
"""
ics_utils.py
Pure, zero-network iCalendar (.ics) parsing, HK school cycle-day extraction,
and HTML/JS calendar link discovery helpers (extracted from schedule_engine.py
for cleaner modularity).
"""

from __future__ import annotations

import hashlib
import html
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
    r"student'?s?\s*day|orientation|graduation)\b",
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


def get_tz(tz_name: str | None = None) -> timezone | ZoneInfo:
    name = (tz_name or os.getenv("TIMEZONE") or "Asia/Hong_Kong").strip()
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=8), name="HKT")


def _unescape_ics_text(text: str) -> str:
    text = text.replace("\\n", " ").replace("\\N", " ")
    text = text.replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
    return re.sub(r"\s+", " ", text).strip()


def _parse_ics_date_value(key_part: str, val_part: str) -> tuple[date | None, bool, bool]:
    """
    Parse an iCalendar DTSTART/DTEND value.
    Returns (local_date, is_all_day, is_local_midnight).
    """
    val = val_part.strip()
    key_up = key_part.upper()
    is_all_day = "VALUE=DATE" in key_up or bool(re.fullmatch(r"\d{8}", val))
    if is_all_day:
        m = re.match(r"(\d{4})(\d{2})(\d{2})", val)
        if not m:
            return None, True, True
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))), True, True
        except ValueError:
            return None, True, True

    m_dt = re.match(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", val)
    if not m_dt:
        return None, False, False
    y, mo, d, hh, mm, ss, zflag = m_dt.groups()
    m_tz = re.search(r'TZID="?([^";:]+)"?', key_part, re.I)
    tzid_raw = m_tz.group(1).strip() if m_tz else ""
    tzid_up = tzid_raw.upper()
    is_utc_tz = (zflag == "Z") or tzid_up in {"UTC", "GMT", "ETC/UTC", "ETC/GMT", "GMT STANDARD TIME"}
    try:
        ih, im, isec = int(hh), int(mm), int(ss)
        roll_next = ih == 24 and im == 0 and isec == 0
        base_d = date(int(y), int(mo), int(d)) + (timedelta(days=1) if roll_next else timedelta(0))
        if roll_next:
            ih = 0
        if is_utc_tz:
            dt_utc = datetime(base_d.year, base_d.month, base_d.day, ih, im, isec, tzinfo=timezone.utc)
            dt_local = dt_utc.astimezone(get_tz())
            is_mid = dt_local.hour == 0 and dt_local.minute == 0 and dt_local.second == 0
            return dt_local.date(), False, is_mid
        if tzid_raw and tzid_up not in {"ASIA/HONG_KONG", "HKT", "CHINA STANDARD TIME"}:
            try:
                src_tz = ZoneInfo(tzid_raw)
                dt_src = datetime(base_d.year, base_d.month, base_d.day, ih, im, isec, tzinfo=src_tz)
                dt_local = dt_src.astimezone(get_tz())
                is_mid = dt_local.hour == 0 and dt_local.minute == 0 and dt_local.second == 0
                return dt_local.date(), False, is_mid
            except ZoneInfoNotFoundError:
                pass
        is_mid = ih == 0 and im == 0 and isec == 0
        return base_d, False, is_mid
    except ValueError:
        return None, False, False


def parse_ics_events(raw_ics: str, min_date_iso: str = "2025-09-01") -> list[dict[str, str]]:
    """Parse RFC 5545 iCalendar (.ics) text into inclusive date ranges [{start, end, summary}]."""
    unfolded = re.sub(r"\r?\n[ \t]", "", raw_ics)
    blocks = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", unfolded, re.S | re.I)
    results: list[dict[str, str]] = []
    for block in blocks:
        status = "CONFIRMED"
        summary = ""
        dtstart_raw: tuple[str, str] | None = None
        dtend_raw: tuple[str, str] | None = None
        in_valarm = False

        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or ":" not in line:
                continue
            k, v = line.split(":", 1)
            k_upper = k.upper()
            v_upper = v.strip().upper()
            if k_upper == "BEGIN" and v_upper == "VALARM":
                in_valarm = True
                continue
            if k_upper == "END" and v_upper == "VALARM":
                in_valarm = False
                continue
            if in_valarm:
                continue
            if k_upper == "STATUS":
                status = v_upper
            elif k_upper == "SUMMARY" or k_upper.startswith("SUMMARY;"):
                summary = _unescape_ics_text(v)
            elif k_upper == "DTSTART" or k_upper.startswith("DTSTART;"):
                dtstart_raw = (k, v)
            elif k_upper == "DTEND" or k_upper.startswith("DTEND;"):
                dtend_raw = (k, v)

        if status == "CANCELLED" or not summary or not dtstart_raw:
            continue

        start_d, start_all_day, _ = _parse_ics_date_value(*dtstart_raw)
        if not start_d:
            continue

        if dtend_raw:
            end_d, end_all_day, end_is_midnight = _parse_ics_date_value(*dtend_raw)
            if end_d:
                if ((start_all_day and end_all_day) or end_is_midnight) and end_d > start_d:
                    end_d = end_d - timedelta(days=1)
                elif end_d < start_d:
                    end_d = start_d
            else:
                end_d = start_d
        else:
            end_d = start_d

        if end_d.isoformat() < min_date_iso:
            continue

        results.append({"start": start_d.isoformat(), "end": end_d.isoformat(), "summary": summary})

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

        # Pattern 1: Explicit 'Day 1', 'Cycle Day 3', 'Cycle 2 Day 4' (excluding Sports Day / Exam Day etc.)
        m_explicit = re.match(r"^(?:Cycle\s*\d*\s*[-:/]?\s*)?Day\s*([1-9]|1[0-4])\b", summary, re.I)
        if m_explicit and not NON_CYCLE_DAY_RE.search(summary):
            day_num = int(m_explicit.group(1))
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
            )
            if m_roman_cycle:
                day_num = ROMAN_DAY_MAP.get(m_roman_cycle.group(1).upper())
            elif m_roman_day and not NON_CYCLE_DAY_RE.search(summary):
                day_num = ROMAN_DAY_MAP.get(m_roman_day.group(1).upper())
            elif m_letter_day and not NON_CYCLE_DAY_RE.search(summary):
                day_num = LETTER_DAY_MAP.get(m_letter_day.group(1).upper())
            else:
                if NON_CYCLE_DAY_RE.search(summary):
                    continue
                m = re.search(r"\bDay\s*([1-9]|1[0-4])\b", summary, re.I)
                if not m:
                    continue
                day_num = int(m.group(1))

        if day_num is None or not (1 <= day_num <= 14):
            continue
        cycle_days[d_cur.isoformat()] = day_num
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


def _google_cal_id_to_ics(cal_id: str) -> str:
    cleaned = urllib.parse.unquote(cal_id.strip())
    encoded = urllib.parse.quote(cleaned, safe="")
    return f"https://calendar.google.com/calendar/ical/{encoded}/public/basic.ics"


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
        u = html.unescape(url_str.strip().strip("'\""))
        if u.startswith("webcal://"):
            u = "https://" + u[len("webcal://"):]
        elif u.startswith("//"):
            u = "https:" + u
        elif u.startswith("http://"):
            u = "https://" + u[len("http://"):]
        if not u or u in seen:
            return
        try:
            validator(u, resolve_dns=False)
        except Exception:
            return
        seen.add(u)
        candidates.append(u)

    parsed_page = urllib.parse.urlsplit(page_url)
    page_netloc = parsed_page.netloc.lower()
    # 1. If page_url itself is a Google Calendar embed URL (both calendar.google.com and www.google.com)
    if (
        ("calendar.google.com" in page_netloc or "www.google.com" in page_netloc)
        and "/calendar/" in parsed_page.path.lower()
        and "/embed" in parsed_page.path.lower()
    ):
        qs = urllib.parse.parse_qs(parsed_page.query)
        for src in qs.get("src", []):
            _add(_google_cal_id_to_ics(src))

    # 2. Direct .ics or webcal:// links (absolute or relative href) in HTML/JS
    for raw_m in re.findall(r"(?:https?|webcal)://[^\s'\"<>]+?\.ics(?:\?[^\s'\"<>]*)?", body_text, re.I):
        _add(raw_m)
    for rel_ics in re.findall(r"href\s*=\s*['\"]([^'\"\s<>]+?\.ics(?:\?[^'\"\s<>]*)?)['\"]", body_text, re.I):
        _add(urllib.parse.urljoin(page_url, html.unescape(rel_ics)))

    # 3. Google Calendar embed iframes/links in HTML (supports calendar.google.com, www.google.com, /u/0/, //, http://)
    for iframe_url in re.findall(
        r"(?:https?:)?//(?:calendar|www)\.google\.com/calendar/(?:u/\d+/)?embed\?[^\s'\"<>]+",
        body_text,
        re.I,
    ):
        unescaped = html.unescape(iframe_url)
        if unescaped.startswith("//"):
            unescaped = "https:" + unescaped
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(unescaped).query)
        for src in qs.get("src", []):
            _add(_google_cal_id_to_ics(src))

    # 4. Raw Google calendar IDs in HTML/JS (skipping generic contact mailto:/@gmail.com emails outside calendar context)
    for cal_id in re.findall(
        r"['\"]([A-Za-z0-9._%+-]+@(?:group\.calendar|import\.calendar)\.google\.com)['\"]",
        body_text,
    ):
        _add(_google_cal_id_to_ics(cal_id))
    for cal_id in re.findall(
        r"(?:googleCalendarId|calendarId)\s*[:=]\s*['\"]([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})['\"]",
        body_text,
        re.I,
    ):
        if not cal_id.lower().startswith("mailto:"):
            _add(_google_cal_id_to_ics(cal_id))

    return candidates


def _find_same_origin_calendar_subpages(page_url: str, body_text: str, limit: int = 3) -> list[str]:
    """Find up to *limit* same-origin HTML subpage URLs (<a> links or <iframe> embeds) likely to hold the school's calendar."""
    base_host = (urllib.parse.urlsplit(page_url).hostname or "").lower()
    norm_self = page_url.rstrip("/")
    links: list[str] = []
    seen: set[str] = {norm_self}

    def _try_add(raw_target: str, label_text: str = "") -> None:
        if len(links) >= limit:
            return
        cleaned = html.unescape((raw_target or "").strip())
        # Strip inline JS string-concatenation tails such as: calendar.htm?rnd=' + ts + '
        cleaned = re.split(r"['\"]\s*\+|\+\s*['\"]", cleaned, maxsplit=1)[0].strip()
        cleaned = re.sub(r"[?&][A-Za-z0-9_]+=$", "", cleaned).rstrip("?&")
        if not cleaned or cleaned.startswith(("#", "javascript:", "mailto:", "tel:")):
            return
        combined = f"{cleaned.lower()} {label_text.lower()}"
        if not any(kw in combined for kw in ("school-calendar", "school_calendar", "calendar", "校曆", "校历", "行事曆", "行事历", "學年曆", "学年历")):
            return
        if any(bad in combined for bad in ("login", "eclass", "intranet", "webmail")):
            return
        abs_url = urllib.parse.urljoin(page_url, cleaned)
        if abs_url.startswith("http://"):
            abs_url = "https://" + abs_url[len("http://"):]
        parsed = urllib.parse.urlsplit(abs_url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != base_host:
            return
        clean_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
        if clean_url.lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".gif", ".doc", ".docx", ".xls", ".xlsx")):
            return
        if clean_url.rstrip("/") in seen:
            return
        seen.add(clean_url.rstrip("/"))
        links.append(clean_url)

    # 1. Same-origin <iframe> embeds (including JS document.write('<iframe src="calendar.htm?rnd=' + ts + '">'))
    for m in re.finditer(r"<iframe[^>]+src\s*=\s*([\"'])(.*?)\1", body_text, re.I):
        _try_add(m.group(2), "")

    # 2. Same-origin <a href="..."> navigation links
    for m in re.finditer(r"<a[^>]+href\s*=\s*['\"]([^'\"]+)['\"][^>]*>(.*?)</a>", body_text, re.I | re.S):
        anchor_txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(2))).strip()
        _try_add(m.group(1), anchor_txt)

    return links


def _filter_promising_script_urls(page_url: str, body_text: str, limit: int = 4) -> list[str]:
    """Select up to *limit* same-origin script URLs, skipping vendor libs and prioritizing calendar/site scripts."""
    base_host = (urllib.parse.urlsplit(page_url).hostname or "").lower()
    priority: list[str] = []
    regular: list[str] = []
    seen: set[str] = set()

    for src in re.findall(r"<script[^>]+src=['\"]([^'\"]+)['\"]", body_text, re.I):
        abs_js = urllib.parse.urljoin(page_url, html.unescape(src.strip()))
        parsed = urllib.parse.urlsplit(abs_js)
        if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() != base_host:
            continue
        if abs_js.startswith("http://"):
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

    for m in re.finditer(r"<a[^>]+href\s*=\s*['\"]([^'\"]+)['\"][^>]*>(.*?)</a>", body_text, re.I | re.S):
        raw_href = html.unescape((m.group(1) or "").strip())
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        abs_url = urllib.parse.urljoin(page_url, raw_href)
        if abs_url.startswith("http://"):
            abs_url = "https://" + abs_url[len("http://"):]
        parsed = urllib.parse.urlsplit(abs_url)
        if parsed.scheme != "https":
            continue
        if not parsed.path.lower().endswith(".pdf"):
            continue

        anchor_txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(2))).strip()
        decoded_path = urllib.parse.unquote(parsed.path)
        combined = f"{decoded_path} {anchor_txt}".lower()

        if any(bad in combined for bad in _CALENDAR_PDF_NOISE_TOKENS):
            continue

        has_cal_kw = any(k in combined for k in ("calendar", "校曆", "校历", "行事曆", "學年曆"))
        if not has_cal_kw:
            continue

        clean_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
        if clean_url in seen:
            continue
        seen.add(clean_url)

        score = 0
        if has_cal_kw:
            score += 4
        if any(k in combined for k in ("student", "學生", "2026", "2027", "26-27", "25-26")):
            score += 2
        scored.append((score, clean_url))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [u for _, u in scored[:limit]]


def make_school_key(identifier: str) -> str:
    raw = (identifier or "").strip().lower()
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    parsed = urllib.parse.urlsplit(raw)
    host = (parsed.hostname or raw).lower()
    host_slug = re.sub(r"[^a-z0-9]+", "-", host).strip("-")[:24] or "school"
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
