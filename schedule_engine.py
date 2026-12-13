#!/usr/bin/env python3
"""
schedule_engine.py
Dual-primary Hong Kong secondary school calendar & rotating cycle-day engine:
1. Public .ics / Google Calendar auto-discovery (with SSRF guard + 6h SQLite cache).
2. Co-primary Offline Cycle Calculator (built-in HK holidays + custom holidays/exams/compressed).
3. 1-Tap Typhoon / Black Rainstorm Day Calibration (overrides Day X from an anchor date
   on BOTH offline and .ics schools, with 1-click reset back to official .ics).
4. Backward-compatible single-JSON config mode preserved alongside multi-user SQLite mode.
"""

from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import os
import re
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from db import TimetableDB
from hk_holidays import (
    HIGHLIGHT_CHAIN_CODES,
    HK_PUBLIC_HOLIDAYS,
    build_auto_day_reminders,
    get_default_bell_schedule,
    lookup_subject_meta,
    merge_subject_metadata,
    normalize_subject_code_base,
)
from i18n import localize_event_text, normalize_lang, tr, weekday_name
from ssrf_guard import (
    MAX_ICS_BYTES,
    FetchBlockedError,
    SSRFBlockedError,
    safe_fetch_text,
    validate_public_https_url,
)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "examples" / "timetable.example.json"
CACHE_PATH = BASE_DIR / ".calendar_cache.json"

WEEKDAY_ZH = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]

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
    "christmas",
    "boxing day",
    "new year",
    "lunar new year",
    "good friday",
    "easter",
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
    "exam",
    "考試",
    "考试",
    "統測",
    "统测",
    "測驗週",
)


def get_tz(tz_name: str | None = None) -> timezone | ZoneInfo:
    name = (tz_name or os.getenv("TIMEZONE") or "Asia/Hong_Kong").strip()
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=8), name="HKT")


def get_local_now(tz_name: str | None = None) -> datetime:
    return datetime.now(get_tz(tz_name))


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    raw_path = config_path or os.getenv("TIMETABLE_CONFIG_PATH") or DEFAULT_CONFIG_PATH
    p = Path(raw_path)
    if not p.is_absolute():
        p = BASE_DIR / p
    return json.loads(p.read_text(encoding="utf-8"))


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
    is_all_day = "VALUE=DATE" in key_part.upper() or bool(re.fullmatch(r"\d{8}", val))
    if is_all_day:
        m = re.match(r"(\d{4})(\d{2})(\d{2})", val)
        if not m:
            return None, True, True
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))), True, True

    m_dt = re.match(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", val)
    if not m_dt:
        return None, False, False
    y, mo, d, hh, mm, ss, zflag = m_dt.groups()
    if zflag == "Z":
        dt_utc = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss), tzinfo=timezone.utc)
        dt_local = dt_utc.astimezone(get_tz())
        is_mid = dt_local.hour == 0 and dt_local.minute == 0 and dt_local.second == 0
        return dt_local.date(), False, is_mid
    is_mid = int(hh) == 0 and int(mm) == 0 and int(ss) == 0
    return date(int(y), int(mo), int(d)), False, is_mid


def parse_ics_events(raw_ics: str, min_date_iso: str = "2025-09-01") -> list[dict[str, str]]:
    """Parse RFC 5545 iCalendar (.ics) text into inclusive date ranges [{start, end, summary}]."""
    unfolded = re.sub(r"\r?\n[ \t]", "", raw_ics)
    blocks = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", unfolded, re.S)
    results: list[dict[str, str]] = []
    for block in blocks:
        status = "CONFIRMED"
        summary = ""
        dtstart_raw: tuple[str, str] | None = None
        dtend_raw: tuple[str, str] | None = None

        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or ":" not in line:
                continue
            k, v = line.split(":", 1)
            k_upper = k.upper()
            if k_upper == "STATUS":
                status = v.strip().upper()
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
    if any(kw in low for kw in COMPRESSED_KEYWORDS):
        tags.append("compressed")
    if any(kw in low for kw in HOLIDAY_KEYWORDS):
        tags.append("holiday")
    if any(kw in low for kw in EXAM_KEYWORDS):
        tags.append("exam")
    if not tags:
        tags.append("school_event")
    return tags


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


def _extract_cycle_days_from_events(events: list[dict[str, str]]) -> dict[str, int]:
    cycle_days: dict[str, int] = {}
    for ev in events:
        summary = ev["summary"].strip()
        day_num: int | None = None

        # Pattern 1: Explicit 'Day 1', 'Cycle Day 3', 'Cycle 2 Day 4'
        m_explicit = re.match(r"^(?:Cycle\s*\d*\s*[-:/]?\s*)?Day\s*([1-9]|1[0-4])\b", summary, re.I)
        if m_explicit:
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
        d_cur = date.fromisoformat(ev["start"])
        d_end = date.fromisoformat(ev["end"])
        while d_cur <= d_end:
            cycle_days[d_cur.isoformat()] = day_num
            d_cur += timedelta(days=1)
    return cycle_days


def _build_event_ranges(events: list[dict[str, str]]) -> list[dict[str, Any]]:
    event_ranges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for ev in events:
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


def _extract_candidate_ics_urls(page_url: str, body_text: str) -> list[str]:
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
            validate_public_https_url(u, resolve_dns=False)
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

    # 4. Raw Google calendar IDs in HTML/JS (e.g. FullCalendar googleCalendarId or group/import IDs)
    for cal_id in re.findall(
        r"['\"]([A-Za-z0-9._%+-]+@(?:group\.calendar|import\.calendar)\.google\.com|[^'\"\s]+@gmail\.com)['\"]",
        body_text,
    ):
        _add(_google_cal_id_to_ics(cal_id))
    for cal_id in re.findall(
        r"googleCalendarId\s*[:=]\s*['\"]([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})['\"]",
        body_text,
        re.I,
    ):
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
        if not any(kw in combined for kw in ("school-calendar", "school_calendar", "calendar", "校曆", "行事曆")):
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


def discover_school_ics(raw_url: str, *, include_partial: bool = False) -> dict[str, Any]:
    """
    Auto-discover public cycle & event .ics feeds from either:
    - a direct .ics URL
    - a Google Calendar embed URL
    - a school calendar webpage (HTML + up to 5 same-origin scripts + same-origin calendar subpages/iframes)
    Supports bare domains (auto-prepending https://) and automatic www. DNS fallback for HK schools
    whose DNS omits apex records, while enforcing strict SSRF validation on every network request.
    """
    url = (raw_url or "").strip()
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    elif "://" not in url and re.match(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/.*)?$", url):
        url = "https://" + url

    deadline = time.monotonic() + DISCOVER_TIME_BUDGET_SECONDS

    def _remaining_timeout(cap: int, min_needed: float = 1.5) -> int | None:
        rem = deadline - time.monotonic()
        if rem < min_needed:
            return None
        return max(2, min(cap, int(rem)))

    try:
        validate_public_https_url(url, resolve_dns=True)
        res = safe_fetch_text(url, timeout=8, max_bytes=MAX_ICS_BYTES)
    except (SSRFBlockedError, FetchBlockedError) as first_err:
        err_msg = str(first_err)
        can_try_www = isinstance(first_err, FetchBlockedError) or ("無法解析網域" in err_msg)
        www_url = _build_www_fallback_url(url) if can_try_www else None
        if not www_url:
            raise
        try:
            validate_public_https_url(www_url, resolve_dns=True)
            res = safe_fetch_text(www_url, timeout=8, max_bytes=MAX_ICS_BYTES)
        except SSRFBlockedError as second_err:
            if "無法解析網域" in str(second_err):
                orig_host = urllib.parse.urlsplit(url).hostname or url
                raise SSRFBlockedError(
                    f"無法解析網域 `{orig_host}`（已自動嘗試 `www.{orig_host}`），請檢查網址是否拼寫正確。"
                ) from second_err
            raise
        except FetchBlockedError:
            raise first_err

    final_url = res.final_url
    body = res.body

    # Case 1: URL directly returned an iCalendar feed
    if "BEGIN:VCALENDAR" in body[:500]:
        events = parse_ics_events(body)
        cycle_days = _extract_cycle_days_from_events(events)
        if not cycle_days:
            if include_partial and events:
                parsed = urllib.parse.urlsplit(final_url)
                host_label = parsed.hostname or "School"
                ev_ranges = _build_event_ranges(events)
                return {
                    "source_type": "ics_events",
                    "school_key": make_school_key(final_url),
                    "name_hint": host_label,
                    "calendar_page_url": final_url,
                    "cycle_ics_url": "",
                    "events_ics_url": final_url,
                    "cycle_length": 6,
                    "cycle_days_count": 0,
                    "events_count": len(ev_ranges),
                    "cycle_days": {},
                    "event_ranges": ev_ranges,
                }
            raise ValueError(
                "已成功讀取該 `.ics` 日曆檔，但裡面沒有標註 `Day 1–N` 循環日；"
                "若此連結僅含假期／活動，建議改用「📆 離線循環」或「🗓️ 單雙周」。"
            )
        cycle_len = max(cycle_days.values())
        parsed = urllib.parse.urlsplit(final_url)
        host_label = parsed.hostname or "School"
        return {
            "source_type": "ics_cycle",
            "school_key": make_school_key(final_url),
            "name_hint": host_label,
            "calendar_page_url": final_url,
            "cycle_ics_url": final_url,
            "events_ics_url": "",
            "cycle_length": max(2, cycle_len),
            "cycle_days_count": len(cycle_days),
            "events_count": 0,
            "cycle_days": cycle_days,
            "event_ranges": [],
        }

    candidates = _extract_candidate_ics_urls(final_url, body)
    calendar_pdfs = _find_calendar_pdf_links(final_url, body, on_calendar_subpage=False, limit=2)
    found_calendar_subpages: list[str] = []

    def _scan_promising_scripts(page_u: str, page_html: str, limit: int) -> None:
        for abs_js in _filter_promising_script_urls(page_u, page_html, limit=limit):
            if len(candidates) >= 2:
                break
            js_to = _remaining_timeout(4)
            if js_to is None:
                break
            try:
                js_res = safe_fetch_text(abs_js, timeout=js_to)
                for c in _extract_candidate_ics_urls(abs_js, js_res.body):
                    if c not in candidates:
                        candidates.append(c)
            except Exception:
                continue

    # Scan up to 4 promising same-origin external JS files (skipping jQuery/Bootstrap/vendor bundles)
    if len(candidates) < 2:
        _scan_promising_scripts(final_url, body, limit=4)

    # If user pasted a school homepage, follow up to 2 same-origin "School Calendar / 校曆表" subpages
    if not candidates:
        for sub_url in _find_same_origin_calendar_subpages(final_url, body, limit=2):
            sub_to = _remaining_timeout(5)
            if sub_to is None:
                break
            try:
                sub_res = safe_fetch_text(sub_url, timeout=sub_to)
            except Exception:
                continue
            if sub_res.final_url not in found_calendar_subpages:
                found_calendar_subpages.append(sub_res.final_url)
            for c in _extract_candidate_ics_urls(sub_res.final_url, sub_res.body):
                if c not in candidates:
                    candidates.append(c)
            for pdf_u in _find_calendar_pdf_links(sub_res.final_url, sub_res.body, on_calendar_subpage=True, limit=2):
                if pdf_u not in calendar_pdfs:
                    calendar_pdfs.append(pdf_u)
            if not candidates:
                _scan_promising_scripts(sub_res.final_url, sub_res.body, limit=2)
            if candidates:
                final_url = sub_res.final_url
                body = sub_res.body
                break

    if not candidates:
        if calendar_pdfs:
            pdf_lines = "\n".join(f"• {u}" for u in calendar_pdfs[:2])
            raise ValueError(
                f"已找到貴校官網的 PDF 校曆（非 `.ics` 訂閱源）：\n{pdf_lines}\n"
                "💡 建議下載該 PDF 後點下方 **「🏫 校曆庫 → 📋 校曆 Prompt」** 交給免費 AI 轉 JSON 建檔，或直接點 **「📆 離線循環」** 10 秒設定！"
            )
        if found_calendar_subpages:
            if include_partial:
                title_m = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
                page_title = _clean_school_title(title_m.group(1)) if title_m else ""
                parsed = urllib.parse.urlsplit(found_calendar_subpages[0])
                host_name = parsed.hostname or "School"
                return {
                    "source_type": "web_calendar",
                    "school_key": make_school_key(found_calendar_subpages[0]),
                    "name_hint": page_title or host_name,
                    "calendar_page_url": found_calendar_subpages[0],
                    "cycle_ics_url": "",
                    "events_ics_url": "",
                    "cycle_length": 6,
                    "cycle_days_count": 0,
                    "events_count": 0,
                    "cycle_days": {},
                    "event_ranges": [],
                }
            raise ValueError(
                f"已找到貴校校曆網頁（{found_calendar_subpages[0]}），但該頁採用網頁動態排版而非公開 `.ics` 訂閱源。\n"
                "💡 建議直接點下方 **「📆 離線循環」**（10 秒免官網設定），或把校曆截圖交給 **「🏫 校曆庫 → 📋 校曆 Prompt」** 建檔！"
            )
        raise ValueError(
            "在這個網頁沒有偵測到公開的 `.ics` 或 Google 日曆訂閱源（可能使用了內網登入、動態渲染或純 PDF 校曆）。"
        )

    probed: list[tuple[str, list[dict[str, str]], dict[str, int]]] = []
    for cand_url in candidates[:4]:
        try:
            feed = safe_fetch_text(cand_url, max_bytes=MAX_ICS_BYTES)
        except Exception:
            continue
        if "BEGIN:VCALENDAR" not in feed.body[:1000]:
            continue
        evs = parse_ics_events(feed.body)
        c_days = _extract_cycle_days_from_events(evs)
        # Guard against event-only calendars that happen to contain 1-2 stray "Day 1" events
        if len(evs) >= 10 and len(set(c_days.values())) < 2:
            c_days = {}
        probed.append((cand_url, evs, c_days))

    cycle_entries = [item for item in probed if item[2]]
    if not cycle_entries:
        total_events = sum(len(item[1]) for item in probed)
        if total_events > 0:
            if include_partial:
                non_empty = [item for item in probed if item[1]]
                school_specific = [item for item in non_empty if "holiday%40group.v.calendar.google.com" not in item[0].lower()]
                pick_pool = school_specific or non_empty
                ev_url, raw_evs, _ = max(pick_pool, key=lambda x: len(x[1]))
                ev_ranges = _build_event_ranges(raw_evs)
                title_m = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
                page_title = _clean_school_title(title_m.group(1)) if title_m else ""
                parsed = urllib.parse.urlsplit(final_url)
                host_name = parsed.hostname or "School"
                return {
                    "source_type": "ics_events",
                    "school_key": make_school_key(ev_url),
                    "name_hint": page_title or host_name,
                    "calendar_page_url": final_url,
                    "cycle_ics_url": "",
                    "events_ics_url": ev_url,
                    "cycle_length": 6,
                    "cycle_days_count": 0,
                    "events_count": len(ev_ranges),
                    "cycle_days": {},
                    "event_ranges": ev_ranges,
                }
            raise ValueError(
                f"已成功讀取貴校公開日曆（共 `{total_events}` 條活動／假期），但該日曆沒有標註 `Day 1–N` 循環日。"
            )
        raise ValueError(
            "找到了公開日曆連結，但裡面沒有包含 `Day 1–N` 循環日資料。"
        )

    cycle_ics_url, _, best_cycle_days = max(cycle_entries, key=lambda x: len(x[2]))
    events_ics_url = ""
    best_event_ranges: list[dict[str, Any]] = []
    other_entries = [item for item in probed if item[0] != cycle_ics_url and item[1]]
    if other_entries:
        # Prefer school-specific event feeds over Google's generic public holiday feed when both exist
        school_specific = [item for item in other_entries if "holiday%40group.v.calendar.google.com" not in item[0].lower()]
        pick_pool = school_specific or other_entries
        events_ics_url, raw_evs, _ = max(pick_pool, key=lambda x: len(x[1]))
        best_event_ranges = _build_event_ranges(raw_evs)

    title_m = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
    page_title = _clean_school_title(title_m.group(1)) if title_m else ""
    parsed = urllib.parse.urlsplit(final_url)
    host_name = parsed.hostname or "School"
    name_hint = page_title if page_title else host_name
    cycle_len = max(best_cycle_days.values())

    return {
        "source_type": "ics_cycle",
        "school_key": make_school_key(cycle_ics_url),
        "name_hint": name_hint,
        "calendar_page_url": final_url,
        "cycle_ics_url": cycle_ics_url,
        "events_ics_url": events_ics_url,
        "cycle_length": max(2, cycle_len),
        "cycle_days_count": len(best_cycle_days),
        "events_count": len(best_event_ranges),
        "cycle_days": best_cycle_days,
        "event_ranges": best_event_ranges,
    }


def normalize_week_parity(raw: str) -> str:
    """Normalize odd/even week labels such as 'A', 'Week A', '單周', 'Even' into 'A' or 'B'."""
    tok = re.sub(r"[\s_\-]+", "", (raw or "").strip().upper())
    tok = re.sub(r"^(?:WEEK|WK|周|週)", "", tok)
    if tok in {"A", "1", "ODD", "單", "單周", "單週", "单", "单周"}:
        return "A"
    if tok in {"B", "2", "EVEN", "雙", "雙周", "雙週", "双", "双周"}:
        return "B"
    raise ValueError(f"無法識別單雙周標記：{raw!r}（請填 Week A / Week B 或 單周 / 雙周）")


def format_cycle_slot_label(
    cycle_day: int | None,
    calendar_mode: str = "offline",
    lang: str = "zh-Hant",
) -> str:
    """Render localized slot label for cycle ('Day N'), weekly ('週一'/'Mon'), or odd/even ('Week A（週一）')."""
    if not cycle_day:
        return ""
    norm_lang = normalize_lang(lang)
    d_int = int(cycle_day)
    if calendar_mode == "weekly" and 1 <= d_int <= 5:
        return weekday_name(d_int - 1, norm_lang)
    if calendar_mode == "odd_even" and 1 <= d_int <= 10:
        idx = d_int - 1
        week_ch = "A" if idx < 5 else "B"
        wd_txt = weekday_name(idx % 5, norm_lang)
        return f"Week {week_ch} ({wd_txt})" if norm_lang == "en" else f"Week {week_ch}（{wd_txt}）"
    return f"Day {d_int}"


def sync_school_calendar(
    db: TimetableDB,
    school_key: str,
    *,
    force: bool = False,
    lang: str = "zh-Hant",
) -> dict[str, Any]:
    """Sync a school's public .ics feeds into SQLite cache (respecting TTL, graceful fallback)."""
    school = db.get_school(school_key)
    if school is None:
        return {
            "synced_at_ts": 0,
            "synced_at_local": tr(lang, "尚未設定學校", "School Not Set"),
            "cycle_days_count": 0,
            "event_ranges_count": 0,
            "cycle_days": {},
            "event_ranges": [],
            "live_ok": False,
            "last_error": tr(lang, "找不到學校資料", "School record not found"),
        }

    cached_days = school.get("cache_cycle_days") or {}
    cached_events = school.get("cache_events") or []
    ttl = int(school.get("cache_ttl_seconds") or 21600)
    now_ts = time.time()

    if school["calendar_mode"] in ("offline", "odd_even", "weekly"):
        mode_labels = {
            "offline": tr(lang, "離線循環推算引擎（免官網）", "Offline Cycle Engine"),
            "odd_even": tr(lang, "固定單雙周推算引擎（Week A / B）", "Fixed Odd/Even Engine (Week A / B)"),
            "weekly": tr(lang, "固定星期一至五（小學／固定週）", "Fixed Weekly Engine (Mon–Fri)"),
        }
        events_url = (school.get("events_ics_url") or "").strip()
        if not events_url:
            return {
                "synced_at_ts": school["synced_at_ts"],
                "synced_at_local": mode_labels[school["calendar_mode"]],
                "cycle_days_count": 0,
                "event_ranges_count": len(cached_events),
                "cycle_days": {},
                "event_ranges": cached_events,
                "live_ok": True,
                "last_error": "",
            }
        # Hybrid mode: offline/weekly/odd_even schedule + live official events/holidays .ics feed
        if (
            not force
            and school.get("synced_at_ts")
            and (now_ts - float(school["synced_at_ts"])) < ttl
            and cached_events
        ):
            return {
                "synced_at_ts": school["synced_at_ts"],
                "synced_at_local": school.get("synced_at_local") or tr(lang, "官網活動 .ics 快取", "Events .ics Cached"),
                "cycle_days_count": 0,
                "event_ranges_count": len(cached_events),
                "cycle_days": {},
                "event_ranges": cached_events,
                "live_ok": True,
                "last_error": "",
            }
        try:
            ev_res = safe_fetch_text(events_url, max_bytes=MAX_ICS_BYTES)
            ev_ranges = _build_event_ranges(parse_ics_events(ev_res.body))
            if not ev_ranges and cached_events:
                ev_ranges = cached_events
            synced_local = get_local_now().strftime("%Y-%m-%d %H:%M HKT")
            db.update_school_cache(
                school_key,
                cycle_days={},
                event_ranges=ev_ranges,
                synced_at_ts=now_ts,
                synced_at_local=synced_local,
                last_error="",
            )
            return {
                "synced_at_ts": now_ts,
                "synced_at_local": synced_local,
                "cycle_days_count": 0,
                "event_ranges_count": len(ev_ranges),
                "cycle_days": {},
                "event_ranges": ev_ranges,
                "live_ok": True,
                "last_error": "",
            }
        except Exception as err:
            return {
                "synced_at_ts": float(school.get("synced_at_ts") or 0),
                "synced_at_local": school.get("synced_at_local") or mode_labels[school["calendar_mode"]],
                "cycle_days_count": 0,
                "event_ranges_count": len(cached_events),
                "cycle_days": {},
                "event_ranges": cached_events,
                "live_ok": False,
                "last_error": str(err)[:160],
            }

    if school["calendar_mode"] == "snapshot":
        return {
            "synced_at_ts": school["synced_at_ts"],
            "synced_at_local": school.get("synced_at_local") or tr(lang, "校曆版本快照", "Calendar Snapshot"),
            "cycle_days_count": len(cached_days),
            "event_ranges_count": len(cached_events),
            "cycle_days": cached_days,
            "event_ranges": cached_events,
            "live_ok": True,
            "last_error": "",
        }

    if (
        not force
        and school.get("synced_at_ts")
        and (now_ts - float(school["synced_at_ts"])) < ttl
        and cached_days
    ):
        return {
            "synced_at_ts": school["synced_at_ts"],
            "synced_at_local": school.get("synced_at_local") or tr(lang, "快取中", "Cached"),
            "cycle_days_count": len(cached_days),
            "event_ranges_count": len(cached_events),
            "cycle_days": cached_days,
            "event_ranges": cached_events,
            "live_ok": True,
            "last_error": "",
        }

    cycle_url = (school.get("cycle_ics_url") or "").strip()
    events_url = (school.get("events_ics_url") or "").strip()
    if not cycle_url:
        return {
            "synced_at_ts": school["synced_at_ts"],
            "synced_at_local": school.get("synced_at_local") or "未配置 .ics",
            "cycle_days_count": len(cached_days),
            "event_ranges_count": len(cached_events),
            "cycle_days": cached_days,
            "event_ranges": cached_events,
            "live_ok": False,
            "last_error": "尚未設定循環日 .ics 連結",
        }

    try:
        cycle_res = safe_fetch_text(cycle_url, max_bytes=MAX_ICS_BYTES)
        cycle_days = _extract_cycle_days_from_events(parse_ics_events(cycle_res.body))
        if not cycle_days and cached_days:
            cycle_days = cached_days

        event_ranges = cached_events
        if events_url:
            ev_res = safe_fetch_text(events_url, max_bytes=MAX_ICS_BYTES)
            event_ranges = _build_event_ranges(parse_ics_events(ev_res.body))

        synced_local = get_local_now().strftime("%Y-%m-%d %H:%M HKT")
        db.update_school_cache(
            school_key,
            cycle_days=cycle_days,
            event_ranges=event_ranges,
            synced_at_ts=now_ts,
            synced_at_local=synced_local,
            last_error="",
        )
        return {
            "synced_at_ts": now_ts,
            "synced_at_local": synced_local,
            "cycle_days_count": len(cycle_days),
            "event_ranges_count": len(event_ranges),
            "cycle_days": cycle_days,
            "event_ranges": event_ranges,
            "live_ok": True,
            "last_error": "",
        }
    except Exception as err:
        err_msg = str(err)[:160]
        if cached_days:
            db.update_school_cache(
                school_key,
                cycle_days=cached_days,
                event_ranges=cached_events,
                synced_at_ts=float(school.get("synced_at_ts") or 0),
                synced_at_local=school.get("synced_at_local") or "離線快取",
                last_error=err_msg,
            )
        return {
            "synced_at_ts": float(school.get("synced_at_ts") or 0),
            "synced_at_local": school.get("synced_at_local") or "同步失敗",
            "cycle_days_count": len(cached_days),
            "event_ranges_count": len(cached_events),
            "cycle_days": cached_days,
            "event_ranges": cached_events,
            "live_ok": False,
            "last_error": err_msg,
        }


# ---------- Co-primary Offline Cycle Engine & Typhoon Calibration ----------


def parse_flexible_date(raw: str) -> date:
    """Parse YYYY-MM-DD, YYYY/MM/DD, or unpadded YYYY-M-D strings safely."""
    s = (raw or "").strip()
    m = re.fullmatch(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if not m:
        raise ValueError(f"日期格式無效：{raw!r}（請使用 YYYY-MM-DD，例如 2026-09-02）")
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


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
    tokens = [t.strip() for t in re.split(r"[,;\n]+", text) if t.strip()]
    for tok in tokens:
        m = re.match(
            r"^(\d{4}[-/]\d{1,2}[-/]\d{1,2})\s*(?:\.\.|~|至|to|-)\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2})(?:\s+(.*))?$",
            tok,
            re.I,
        )
        if m:
            d1 = parse_flexible_date(m.group(1))
            d2 = parse_flexible_date(m.group(2))
            if d2 < d1:
                d1, d2 = d2, d1
            lbl = (m.group(3) or default_label).strip()
            items.append({"start": d1.isoformat(), "end": d2.isoformat(), "label": lbl})
            continue
        m_single = re.match(r"^(\d{4}[-/]\d{1,2}[-/]\d{1,2})(?:\s+(.*))?$", tok)
        if m_single:
            d1 = parse_flexible_date(m_single.group(1))
            lbl = (m_single.group(2) or default_label).strip()
            items.append({"start": d1.isoformat(), "end": d1.isoformat(), "label": lbl})
            continue
        if strict:
            raise ValueError(f"未能識別日期格式：{tok!r}（請填完整年份 YYYY-MM-DD，區間用 .. 連接）")
    return items


def expand_date_ranges(ranges: list[dict[str, str]], max_days_per_range: int = 60) -> list[str]:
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
            cur += timedelta(days=1)
            steps += 1
    return sorted(dates)


def _build_date_lookup(ranges: list[dict[str, str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in ranges:
        try:
            cur = date.fromisoformat(r["start"])
            end = date.fromisoformat(r["end"])
        except Exception:
            continue
        lbl = str(r.get("label") or "").strip()
        while cur <= end:
            out.setdefault(cur.isoformat(), [])
            if lbl and lbl not in out[cur.isoformat()]:
                out[cur.isoformat()].append(lbl)
            cur += timedelta(days=1)
    return out


def _prepare_calendar_context(
    target_date: date,
    offline_cfg: dict[str, Any],
    calibration: dict[str, Any] | None = None,
    *,
    ics_events: list[dict[str, Any]] | None = None,
) -> tuple[Any, list[str], set[str]]:
    """
    Build shared school-day predicate and compute (events, tags) for *target_date*.
    Reused by both rotating cycle-day and fixed odd/even week engines.
    """
    school_weekdays = set(offline_cfg.get("school_weekdays") or [0, 1, 2, 3, 4])
    use_hk_holidays = bool(offline_cfg.get("use_hk_holidays", True))
    holiday_ranges = list(offline_cfg.get("holidays") or [])
    if use_hk_holidays:
        holiday_ranges = HK_PUBLIC_HOLIDAYS + holiday_ranges

    holiday_map = _build_date_lookup(holiday_ranges)
    exam_map = _build_date_lookup(list(offline_cfg.get("exams") or []))
    compressed_map = _build_date_lookup(list(offline_cfg.get("compressed") or []))
    suspended_set = set((calibration or {}).get("suspended_dates") or [])

    ics_holiday_dates: set[str] = set()
    ics_exam_dates: set[str] = set()
    ics_compressed_dates: set[str] = set()
    ics_event_map: dict[str, list[str]] = {}
    for ev in ics_events or []:
        try:
            cur = date.fromisoformat(ev["start"])
            end = date.fromisoformat(ev["end"])
        except Exception:
            continue
        ev_tags = set(ev.get("tags") or [])
        while cur <= end:
            iso_c = cur.isoformat()
            ics_event_map.setdefault(iso_c, []).append(ev["summary"])
            if "holiday" in ev_tags:
                ics_holiday_dates.add(iso_c)
            if "exam" in ev_tags:
                ics_exam_dates.add(iso_c)
            if "compressed" in ev_tags:
                ics_compressed_dates.add(iso_c)
            cur += timedelta(days=1)

    def _is_school_day(d: date) -> bool:
        iso_d = d.isoformat()
        if d.weekday() not in school_weekdays:
            return False
        if iso_d in holiday_map or iso_d in ics_holiday_dates:
            return False
        if iso_d in exam_map or iso_d in ics_exam_dates:
            return False
        if iso_d in suspended_set:
            return False
        return True

    target_iso = target_date.isoformat()
    events: list[str] = []
    tags: set[str] = set()

    if target_iso in suspended_set:
        events.append("🌀 颱風／黑雨／特別停課校準日")
        tags.add("holiday")
    if target_iso in holiday_map:
        events.extend(holiday_map[target_iso])
        tags.add("holiday")
    if target_iso in exam_map:
        events.extend(exam_map[target_iso])
        tags.add("exam")
    if target_iso in compressed_map:
        events.extend(compressed_map[target_iso])
        tags.add("compressed")
    if target_iso in ics_event_map:
        for s in ics_event_map[target_iso]:
            if s not in events:
                events.append(s)
    if target_iso in ics_holiday_dates:
        tags.add("holiday")
    if target_iso in ics_exam_dates:
        tags.add("exam")
    if target_iso in ics_compressed_dates:
        tags.add("compressed")

    return _is_school_day, events, tags


def compute_offline_cycle_day(
    target_date: date,
    offline_cfg: dict[str, Any],
    calibration: dict[str, Any] | None = None,
    *,
    ics_events: list[dict[str, Any]] | None = None,
) -> tuple[int | None, list[str], set[str]]:
    """
    Deterministically compute (cycle_day, events, tags) for *target_date* using an
    anchor date/day, weekends, optional HK public holidays, custom holidays/exams/compressed
    dates, and optional Typhoon/Black Rainstorm calibration.
    """
    cycle_len = int((calibration or {}).get("cycle_length") or offline_cfg.get("cycle_length") or 6)
    cycle_len = max(2, min(cycle_len, 14))
    _is_school_day, events, tags = _prepare_calendar_context(
        target_date,
        offline_cfg,
        calibration=calibration,
        ics_events=ics_events,
    )

    if not _is_school_day(target_date):
        return None, events, tags

    # Pick anchor: calibration takes precedence on or after calibration anchor_date
    anchor_str = offline_cfg.get("anchor_date")
    anchor_day = offline_cfg.get("anchor_day")
    if calibration and calibration.get("anchor_date") and calibration.get("anchor_day"):
        cal_anchor_d = date.fromisoformat(calibration["anchor_date"])
        if target_date >= cal_anchor_d or not anchor_str:
            anchor_str = calibration["anchor_date"]
            anchor_day = calibration["anchor_day"]

    if not anchor_str or not anchor_day:
        return None, events, tags

    anchor_d = date.fromisoformat(str(anchor_str))
    anchor_day_int = int(anchor_day)

    # Guard excessive lookback/lookahead > 420 days
    if abs((target_date - anchor_d).days) > 420:
        return None, events, tags

    # If anchor_d itself falls on a weekend/holiday/non-school day, align anchor_day_int
    # to the very first valid school day on or after anchor_d so Monday doesn't skip ahead +1.
    effective_anchor = anchor_d
    if not _is_school_day(effective_anchor):
        found_effective = False
        for off in range(1, 61):
            cand = anchor_d + timedelta(days=off)
            if _is_school_day(cand):
                effective_anchor = cand
                found_effective = True
                break
        if not found_effective:
            return None, events, tags

    steps = 0
    if target_date > effective_anchor:
        cur = effective_anchor + timedelta(days=1)
        while cur <= target_date:
            if _is_school_day(cur):
                steps += 1
            cur += timedelta(days=1)
    elif target_date < effective_anchor:
        cur = effective_anchor - timedelta(days=1)
        while cur >= target_date:
            if _is_school_day(cur):
                steps -= 1
            cur -= timedelta(days=1)

    computed_day = ((anchor_day_int - 1 + steps) % cycle_len) + 1
    return computed_day, events, tags


def compute_odd_even_day(
    target_date: date,
    offline_cfg: dict[str, Any],
    calibration: dict[str, Any] | None = None,
    *,
    ics_events: list[dict[str, Any]] | None = None,
) -> tuple[int | None, list[str], set[str]]:
    """
    Compute fixed Odd/Even Week slot (1..5 = Week A Mon..Fri, 6..10 = Week B Mon..Fri).
    Mid-week holidays return None WITHOUT shifting subsequent weekdays' slots.
    """
    _is_school_day, events, tags = _prepare_calendar_context(
        target_date,
        offline_cfg,
        calibration=calibration,
        ics_events=ics_events,
    )
    if not _is_school_day(target_date):
        return None, events, tags

    anchor_str = offline_cfg.get("anchor_date")
    anchor_week = offline_cfg.get("anchor_week")
    if not anchor_week and offline_cfg.get("anchor_day"):
        d_int = int(offline_cfg["anchor_day"])
        anchor_week = "A" if d_int <= 5 else "B"

    if calibration and calibration.get("anchor_date"):
        cal_anchor_d = date.fromisoformat(str(calibration["anchor_date"]))
        if target_date >= cal_anchor_d or not anchor_str:
            anchor_str = calibration["anchor_date"]
            if calibration.get("anchor_week"):
                anchor_week = calibration["anchor_week"]
            elif calibration.get("anchor_day"):
                anchor_week = "A" if int(calibration["anchor_day"]) <= 5 else "B"

    if not anchor_str or not anchor_week:
        return None, events, tags

    anchor_d = date.fromisoformat(str(anchor_str))
    if abs((target_date - anchor_d).days) > 420:
        return None, events, tags

    parity = normalize_week_parity(str(anchor_week))
    anchor_monday = anchor_d - timedelta(days=anchor_d.weekday())
    target_monday = target_date - timedelta(days=target_date.weekday())
    week_diff = (target_monday - anchor_monday).days // 7
    cur_week_idx = ((0 if parity == "A" else 1) + week_diff) % 2
    if target_date.weekday() >= 5:
        return None, events, tags
    slot = cur_week_idx * 5 + target_date.weekday() + 1
    return slot, events, tags


def compute_weekly_day(
    target_date: date,
    offline_cfg: dict[str, Any],
    calibration: dict[str, Any] | None = None,
    *,
    ics_events: list[dict[str, Any]] | None = None,
) -> tuple[int | None, list[str], set[str]]:
    """
    Compute fixed Monday-Friday weekly slot (1=Mon .. 5=Fri), ideal for Hong Kong primary schools
    and fixed-week secondary schools. Mid-week holidays never shift subsequent weekdays.
    """
    _is_school_day, events, tags = _prepare_calendar_context(
        target_date,
        offline_cfg,
        calibration=calibration,
        ics_events=ics_events,
    )
    if not _is_school_day(target_date) or target_date.weekday() >= 5:
        return None, events, tags
    return target_date.weekday() + 1, events, tags


# ---------- Legacy & Unified Runtime Schedule Resolution ----------


def _load_legacy_cache() -> dict[str, Any] | None:
    if not CACHE_PATH.exists():
        return None
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "cycle_days" in data and "event_ranges" in data:
            return data
    except Exception:
        pass
    return None


def sync_calendar(config: dict[str, Any], force: bool = False) -> dict[str, Any]:
    """Backward-compatible single-JSON .ics sync (for standalone CLI / example config)."""
    school_cfg = config.get("school") or {}
    ttl = int(school_cfg.get("cache_ttl_seconds") or 21600)
    existing = _load_legacy_cache()
    now_ts = time.time()

    if (
        not force
        and existing
        and isinstance(existing.get("synced_at_ts"), (int, float))
        and (now_ts - float(existing["synced_at_ts"])) < ttl
        and existing.get("cycle_days")
    ):
        return existing

    cycle_url = str(school_cfg.get("cycle_ics_url") or "").strip()
    events_url = str(school_cfg.get("events_ics_url") or "").strip()
    if not cycle_url or "example_" in cycle_url or "example.edu.hk" in str(school_cfg.get("calendar_page_url", "")):
        return {
            "synced_at_ts": now_ts,
            "synced_at_local": "示例配置模式",
            "cycle_days_count": 0,
            "event_ranges_count": 0,
            "cycle_days": {},
            "event_ranges": [],
            "live_ok": False,
            "last_error": "示例模式",
        }

    try:
        cycle_raw = safe_fetch_text(cycle_url, max_bytes=MAX_ICS_BYTES).body
        cycle_days = _extract_cycle_days_from_events(parse_ics_events(cycle_raw))
        event_ranges = _build_event_ranges(
            parse_ics_events(safe_fetch_text(events_url, max_bytes=MAX_ICS_BYTES).body)
        ) if events_url else []
        now_local = get_local_now()
        payload = {
            "synced_at_ts": now_ts,
            "synced_at_local": now_local.strftime("%Y-%m-%d %H:%M HKT"),
            "cycle_days_count": len(cycle_days),
            "event_ranges_count": len(event_ranges),
            "cycle_days": cycle_days,
            "event_ranges": event_ranges,
            "live_ok": True,
        }
        tmp = CACHE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CACHE_PATH)
        return payload
    except Exception as err:
        if existing:
            fb = dict(existing)
            fb["live_ok"] = False
            fb["last_error"] = str(err)[:160]
            return fb
        return {
            "synced_at_ts": 0,
            "synced_at_local": "尚未同步成功",
            "cycle_days_count": 0,
            "event_ranges_count": 0,
            "cycle_days": {},
            "event_ranges": [],
            "live_ok": False,
            "last_error": str(err)[:160],
        }


def _resolve_lessons(config: dict[str, Any], cycle_day: int, compressed: bool) -> list[dict[str, Any]]:
    raw_items = (config.get("cycle_days") or {}).get(str(cycle_day)) or []
    bell = config.get("bell_schedule") or {}
    cmp_periods = ((bell.get("compressed") or {}).get("periods")) or {}
    reg_periods = ((bell.get("regular") or {}).get("periods")) or {}
    use_compressed_times = bool(compressed and cmp_periods)
    times = cmp_periods if use_compressed_times else reg_periods

    resolved: list[dict[str, Any]] = []
    for item in raw_items:
        p = int(item["period"])
        time_val = (
            str(times.get(str(p), ""))
            if use_compressed_times
            else str(times.get(str(p), item.get("time", "")))
        )
        resolved.append(
            {
                "period": p,
                "time": time_val,
                "subject": str(item["subject"]),
                "teacher": str(item.get("teacher", "")),
                "room": str(item.get("room", "")),
                "note": str(item.get("note", "")),
            }
        )
    resolved.sort(key=lambda x: x["period"])
    return resolved


def get_day_info(
    config: dict[str, Any],
    target: date | str,
    cal: dict[str, Any] | None = None,
) -> dict[str, Any]:
    d = date.fromisoformat(target) if isinstance(target, str) else target
    iso = d.isoformat()
    school_cfg = config.get("school") or {}
    calendar_mode = school_cfg.get("calendar_mode", "ics")
    offline_cfg = config.get("offline_config") or {}
    calibration = config.get("calibration")
    cal_data = cal if cal is not None else sync_calendar(config, force=False)
    event_ranges = cal_data.get("event_ranges") or []

    cal_suspended = set((calibration or {}).get("suspended_dates") or [])
    is_cal_suspended = iso in cal_suspended
    is_cal_active = bool(
        calibration
        and calibration.get("anchor_date")
        and d >= date.fromisoformat(str(calibration["anchor_date"]))
    )

    calibration_applied = False
    if calendar_mode == "weekly":
        cycle_day, events, tags = compute_weekly_day(
            d,
            offline_cfg,
            calibration=calibration,
            ics_events=event_ranges,
        )
        calibration_applied = bool(is_cal_suspended)
    elif calendar_mode == "odd_even":
        cycle_day, events, tags = compute_odd_even_day(
            d,
            offline_cfg,
            calibration=calibration,
            ics_events=event_ranges,
        )
        calibration_applied = bool(is_cal_active or is_cal_suspended)
    elif calendar_mode == "offline":
        cycle_day, events, tags = compute_offline_cycle_day(
            d,
            offline_cfg,
            calibration=calibration,
            ics_events=event_ranges,
        )
        calibration_applied = bool(is_cal_active or is_cal_suspended)
    elif calendar_mode == "snapshot":
        if is_cal_suspended or is_cal_active:
            if offline_cfg.get("anchor_week") or (calibration and calibration.get("anchor_week")):
                cycle_day, events, tags = compute_odd_even_day(
                    d,
                    offline_cfg,
                    calibration=calibration,
                    ics_events=event_ranges,
                )
            else:
                cycle_day, events, tags = compute_offline_cycle_day(
                    d,
                    {
                        "cycle_length": school_cfg.get("cycle_length") or len(config.get("cycle_days") or {}) or 6,
                        "use_hk_holidays": not bool(event_ranges),
                        "school_weekdays": [0, 1, 2, 3, 4],
                        "holidays": offline_cfg.get("holidays") or [],
                        "exams": offline_cfg.get("exams") or [],
                        "compressed": offline_cfg.get("compressed") or [],
                    },
                    calibration=calibration,
                    ics_events=event_ranges,
                )
            calibration_applied = True
        else:
            cycle_days = cal_data.get("cycle_days") or {}
            if cycle_days:
                cycle_day = cycle_days.get(iso)
                events = []
                tags = set()
                for ev in event_ranges:
                    if ev["start"] <= iso <= ev["end"]:
                        events.append(ev["summary"])
                        tags.update(ev.get("tags") or [])
            elif offline_cfg.get("anchor_week"):
                cycle_day, events, tags = compute_odd_even_day(
                    d,
                    offline_cfg,
                    calibration=None,
                    ics_events=event_ranges,
                )
            else:
                cycle_day, events, tags = compute_offline_cycle_day(
                    d,
                    offline_cfg,
                    calibration=None,
                    ics_events=event_ranges,
                )
    elif is_cal_suspended or is_cal_active:
        # Typhoon / Black Rain manual calibration overrides .ics on suspended_dates and from anchor_date onward
        cycle_day, events, tags = compute_offline_cycle_day(
            d,
            {
                "cycle_length": school_cfg.get("cycle_length") or len(config.get("cycle_days") or {}) or 6,
                "use_hk_holidays": not bool(event_ranges),
                "school_weekdays": [0, 1, 2, 3, 4],
            },
            calibration=calibration,
            ics_events=event_ranges,
        )
        calibration_applied = True
    else:
        cycle_days = cal_data.get("cycle_days") or {}
        cycle_day = cycle_days.get(iso)
        events = []
        tags = set()
        for ev in event_ranges:
            if ev["start"] <= iso <= ev["end"]:
                events.append(ev["summary"])
                tags.update(ev.get("tags") or [])

    lang = normalize_lang(config.get("language"))
    is_weekend = d.weekday() >= 5
    is_holiday = "holiday" in tags
    is_compressed = "compressed" in tags
    is_exam = "exam" in tags
    lessons = _resolve_lessons(config, cycle_day, is_compressed) if cycle_day else []
    saved_tip = (config.get("day_tips") or {}).get(str(cycle_day), "") if cycle_day else ""
    tip = saved_tip or (build_auto_day_reminders(lessons, lang=lang) if lessons else "")
    loc_events = [localize_event_text(ev, lang) for ev in events]

    return {
        "date": iso,
        "weekday": weekday_name(d.weekday(), lang),
        "is_weekend": is_weekend,
        "cycle_day": cycle_day,
        "cycle_label": format_cycle_slot_label(cycle_day, calendar_mode, lang=lang),
        "events": loc_events,
        "is_holiday": is_holiday,
        "is_compressed": is_compressed,
        "is_exam": is_exam,
        "lessons": lessons,
        "tip": tip,
        "synced_at_local": cal_data.get("synced_at_local", tr(lang, "未知", "Unknown")),
        "live_ok": cal_data.get("live_ok", True),
        "calibration_applied": calibration_applied,
        "calendar_mode": calendar_mode,
        "language": lang,
    }


def find_next_school_day(
    config: dict[str, Any],
    now_dt: datetime | None = None,
    cal: dict[str, Any] | None = None,
    max_lookahead_days: int = 60,
) -> dict[str, Any]:
    current = now_dt or get_local_now()
    today = current.date()
    cal_data = cal if cal is not None else sync_calendar(config, force=False)
    today_info = get_day_info(config, today, cal=cal_data)

    bell = config.get("bell_schedule") or {}
    reg_hm = tuple((bell.get("regular") or {}).get("dismissal_hm") or [15, 35])
    cmp_cfg = bell.get("compressed") or {}
    cmp_hm = tuple(cmp_cfg["dismissal_hm"]) if cmp_cfg.get("dismissal_hm") else reg_hm
    cutoff_hm = cmp_hm if today_info["is_compressed"] else reg_hm

    if today_info["cycle_day"] and (current.hour, current.minute) < cutoff_hm:
        return {
            "info": today_info,
            "delta_days": 0,
            "is_today_ongoing": True,
            "intervening_events": [],
            "not_found": False,
        }

    intervening: list[dict[str, Any]] = []
    for offset in range(1, max_lookahead_days + 1):
        cand = today + timedelta(days=offset)
        cand_info = get_day_info(config, cand, cal=cal_data)
        if cand_info["cycle_day"]:
            return {
                "info": cand_info,
                "delta_days": offset,
                "is_today_ongoing": False,
                "intervening_events": intervening[:3],
                "not_found": False,
            }
        if cand_info["events"] and not cand_info["is_holiday"]:
            intervening.append(
                {
                    "short_date": cand_info["date"][5:],
                    "weekday": cand_info["weekday"],
                    "events": cand_info["events"],
                }
            )

    return {
        "info": today_info,
        "delta_days": 0,
        "is_today_ongoing": False,
        "intervening_events": intervening[:3],
        "not_found": True,
    }


def compact_lesson_chain(lessons: list[dict[str, Any]], subjects_cfg: dict[str, Any]) -> str:
    """Merge consecutive identical subjects into clean backtick pills for mobile-friendly Embeds."""
    if not lessons:
        return ""
    grouped: list[tuple[str, int]] = []
    for item in lessons:
        subj = item["subject"]
        if grouped and grouped[-1][0] == subj:
            grouped[-1] = (subj, grouped[-1][1] + 1)
        else:
            grouped.append((subj, 1))

    tokens: list[str] = []
    for subj, cnt in grouped:
        label = f"{subj}×{cnt}" if cnt > 1 else subj
        base_code = normalize_subject_code_base(subj)
        emoji = lookup_subject_meta(subj, subjects_cfg).get("emoji", "")
        if base_code in HIGHLIGHT_CHAIN_CODES and emoji:
            tokens.append(f"`{label} {emoji}`")
        else:
            tokens.append(f"`{label}`")
    return " ".join(tokens)


def _relative_label(delta_days: int, lang: str = "zh-Hant") -> str:
    if delta_days == 0:
        return tr(lang, "今天", "Today")
    if delta_days == 1:
        return tr(lang, "明天", "Tomorrow")
    if delta_days == 2:
        return tr(lang, "後天", "In 2 days")
    if delta_days == -1:
        return tr(lang, "昨天", "Yesterday")
    if delta_days > 0:
        return tr(lang, f"{delta_days} 天後", f"In {delta_days} days")
    return tr(lang, f"{abs(delta_days)} 天前", f"{abs(delta_days)} days ago")


def _parse_time_span_minutes(raw: str) -> tuple[int, int] | None:
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*[-–~至]\s*(\d{1,2}):(\d{2})\s*$", str(raw or ""))
    if not m:
        return None
    sh, sm, eh, em = (int(m.group(i)) for i in range(1, 5))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        return None
    s_min = sh * 60 + sm
    e_min = eh * 60 + em
    return (s_min, e_min) if e_min > s_min else None


def compute_live_lesson_status(
    lessons: list[dict[str, Any]],
    target_date_iso: str,
    now_dt: datetime,
    *,
    subjects_cfg: dict[str, Any] | None = None,
    homeroom: str = "",
    lang: str = "zh-Hant",
) -> dict[str, Any] | None:
    """Compute current/next period live highlight when viewing today's active school timetable."""
    if not lessons or target_date_iso != now_dt.date().isoformat():
        return None

    timed: list[tuple[int, int, dict[str, Any]]] = []
    for item in lessons:
        span = _parse_time_span_minutes(str(item.get("time") or ""))
        if span is not None:
            timed.append((span[0], span[1], item))
    if not timed:
        return None

    timed.sort(key=lambda t: (t[0], int(t[2]["period"])))
    now_min = now_dt.hour * 60 + now_dt.minute
    subj_map = subjects_cfg or {}

    def _brief(item: dict[str, Any]) -> str:
        subj = str(item.get("subject") or "")
        meta = lookup_subject_meta(subj, subj_map, lang=lang)
        zh = str(meta.get("name") or "")
        label = f"P{item['period']} {subj}" + (f" {zh}" if zh and zh.upper() != subj.upper() else "")
        room = str(item.get("room") or "").strip()
        if room:
            badge = f" 📍`{room}`" if (homeroom and room != homeroom) else f" `{room}`"
            label += badge
        return label

    for idx, (s_min, e_min, item) in enumerate(timed):
        if s_min <= now_min < e_min:
            rem = e_min - now_min
            cur_b = _brief(item)
            banner = tr(
                lang,
                f"▶️ **現正上課：{cur_b}**（餘 `{rem}` 分鐘）",
                f"▶️ **In Class: {cur_b}** (`{rem}` min left)",
            )
            next_period: int | None = None
            if idx + 1 < len(timed):
                nxt_item = timed[idx + 1][2]
                next_period = int(nxt_item["period"])
                nxt_b = _brief(nxt_item).replace("`", "")
                banner += tr(lang, f" → 下一節 `{nxt_b}`", f" → Next `{nxt_b}`")
            return {
                "state": "ongoing",
                "active_period": int(item["period"]),
                "next_period": next_period,
                "remaining_min": rem,
                "wait_min": None,
                "banner": banner,
            }
        if now_min < s_min:
            wait = s_min - now_min
            start_hhmm = f"{s_min // 60:02d}:{s_min % 60:02d}"
            cur_b = _brief(item)
            if wait <= 90:
                banner = tr(
                    lang,
                    f"⏭️ **距離下一節還有 `{wait}` 分鐘：{cur_b}**（`{start_hhmm}` 開始）",
                    f"⏭️ **Next in `{wait}` min: {cur_b}** (starts `{start_hhmm}`)",
                )
            else:
                banner = tr(
                    lang,
                    f"🌅 **今日首節（`{start_hhmm}`）：{cur_b}**",
                    f"🌅 **First Period (`{start_hhmm}`): {cur_b}**",
                )
            return {
                "state": "upcoming",
                "active_period": None,
                "next_period": int(item["period"]),
                "remaining_min": None,
                "wait_min": wait,
                "banner": banner,
            }

    return {
        "state": "finished",
        "active_period": None,
        "next_period": None,
        "remaining_min": 0,
        "wait_min": None,
        "banner": tr(lang, "🎉 **今日常規課堂已全部結束**", "🎉 **All regular classes finished for today**"),
    }


def _build_payload_with_cal(
    config: dict[str, Any],
    cal: dict[str, Any],
    mode: str = "next_school",
    custom: str = "",
    now_dt: datetime | None = None,
    sync_banner: dict[str, Any] | None = None,
) -> dict[str, Any]:
    current = now_dt or get_local_now()
    today = current.date()
    custom_q = (custom or "").strip()
    lang = normalize_lang(config.get("language"))

    if custom_q:
        q_low = custom_q.lower()
        cal_mode = (config.get("school") or {}).get("calendar_mode", "offline")

        # Support direct weekday queries (especially for fixed weekly primary timetables): Mon..Fri / 週一..週五
        wd_direct_map = {
            "mon": 1, "monday": 1, "週一": 1, "周一": 1, "星期一": 1,
            "tue": 2, "tues": 2, "tuesday": 2, "週二": 2, "周二": 2, "星期二": 2,
            "wed": 3, "wednesday": 3, "週三": 3, "周三": 3, "星期三": 3,
            "thu": 4, "thur": 4, "thurs": 4, "thursday": 4, "週四": 4, "周四": 4, "星期四": 4,
            "fri": 5, "friday": 5, "週五": 5, "周五": 5, "星期五": 5,
        }
        if q_low in wd_direct_map:
            wd_slot = wd_direct_map[q_low]
            if str(wd_slot) in (config.get("cycle_days") or {}):
                lessons_wd = _resolve_lessons(config, wd_slot, compressed=False)
                saved_tip_wd = (config.get("day_tips") or {}).get(str(wd_slot), "")
                return {
                    "kind": "cycle",
                    "mode": "custom",
                    "cycle_day": wd_slot,
                    "cycle_label": format_cycle_slot_label(wd_slot, "weekly", lang=lang),
                    "lessons": lessons_wd,
                    "tip": saved_tip_wd or build_auto_day_reminders(lessons_wd, lang=lang),
                    "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
                    "sync_banner": None,
                    "language": lang,
                }

        # Support Odd/Even Week queries such as 'Week A Mon', 'Week B 週三', 'A1'..'B5'
        m_wk = re.fullmatch(
            r"(?:week|wk|周|週)?\s*([ab])\s*[-:/ ]?\s*(mon|tue|tues|wed|thu|thur|thurs|fri|[週周]?[一二三四五]|星期[一二三四五]|[1-5])",
            q_low,
            re.I,
        )
        if m_wk:
            wk_idx = 0 if m_wk.group(1).upper() == "A" else 1
            wd_tok = m_wk.group(2).lower()
            wd_map = {
                "mon": 1, "週一": 1, "周一": 1, "一": 1, "星期一": 1, "1": 1,
                "tue": 2, "tues": 2, "週二": 2, "周二": 2, "二": 2, "星期二": 2, "2": 2,
                "wed": 3, "週三": 3, "周三": 3, "三": 3, "星期三": 3, "3": 3,
                "thu": 4, "thur": 4, "thurs": 4, "週四": 4, "周四": 4, "四": 4, "星期四": 4, "4": 4,
                "fri": 5, "週五": 5, "周五": 5, "五": 5, "星期五": 5, "5": 5,
            }
            wd_num = wd_map.get(wd_tok)
            if wd_num is not None:
                slot = wk_idx * 5 + wd_num
                if str(slot) not in (config.get("cycle_days") or {}):
                    lbl = format_cycle_slot_label(slot, "odd_even", lang=lang)
                    return {
                        "kind": "error",
                        "mode": "custom",
                        "message": tr(lang, f"你的課表裡找不到 `{lbl}`（第 {slot} 欄）哦。", f"`{lbl}` (slot {slot}) was not found in your timetable."),
                        "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
                        "language": lang,
                    }
                lessons_wk = _resolve_lessons(config, slot, compressed=False)
                saved_tip_wk = (config.get("day_tips") or {}).get(str(slot), "")
                return {
                    "kind": "cycle",
                    "mode": "custom",
                    "cycle_day": slot,
                    "cycle_label": format_cycle_slot_label(slot, "odd_even", lang=lang),
                    "lessons": lessons_wk,
                    "tip": saved_tip_wk or build_auto_day_reminders(lessons_wk, lang=lang),
                    "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
                    "sync_banner": None,
                    "language": lang,
                }

        m_day = re.fullmatch(r"(?:day\s*|d\s*)([1-9]\d?)", q_low)
        if m_day:
            day_num = int(m_day.group(1))
            if str(day_num) not in (config.get("cycle_days") or {}):
                return {
                    "kind": "error",
                    "mode": "custom",
                    "message": tr(lang, f"你的課表裡找不到 `Day {day_num}` 哦。", f"`Day {day_num}` was not found in your timetable."),
                    "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
                    "language": lang,
                }
            lessons_day = _resolve_lessons(config, day_num, compressed=False)
            saved_tip_day = (config.get("day_tips") or {}).get(str(day_num), "")
            return {
                "kind": "cycle",
                "mode": "custom",
                "cycle_day": day_num,
                "cycle_label": format_cycle_slot_label(day_num, cal_mode, lang=lang),
                "lessons": lessons_day,
                "tip": saved_tip_day or build_auto_day_reminders(lessons_day, lang=lang),
                "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
                "sync_banner": None,
                "language": lang,
            }

        target: date | None = None
        m_iso = re.fullmatch(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", custom_q)
        if m_iso:
            try:
                target = date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
            except ValueError:
                return {
                    "kind": "error",
                    "mode": "custom",
                    "message": tr(lang, f"日期 `{custom_q}` 無效，請重新檢查。", f"Invalid date `{custom_q}`."),
                    "language": lang,
                }
        else:
            m_md = re.fullmatch(r"(\d{1,2})[-/.月](\d{1,2})日?", custom_q)
            if m_md:
                month, day_val = int(m_md.group(1)), int(m_md.group(2))
                year = (
                    (today.year if month >= 9 else today.year + 1)
                    if today.month >= 9
                    else (today.year - 1 if month >= 9 else today.year)
                )
                try:
                    target = date(year, month, day_val)
                except ValueError:
                    return {
                        "kind": "error",
                        "mode": "custom",
                        "message": tr(lang, f"日期 `{custom_q}` 不存在，請重新檢查。", f"Date `{custom_q}` does not exist."),
                        "language": lang,
                    }

        if target is not None:
            info = get_day_info(config, target, cal=cal)
            delta = (target - today).days
            live_status = compute_live_lesson_status(
                info.get("lessons") or [],
                info["date"],
                current,
                subjects_cfg=config.get("subjects"),
                homeroom=(config.get("student") or {}).get("homeroom", ""),
                lang=lang,
            )
            return {
                "kind": "single",
                "mode": "custom",
                "heading_prefix": tr(lang, "🔎 指定日期", "🔎 Date Lookup"),
                "relative_label": _relative_label(delta, lang),
                "info": info,
                "live_status": live_status,
                "intervening_events": [],
                "sync_banner": None,
                "language": lang,
            }

        return {
            "kind": "error",
            "mode": "custom",
            "message": tr(
                lang,
                f"未能識別 `{custom_q}`，請輸入如 `Day 3`、`週三`、`12-07` 或 `2027-01-05`。",
                f"Could not parse `{custom_q}`. Try `Day 3`, `Mon`, `12-07`, or `2027-01-05`.",
            ),
            "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
            "language": lang,
        }

    mode_key = (mode or "next_school").strip().lower()
    if mode_key == "week":
        return {
            "kind": "week",
            "mode": "week",
            "start_date": today.isoformat(),
            "end_date": (today + timedelta(days=6)).isoformat(),
            "days": [get_day_info(config, today + timedelta(days=i), cal=cal) for i in range(7)],
            "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
            "sync_banner": sync_banner,
            "language": lang,
        }

    if mode_key in ("today", "tomorrow", "day_after"):
        offset = {"today": 0, "tomorrow": 1, "day_after": 2}[mode_key]
        prefix = {
            "today": tr(lang, "📅 今天", "📅 Today"),
            "tomorrow": tr(lang, "🌅 明天", "🌅 Tomorrow"),
            "day_after": tr(lang, "🗓️ 後天", "🗓️ In 2 Days"),
        }[mode_key]
        info = get_day_info(config, today + timedelta(days=offset), cal=cal)
        live_status = compute_live_lesson_status(
            info.get("lessons") or [],
            info["date"],
            current,
            subjects_cfg=config.get("subjects"),
            homeroom=(config.get("student") or {}).get("homeroom", ""),
            lang=lang,
        )
        return {
            "kind": "single",
            "mode": mode_key,
            "heading_prefix": prefix,
            "relative_label": _relative_label(offset, lang),
            "info": info,
            "live_status": live_status,
            "intervening_events": [],
            "sync_banner": sync_banner,
            "language": lang,
        }

    res = find_next_school_day(config, now_dt=current, cal=cal)
    live_status = compute_live_lesson_status(
        res["info"].get("lessons") or [],
        res["info"]["date"],
        current,
        subjects_cfg=config.get("subjects"),
        homeroom=(config.get("student") or {}).get("homeroom", ""),
        lang=lang,
    )
    return {
        "kind": "single",
        "mode": "refresh" if sync_banner is not None else "next_school",
        "heading_prefix": tr(lang, "🎒 下一個上課天", "🎒 Next School Day"),
        "relative_label": (
            tr(lang, "今天（上課中）", "Today (In Session)")
            if res["is_today_ongoing"]
            else _relative_label(res["delta_days"], lang)
        ),
        "delta_days": res["delta_days"],
        "info": res["info"],
        "live_status": live_status,
        "intervening_events": res["intervening_events"],
        "not_found": res["not_found"],
        "sync_banner": sync_banner,
        "language": lang,
    }


def build_schedule_payload(
    config: dict[str, Any],
    mode: str = "next_school",
    custom: str = "",
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Backward-compatible single-JSON schedule payload builder."""
    mode_key = (mode or "next_school").strip().lower()
    if mode_key == "refresh" and not (custom or "").strip():
        cal = sync_calendar(config, force=True)
        banner = {
            "live_ok": bool(cal.get("live_ok")),
            "synced_at_local": cal.get("synced_at_local", "未知"),
            "cycle_days_count": cal.get("cycle_days_count", 0),
            "event_ranges_count": cal.get("event_ranges_count", 0),
            "last_error": cal.get("last_error", ""),
        }
        return _build_payload_with_cal(config, cal, mode="next_school", custom="", now_dt=now_dt, sync_banner=banner)
    cal = sync_calendar(config, force=False)
    return _build_payload_with_cal(config, cal, mode=mode, custom=custom, now_dt=now_dt, sync_banner=None)


def build_runtime_user_config(user: dict[str, Any], school: dict[str, Any] | None) -> dict[str, Any]:
    """Combine SQLite user and school records into a unified schedule config dictionary."""
    lang = normalize_lang(user.get("language"))
    bell = user.get("bell_schedule") or get_default_bell_schedule("hk_7p")
    subjects = merge_subject_metadata(user.get("subjects"))
    return {
        "school": {
            "school_key": (school or {}).get("school_key", ""),
            "name": (school or {}).get("name") or tr(lang, "未設定學校", "School Not Set"),
            "short_name": (school or {}).get("short_name") or (school or {}).get("name") or tr(lang, "學校", "School"),
            "calendar_mode": (school or {}).get("calendar_mode", "offline"),
            "cycle_length": (school or {}).get("cycle_length", 6),
        },
        "student": {
            "class_name": user.get("class_name", ""),
            "homeroom": user.get("homeroom", ""),
            "electives_summary": user.get("electives_summary", ""),
        },
        "bell_schedule": bell,
        "subjects": subjects,
        "cycle_days": user.get("cycle_days") or {},
        "day_tips": user.get("day_tips") or {},
        "offline_config": (school or {}).get("offline_config") or {},
        "calibration": user.get("calibration"),
        "language": lang,
    }


def build_user_schedule_payload(
    db: TimetableDB,
    discord_user_id: str | int,
    *,
    mode: str = "next_school",
    custom: str = "",
    now_dt: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """
    Build structured schedule payload + runtime user_config for a Discord user in SQLite.
    Returns (payload, runtime_config). runtime_config is None if user has no profile yet.
    """
    user = db.get_user(discord_user_id)
    if user is None or (not user.get("school_key") and not user.get("cycle_days")):
        return {"kind": "unconfigured", "language": normalize_lang((user or {}).get("language"))}, None

    school = db.get_school(user["school_key"]) if user.get("school_key") else None
    runtime_cfg = build_runtime_user_config(user, school)
    lang = runtime_cfg["language"]
    mode_key = (mode or "next_school").strip().lower()
    custom_q = (custom or "").strip()

    sync_banner: dict[str, Any] | None = None
    if school is None:
        cal = {
            "synced_at_ts": 0,
            "synced_at_local": tr(lang, "尚未設定校曆", "Calendar Not Set"),
            "cycle_days_count": 0,
            "event_ranges_count": 0,
            "cycle_days": {},
            "event_ranges": [],
            "live_ok": False,
        }
    elif mode_key == "refresh" and not custom_q:
        cal = sync_school_calendar(db, school["school_key"], force=True, lang=lang)
        sync_banner = {
            "live_ok": bool(cal.get("live_ok")),
            "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
            "cycle_days_count": cal.get("cycle_days_count", 0),
            "event_ranges_count": cal.get("event_ranges_count", 0),
            "last_error": cal.get("last_error", ""),
            "calendar_mode": school.get("calendar_mode", "ics"),
        }
    else:
        cal = sync_school_calendar(db, school["school_key"], force=False, lang=lang)

    payload = _build_payload_with_cal(
        runtime_cfg,
        cal,
        mode=("next_school" if (mode_key == "refresh" and not custom_q) else mode),
        custom=custom_q,
        now_dt=now_dt,
        sync_banner=sync_banner,
    )
    payload["calibration_active"] = bool(user.get("calibration"))
    payload["calendar_mode"] = (school or {}).get("calendar_mode", "unconfigured")
    return payload, runtime_cfg
