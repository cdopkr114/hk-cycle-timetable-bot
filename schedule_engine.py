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
import tempfile
import time
import urllib.parse
from collections.abc import Callable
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
    resolve_day_tip,
)
from cycle_labels import ROMAN_PATTERN, chinese_day_number
from i18n import localize_event_text, normalize_lang, to_zh_hans, tr, weekday_name
from ics_utils import (
    COMPRESSED_KEYWORDS,
    DISCOVER_TIME_BUDGET_SECONDS,
    EXAM_KEYWORDS,
    HOLIDAY_KEYWORDS,
    LETTER_DAY_MAP,
    NON_CYCLE_DAY_RE,
    ROMAN_DAY_MAP,
    _CALENDAR_PDF_NOISE_TOKENS,
    _PROMISING_JS_TOKENS,
    _VENDOR_JS_SKIP_TOKENS,
    _build_event_ranges,
    _build_www_fallback_url,
    _classify_event_tags,
    _clean_school_title,
    _extract_candidate_ics_urls as _ics_extract_candidate_ics_urls,
    _extract_cycle_days_from_events,
    _filter_promising_script_urls,
    _find_calendar_pdf_links,
    _find_same_origin_calendar_subpages,
    _google_cal_id_to_ics,
    _parse_ics_date_value,
    _unescape_ics_text,
    get_tz,
    make_school_key,
    parse_ics_events,
)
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


def get_local_now(tz_name: str | None = None) -> datetime:
    return datetime.now(get_tz(tz_name))


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    raw_path = config_path or os.getenv("TIMETABLE_CONFIG_PATH") or DEFAULT_CONFIG_PATH
    p = Path(raw_path)
    if not p.is_absolute():
        p = BASE_DIR / p
    return json.loads(p.read_text(encoding="utf-8"))


def _extract_candidate_ics_urls(page_url: str, body_text: str) -> list[str]:
    """Delegate to ics_utils while honoring monkey-patched schedule_engine.validate_public_https_url."""
    return _ics_extract_candidate_ics_urls(page_url, body_text, validator=validate_public_https_url)


def discover_school_ics(
    raw_url: str, *, include_partial: bool = False, is_excluded: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """
    Auto-discover public cycle & event .ics feeds from either:
    - a direct .ics URL
    - a Google Calendar embed URL
    - a school calendar webpage (HTML + up to 5 same-origin scripts + same-origin calendar subpages/iframes)
    Supports bare domains (auto-prepending https://) and automatic www. DNS fallback for HK schools
    whose DNS omits apex records, while enforcing strict SSRF validation on every network request.
    """
    url = (raw_url or "").strip()
    if re.match(r"^webcals?://", url, re.I):
        url = re.sub(r"^webcals?://", "https://", url, count=1, flags=re.I)
    elif "://" not in url and re.match(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/.*)?$", url):
        url = "https://" + url

    deadline = time.monotonic() + DISCOVER_TIME_BUDGET_SECONDS

    def _remaining_timeout(cap: int, min_needed: float = 1.5) -> float | None:
        rem = deadline - time.monotonic()
        if rem < min_needed:
            return None
        return min(cap, rem)

    def _fetch_page(page_url: str):
        if is_excluded and is_excluded(page_url):
            raise FetchBlockedError("opt_out", "此網站已退出校曆目錄。")
        # The fetcher validates DNS at request time and on each redirect.
        validate_public_https_url(page_url, resolve_dns=False)
        timeout = _remaining_timeout(8, min_needed=0.5)
        if timeout is None:
            raise FetchBlockedError("timeout", "連線逾時，請稍後再試。")
        return safe_fetch_text(page_url, timeout=timeout, max_bytes=MAX_ICS_BYTES, is_excluded=is_excluded)

    try:
        res = _fetch_page(url)
    except (SSRFBlockedError, FetchBlockedError) as first_err:
        err_msg = str(first_err)
        can_try_www = (
            isinstance(first_err, FetchBlockedError) and first_err.reason_code in ("network_error", "timeout", "http_error")
        ) or ("無法解析網域" in err_msg)
        www_url = _build_www_fallback_url(url) if can_try_www else None
        if not www_url:
            raise
        try:
            res = _fetch_page(www_url)
        except SSRFBlockedError as second_err:
            if "無法解析網域" in str(second_err):
                orig_host = urllib.parse.urlsplit(url).hostname or url
                raise SSRFBlockedError(
                    f"無法解析網域 `{orig_host}`（已自動嘗試 `www.{orig_host}`），請檢查網址是否拼寫正確。"
                ) from second_err
            raise
        except FetchBlockedError:
            raise first_err from None

    final_url = res.final_url
    body = res.body

    # Case 1: URL directly returned an iCalendar feed
    if "BEGIN:VCALENDAR" in body[:2000].upper():
        direct_warnings: list[str] = []
        events = _parse_complete_calendar(body, incomplete_rules=direct_warnings)
        cycle_days = _extract_cycle_days_from_events(events)
        # Guard against event-only calendars containing 1-2 stray "Day 1" events
        if len(events) >= 10 and len(set(cycle_days.values())) < 2:
            cycle_days = {}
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
                    "external_events": list(ev_ranges),
                    "has_incomplete_rrule": bool(direct_warnings),
                }
            raise ValueError(
                "已成功讀取該 `.ics` 日曆檔，但裡面沒有標註 `Day 1–N` 循環日；"
                "若此連結僅含假期／活動，建議改用「📆 離線循環」或「🗓️ 單雙周」。"
            )
        cycle_len = max(cycle_days.values())
        parsed = urllib.parse.urlsplit(final_url)
        host_label = parsed.hostname or "School"
        inline_events = _build_event_ranges(events, exclude_pure_cycle_markers=True)
        return {
            "source_type": "ics_cycle",
            "school_key": make_school_key(final_url),
            "name_hint": host_label,
            "calendar_page_url": final_url,
            "cycle_ics_url": final_url,
            "events_ics_url": "",
            "cycle_length": max(2, cycle_len),
            "cycle_days_count": len(cycle_days),
            "events_count": len(inline_events),
            "cycle_days": cycle_days,
            "event_ranges": inline_events,
            "external_events": [],
            "has_incomplete_rrule": bool(direct_warnings),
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
                js_res = safe_fetch_text(abs_js, timeout=js_to, is_excluded=is_excluded)
                for c in _extract_candidate_ics_urls(js_res.final_url, js_res.body):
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
                sub_res = safe_fetch_text(sub_url, timeout=sub_to, is_excluded=is_excluded)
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
    rrule_warn_by_url: dict[str, bool] = {}
    failed_probe_urls: list[str] = []
    probe_failed = False
    cand_slice = candidates[:4]
    for idx_cand, cand_url in enumerate(cand_slice):
        cand_to = _remaining_timeout(6, min_needed=1.0)
        if cand_to is None:
            probe_failed = True
            failed_probe_urls.extend(cand_slice[idx_cand:])
            break
        try:
            feed = safe_fetch_text(cand_url, timeout=cand_to, max_bytes=MAX_ICS_BYTES, is_excluded=is_excluded)
            rrule_warns: list[str] = []
            evs = _parse_complete_calendar(feed.body, incomplete_rules=rrule_warns)
            rrule_warn_by_url[cand_url] = bool(rrule_warns)
        except Exception:
            probe_failed = True
            failed_probe_urls.append(cand_url)
            continue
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
                    "external_events": list(ev_ranges),
                    "has_incomplete_rrule": bool(rrule_warn_by_url.get(ev_url)),
                }
            raise ValueError(
                f"已成功讀取貴校公開日曆（共 `{total_events}` 條活動／假期），但該日曆沒有標註 `Day 1–N` 循環日。"
            )
        raise ValueError(
            "找到了公開日曆連結，但裡面沒有包含 `Day 1–N` 循環日資料。"
        )

    cycle_ics_url, cycle_raw_evs, best_cycle_days = max(cycle_entries, key=lambda x: len(x[2]))
    events_ics_url = ""
    inline_ev_ranges = _build_event_ranges(cycle_raw_evs, exclude_pure_cycle_markers=True)
    other_entries = [item for item in probed if item[0] != cycle_ics_url]
    empty_probe_urls = [item[0] for item in other_entries if not item[1]]
    external_ev_ranges: list[dict[str, Any]] = []
    non_empty_other = [item for item in other_entries if item[1]]
    # Only promote an empty secondary feed when no sibling candidate failed to probe
    pool_base = non_empty_other or (other_entries if not probe_failed else [])
    if pool_base:
        # Prefer school-specific event feeds over Google's generic public holiday feed when both exist
        school_specific = [
            item for item in pool_base
            if "holiday%40group.v.calendar.google.com" not in item[0].lower()
        ]
        pick_pool = school_specific or pool_base
        events_ics_url, raw_evs, _ = max(pick_pool, key=lambda x: len(x[1]))
        ext_ranges = _build_event_ranges(raw_evs, exclude_pure_cycle_markers=True)
        external_ev_ranges = list(ext_ranges)
        seen_ev = {(e["start"], e["end"], e["summary"]) for e in ext_ranges}
        best_event_ranges = list(ext_ranges) + [
            e for e in inline_ev_ranges if (e["start"], e["end"], e["summary"]) not in seen_ev
        ]
    else:
        best_event_ranges = inline_ev_ranges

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
        "events_probe_failed": bool(probe_failed and not events_ics_url),
        "failed_probe_urls": failed_probe_urls,
        "empty_probe_urls": empty_probe_urls,
        "inline_event_ranges": inline_ev_ranges,
        "cycle_length": max(2, cycle_len),
        "cycle_days_count": len(best_cycle_days),
        "events_count": len(best_event_ranges),
        "cycle_days": best_cycle_days,
        "event_ranges": best_event_ranges,
        "external_events": external_ev_ranges,
        "has_incomplete_rrule": bool(
            rrule_warn_by_url.get(cycle_ics_url) or (events_ics_url and rrule_warn_by_url.get(events_ics_url))
        ),
    }


def normalize_week_parity(raw: str) -> str:
    """Normalize odd/even week labels such as 'A', 'Week A', 'A週', 'Odd Week', '單周', 'Even' into 'A' or 'B'."""
    tok = re.sub(r"[\s_\-]+", "", (raw or "").strip().upper())
    tok = re.sub(r"^(?:WEEK|WK|周|週)|(?:WEEK|WK|周|週)$", "", tok)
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


def _localize_synced_label(raw_label: str, lang: str) -> str:
    """Localize stored school sync/snapshot labels (e.g. '校曆快照 ...') for zh-Hant/zh-Hans/en."""
    norm = normalize_lang(lang)
    txt = str(raw_label or "").strip()
    if not txt:
        return ""
    if txt.startswith("校曆快照") or txt.startswith("校历快照"):
        rest = txt[4:]
        if norm == "en":
            return f"Calendar Snapshot{rest}"
        if norm == "zh-Hans":
            return f"校历快照{to_zh_hans(rest)}"
        return f"校曆快照{rest}"
    if txt in ("離線快取", "离线缓存"):
        if norm == "en":
            return "Offline Cache"
        return "离线缓存" if norm == "zh-Hans" else "離線快取"
    if norm == "zh-Hans":
        return to_zh_hans(txt)
    return txt


def _localize_sync_error(raw_err: str, lang: str) -> str:
    """Localize fetcher / SSRF error messages for zh-Hant, zh-Hans, and en refresh banners."""
    norm = normalize_lang(lang)
    txt = str(raw_err or "").strip()
    if not txt:
        return ""
    if norm == "zh-Hans":
        return to_zh_hans(txt)[:160]
    if norm == "en":
        if "Cloudflare" in txt or "防爬蟲" in txt:
            return "Blocked by school Cloudflare / anti-bot protection (HTTP 403/503)."
        if "內聯網" in txt or "eClass" in txt:
            return "School intranet login required (no public .ics feed)."
        if "逾時" in txt:
            return "Connection timed out while contacting the school server."
        if "拒絕訪問" in txt or "HTTP 401" in txt or "HTTP 403" in txt:
            return "School server denied access (HTTP 401/403)."
        if "檔案大小超過" in txt:
            return "Calendar file exceeds the safety size limit."
        if "防 SSRF" in txt or "https://" in txt or "連接埠" in txt:
            return "URL blocked by HTTPS / SSRF security policy."
        if "無法連線" in txt or "無法解析網域" in txt:
            return "Unable to connect to the school server."
        if "抓取失敗" in txt:
            m_code = re.search(r"HTTP\s*(\d{3})", txt)
            return f"School server fetch failed (HTTP {m_code.group(1)})." if m_code else "School server fetch failed."
        if re.search(r"[\u4e00-\u9fff]", txt):
            return "Temporarily unable to sync live calendar feed."
        return txt[:160]
    return txt[:160]


def _parse_complete_calendar(
    body: str, *, incomplete_rules: list[str] | None = None
) -> list[dict[str, str]]:
    upper = body.upper()
    if ("BEGIN:VCALENDAR" not in upper[:2000] or "END:VCALENDAR" not in upper
            or upper.count("BEGIN:VEVENT") != upper.count("END:VEVENT")):
        raise ValueError("目標連結未回傳完整的 iCalendar (.ics) 資料")
    return parse_ics_events(body, incomplete_rules=incomplete_rules)


def _fetch_calendar_events(
    url: str, *, incomplete_rules: list[str] | None = None
) -> list[dict[str, str]]:
    return _parse_complete_calendar(
        safe_fetch_text(url, max_bytes=MAX_ICS_BYTES).body,
        incomplete_rules=incomplete_rules,
    )


def _merge_calendar_events(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str]] = set()
    merged = []
    for group in groups:
        for ev in group:
            key = (ev["start"], ev["end"], ev["summary"])
            if key not in seen:
                seen.add(key)
                merged.append(ev)
    return merged


_PARTIAL_REFRESH = "events_feed_unavailable"
_PARTIAL_RRULE = "partial_rrule_unsupported"


def _calendar_result(school: dict[str, Any] | None, lang: str) -> dict[str, Any]:
    row = school or {}
    mode = row.get("calendar_mode", "")
    days = row.get("cache_cycle_days") or {}
    events = row.get("cache_events") or []
    error = row.get("last_error") or ""
    if not school:
        error = tr(lang, "找不到學校資料", "School record not found")
    label = _localize_synced_label(row.get("synced_at_local") or "", lang)
    if mode == "snapshot":
        label = label or tr(lang, "校曆版本快照", "Calendar Snapshot")
    elif mode in ("offline", "odd_even", "weekly") and not row.get("events_ics_url"):
        if not str(row.get("school_key") or "").startswith("snap-") or not label:
            label = {
                "offline": tr(lang, "離線循環推算引擎（免官網）", "Offline Cycle Engine"),
                "odd_even": tr(lang, "固定單雙周推算引擎（Week A / B）", "Fixed Odd/Even Engine (Week A / B)"),
                "weekly": tr(lang, "固定星期一至五（小學／固定週）", "Fixed Weekly Engine (Mon–Fri)"),
            }[mode]
    elif mode in ("ics", "hybrid") and not row.get("cycle_ics_url") and not days and not error:
        error = tr(lang, "尚未設定循環日 .ics 連結", "Cycle-day .ics URL not configured")
    partial = error in (_PARTIAL_REFRESH, _PARTIAL_RRULE)
    if error == _PARTIAL_REFRESH:
        error = tr(lang, "循環日已更新，活動源暫時無法連線，部分活動可能未更新。",
                   "Cycle days updated. The events feed was unavailable and some events may be out of date.")
    elif error == _PARTIAL_RRULE:
        error = tr(lang, "校曆已更新，但包含少量未支援的重複規則，部分活動可能未完整展開。",
                   "Calendar updated, but some events used unsupported recurrence rules and may be incomplete.")
    return {
        "cycle_length": row.get("cycle_length"),
        "synced_at_ts": row.get("synced_at_ts", 0),
        "synced_at_local": label or tr(lang, "尚未同步成功", "Not synced yet"),
        "cycle_days_count": len(days),
        "event_ranges_count": len(events),
        "cycle_days": days,
        "event_ranges": events,
        "live_ok": not error or partial,
        "last_error": _localize_sync_error(error, lang),
    }


def sync_school_calendar(
    db: TimetableDB,
    school_key: str,
    *,
    force: bool = False,
    lang: str = "zh-Hant",
) -> dict[str, Any]:
    """Refresh one school without letting a late response overwrite newer data."""
    req_started = time.time()
    with db.calendar_refresh(school_key) as first:
        school = db.get_school(school_key)
        if not school or school["calendar_mode"] == "snapshot":
            return _calendar_result(school, lang)
        mode = school["calendar_mode"]
        cycle_url = school["cycle_ics_url"].strip() if mode in ("ics", "hybrid") else ""
        events_url = school["events_ics_url"].strip()
        if not cycle_url and not events_url:
            return _calendar_result(school, lang)

        now_ts = time.time()
        cache_usable = bool(school["synced_at_ts"] and (not cycle_url or school["cache_cycle_days"]))
        cache_fresh = bool(cache_usable and now_ts - school["synced_at_ts"] < school["cache_ttl_seconds"])
        if not first:
            if force:
                if cache_usable and float(school["synced_at_ts"] or 0.0) >= req_started:
                    return _calendar_result(school, lang)
            elif cache_fresh:
                return _calendar_result(school, lang)
            elif cache_usable:
                return _calendar_result(school, lang)
        elif not force and cache_fresh:
            return _calendar_result(school, lang)

        # Activity-only refreshes must not erase a pack's explicit cycle dates.
        days = school["cache_cycle_days"] if not cycle_url else {}
        events: list[dict[str, Any]] = []
        next_ext_events: Any = None
        next_cycle_len: int | None = None
        rrule_warnings: list[str] = []
        error = ""
        try:
            if cycle_url:
                cycle_events = _fetch_calendar_events(cycle_url, incomplete_rules=rrule_warnings)
                days = _extract_cycle_days_from_events(cycle_events)
                if not days:
                    raise ValueError("日曆沒有可辨識的循環日，已沿用上次的校曆。")
                observed_max = max(days.values())
                if observed_max > int(school.get("cycle_length") or 0):
                    next_cycle_len = min(14, observed_max)
                events = _build_event_ranges(cycle_events, exclude_pure_cycle_markers=True)
            if events_url and events_url != cycle_url:
                try:
                    external = _build_event_ranges(
                        _fetch_calendar_events(events_url, incomplete_rules=rrule_warnings),
                        exclude_pure_cycle_markers=True,
                    )
                    next_ext_events = external
                except (SSRFBlockedError, FetchBlockedError, ValueError, OverflowError, OSError):
                    if not cycle_url:
                        raise
                    error = _PARTIAL_REFRESH
                    # Reuse ONLY an explicitly isolated external-events cache; never recycle an unknown
                    # legacy mixed cache that could resurrect revoked cycle-feed holidays.
                    cached_ext = school.get("cache_external_events")
                    external = list(cached_ext) if cached_ext is not None else []
                    next_ext_events = cached_ext
                events = _merge_calendar_events(external, events)
            if not error and rrule_warnings:
                error = _PARTIAL_RRULE
            synced_at = now_ts
            label = get_local_now().strftime("%Y-%m-%d %H:%M HKT")
        except (SSRFBlockedError, FetchBlockedError, ValueError, OverflowError, OSError) as err:
            error = str(err)[:160] or "Calendar refresh failed"
            days, events = school["cache_cycle_days"], school["cache_events"]
            next_ext_events = school.get("cache_external_events")
            next_cycle_len = None
            synced_at, label = school["synced_at_ts"], school["synced_at_local"]

        with db.transaction():
            latest = db.get_school(school_key)
            if latest != school:
                # A rescan, user edit or deletion won the race during the network call.
                return _calendar_result(latest, lang)
            db.update_school_cache(
                school_key, cycle_days=days, event_ranges=events,
                synced_at_ts=synced_at, synced_at_local=label, last_error=error,
                external_events=next_ext_events,
                cycle_length=next_cycle_len,
            )
        updated_len = max(int(school.get("cycle_length") or 6), next_cycle_len or 0)
        return _calendar_result({**school, "cycle_length": updated_len, "cache_cycle_days": days, "cache_events": events,
                                 "synced_at_ts": synced_at, "synced_at_local": label, "last_error": error}, lang)


# ---------- Co-primary Offline Cycle Engine & Typhoon Calibration ----------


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
                    raise ValueError(f"{str(err)[:120]}") from err
                continue
            if d2 < d1:
                d1, d2 = d2, d1
            if (d2 - d1).days > 180:
                if strict:
                    raise ValueError(f"日期區間 `{d1}..{d2}` 超過 180 天上限，請檢查年份是否輸入有誤。")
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
                    raise ValueError(f"{str(err)[:120]}") from err
                continue
            raw_lbl = (m_single.group(2) or m_single.group(3) or "").strip()
            if re.match(r"^(?:\.\.|[-–—~～至到]|to\b)", raw_lbl, re.I):
                if strict:
                    raise ValueError(f"未能識別日期區間：{tok[:80]!r}（區間請用完整年份 YYYY-MM-DD..YYYY-MM-DD）")
                continue
            lbl = raw_lbl or default_label
            items.append({"start": d1.isoformat(), "end": d1.isoformat(), "label": lbl})
            continue
        if strict:
            raise ValueError(f"未能識別日期格式：{tok[:80]!r}（請填完整年份 YYYY-MM-DD，區間用 .. 連接）")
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


def _to_local_dt(dt: datetime | None) -> datetime:
    if dt is None:
        return get_local_now()
    if dt.tzinfo is not None:
        return dt.astimezone(get_tz())
    return dt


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


def _prepare_calendar_context(
    target_date: date,
    offline_cfg: dict[str, Any],
    calibration: dict[str, Any] | None = None,
    *,
    ics_events: list[dict[str, Any]] | None = None,
    extra_school_days: set[int] | None = None,
) -> tuple[_SchoolDays, list[str], set[str]]:
    """Collect labels only for the target day and keep closures as compact ranges."""
    closures: list[tuple[int, int]] = []
    events: list[str] = []
    tags: set[str] = set()

    def include(start: date, end: date, label: str, flags: set[str]) -> None:
        if end < start:
            start, end = end, start
        if flags & {"holiday", "exam"}:
            closures.append((start.toordinal(), end.toordinal() + 1))
        if start <= target_date <= end:
            if label and label not in events:
                events.append(label)
            tags.update(flags)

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
                include(start, end, label, {tag} if tag else set(ev.get("tags") or []))

    return _SchoolDays(offline_cfg, closures, extra_school_days=extra_school_days), events, tags


def calibration_cycle_length(
    school: dict[str, Any] | None,
    grid: dict[str, Any],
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


def compute_offline_cycle_day(
    target_date: date,
    offline_cfg: dict[str, Any],
    calibration: dict[str, Any] | None = None,
    *,
    ics_events: list[dict[str, Any]] | None = None,
    extra_school_days: set[int] | None = None,
) -> tuple[int | None, list[str], set[str]]:
    """
    Deterministically compute (cycle_day, events, tags) for *target_date* using an
    anchor date/day, weekends, optional HK public holidays, custom holidays/exams/compressed
    dates, and optional Typhoon/Black Rainstorm calibration.
    """
    raw_length = offline_cfg.get("cycle_length") or 6
    _is_school_day, events, tags = _prepare_calendar_context(
        target_date,
        offline_cfg,
        calibration=calibration,
        ics_events=ics_events,
        extra_school_days=extra_school_days,
    )

    if not _is_school_day(target_date):
        return None, events, tags

    # Pick anchor: calibration takes precedence on or after calibration anchor_date
    anchor_str = offline_cfg.get("anchor_date")
    anchor_day = offline_cfg.get("anchor_day")
    if calibration and calibration.get("anchor_date") and calibration.get("anchor_day"):
        cal_anchor_d = _safe_parse_date(calibration["anchor_date"])
        if cal_anchor_d is not None and (target_date >= cal_anchor_d or not anchor_str):
            anchor_str = calibration["anchor_date"]
            anchor_day = calibration["anchor_day"]
            raw_length = calibration.get("cycle_length") or raw_length

    if not anchor_str or not anchor_day:
        return None, events, tags

    anchor_d = _safe_parse_date(anchor_str)
    if anchor_d is None or isinstance(anchor_day, bool):
        return None, events, tags
    try:
        cycle_len = max(2, min(int(raw_length), 14))
        anchor_day_int = int(anchor_day)
    except (TypeError, ValueError, OverflowError):
        return None, events, tags
    if not (1 <= anchor_day_int <= cycle_len):
        return None, events, tags

    # Counting [anchor, target) aligns a non-teaching anchor to the next valid day,
    # including when the break is longer than two months.
    steps = _is_school_day.offset(anchor_d, target_date)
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
    if not anchor_week and offline_cfg.get("anchor_day") is not None and not isinstance(offline_cfg.get("anchor_day"), bool):
        try:
            d_int = int(offline_cfg["anchor_day"])
            if 1 <= d_int <= 10:
                anchor_week = "A" if d_int <= 5 else "B"
        except (TypeError, ValueError):
            return None, events, tags

    if calibration and calibration.get("anchor_date") and (calibration.get("anchor_week") or calibration.get("anchor_day")):
        cal_anchor_d = _safe_parse_date(calibration["anchor_date"])
        if cal_anchor_d is not None and (target_date >= cal_anchor_d or not anchor_str):
            anchor_str = calibration["anchor_date"]
            if calibration.get("anchor_week"):
                anchor_week = calibration["anchor_week"]
            elif calibration.get("anchor_day") is not None and not isinstance(calibration.get("anchor_day"), bool):
                try:
                    d_cal = int(calibration["anchor_day"])
                    if 1 <= d_cal <= 10:
                        anchor_week = "A" if d_cal <= 5 else "B"
                except (TypeError, ValueError):
                    return None, events, tags

    if not anchor_str or not anchor_week:
        return None, events, tags

    anchor_d = _safe_parse_date(anchor_str)
    if anchor_d is None:
        return None, events, tags

    try:
        parity = normalize_week_parity(str(anchor_week))
    except (TypeError, ValueError):
        return None, events, tags
    # Align weekend anchors (Sat/Sun) forward to the upcoming Monday so setting Week A/B on a weekend never inverts the year
    if anchor_d.weekday() >= 5:
        anchor_monday = anchor_d + timedelta(days=7 - anchor_d.weekday())
    else:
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
    cycle_url = str(school_cfg.get("cycle_ics_url") or "").strip()
    events_url = str(school_cfg.get("events_ics_url") or "").strip()
    source_key = hashlib.sha256(f"{cycle_url}\n{events_url}".encode()).hexdigest()
    existing = _load_legacy_cache()
    if not existing or existing.get("source_key") != source_key or not cycle_url:
        existing = None
    now_ts = time.time()

    if (
        not force
        and existing
        and isinstance(existing.get("synced_at_ts"), (int, float))
        and (now_ts - float(existing["synced_at_ts"])) < ttl
        and existing.get("cycle_days")
    ):
        return existing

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
        parsed_cycle_evs = _fetch_calendar_events(cycle_url)
        cycle_days = _extract_cycle_days_from_events(parsed_cycle_evs)
        if not cycle_days:
            raise ValueError("日曆沒有可辨識的循環日。")
        event_ranges = _build_event_ranges(parsed_cycle_evs, exclude_pure_cycle_markers=True)
        if events_url and events_url != cycle_url:
            ext_ev = _build_event_ranges(_fetch_calendar_events(events_url), exclude_pure_cycle_markers=True)
            event_ranges = _merge_calendar_events(ext_ev, event_ranges)
        now_local = get_local_now()
        payload = {
            "source_key": source_key,
            "synced_at_ts": now_ts,
            "synced_at_local": now_local.strftime("%Y-%m-%d %H:%M HKT"),
            "cycle_days_count": len(cycle_days),
            "event_ranges_count": len(event_ranges),
            "cycle_days": cycle_days,
            "event_ranges": event_ranges,
            "live_ok": True,
        }
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=CACHE_PATH.parent,
                prefix=".calendar_cache.",
                suffix=".tmp",
                encoding="utf-8",
                delete=False,
            ) as tmp_f:
                tmp_path = tmp_f.name
                tmp_f.write(json.dumps(payload, ensure_ascii=False, indent=2))
            os.replace(tmp_path, CACHE_PATH)
        except Exception:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise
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
    if isinstance(target, datetime):
        d = _to_local_dt(target).date()
    elif isinstance(target, str):
        d = parse_flexible_date(target)
    else:
        d = target
    iso = d.isoformat()
    school_cfg = config.get("school") or {}
    calendar_mode = school_cfg.get("calendar_mode", "ics")
    offline_cfg = config.get("offline_config") or school_cfg.get("offline_config") or {}
    raw_school_len = school_cfg.get("cycle_length")
    raw_off_len = offline_cfg.get("cycle_length")
    is_placeholder_len = bool(
        offline_cfg.get("cycle_length_placeholder")
        or offline_cfg.get("directory_source") in ("ics_events", "web_calendar", "ics_events_only", "web_calendar_only")
    )
    if raw_school_len and (
        not raw_off_len
        or (not is_placeholder_len and int(raw_school_len) > int(raw_off_len))
    ):
        offline_cfg = {**offline_cfg, "cycle_length": int(raw_school_len)}
    calibration = config.get("calibration")
    cal_data = cal if cal is not None else sync_calendar(config, force=False)
    event_ranges = [
        ev for ev in (cal_data.get("event_ranges") or [])
        if isinstance(ev, dict) and isinstance(ev.get("start"), str) and isinstance(ev.get("end"), str)
    ]
    explicit_makeup_days = _extract_explicit_makeup_ordinals(cal_data.get("cycle_days"))

    cal_suspended = set((calibration or {}).get("suspended_dates") or [])
    is_cal_suspended = iso in cal_suspended
    has_shifted_suspension = any(
        (sd_obj := _safe_parse_date(sd)) is not None and sd_obj <= d
        for sd in cal_suspended
    )
    cal_anchor_parsed = _safe_parse_date((calibration or {}).get("anchor_date"))
    cal_has_anchor_val = bool((calibration or {}).get("anchor_day") or (calibration or {}).get("anchor_week"))
    is_cal_active = bool(cal_anchor_parsed is not None and cal_has_anchor_val and d >= cal_anchor_parsed)

    calibration_applied = False
    effective_label_mode = calendar_mode
    if calendar_mode == "weekly":
        cycle_day, events, tags = compute_weekly_day(
            d,
            offline_cfg,
            calibration=calibration,
            ics_events=event_ranges,
        )
        calibration_applied = bool(is_cal_suspended)
    elif calendar_mode == "odd_even":
        cal_cycle_days = cal_data.get("cycle_days") or {}
        same_week_parity_offset: int | None = None
        if not is_cal_suspended and not is_cal_active and iso not in cal_cycle_days and d.weekday() < 5:
            week_mon = d - timedelta(days=d.weekday())
            for wd_i in range(5):
                peer_iso = (week_mon + timedelta(days=wd_i)).isoformat()
                peer_val = cal_cycle_days.get(peer_iso)
                if isinstance(peer_val, int) and not isinstance(peer_val, bool) and 1 <= peer_val <= 10:
                    same_week_parity_offset = 0 if peer_val <= 5 else 5
                    break
        if not is_cal_suspended and not is_cal_active and (iso in cal_cycle_days or same_week_parity_offset is not None):
            school_days, events, tags = _prepare_calendar_context(d, offline_cfg, calibration=calibration, ics_events=event_ranges)
            cycle_day = cal_cycle_days.get(iso) if iso in cal_cycle_days else (same_week_parity_offset + d.weekday() + 1)
            if not school_days(d) or d.weekday() >= 5:
                cycle_day = None
        else:
            cycle_day, events, tags = compute_odd_even_day(
                d,
                offline_cfg,
                calibration=calibration,
                ics_events=event_ranges,
            )
            cal_anchor_used = bool(
                is_cal_active
                or (cal_anchor_parsed is not None and cal_has_anchor_val and not offline_cfg.get("anchor_date") and cycle_day is not None)
            )
            calibration_applied = bool(cal_anchor_used or is_cal_suspended)
    elif calendar_mode == "offline":
        cycle_day, events, tags = compute_offline_cycle_day(
            d,
            offline_cfg,
            calibration=calibration,
            ics_events=event_ranges,
        )
        cal_anchor_used = bool(
            is_cal_active
            or (cal_anchor_parsed is not None and cal_has_anchor_val and not offline_cfg.get("anchor_date") and cycle_day is not None)
        )
        calibration_applied = bool(cal_anchor_used or is_cal_suspended or has_shifted_suspension)
    elif calendar_mode == "snapshot":
        snap_off_merged = {
            "cycle_length": offline_cfg.get("cycle_length") or school_cfg.get("cycle_length") or len(config.get("cycle_days") or {}) or 6,
            "use_hk_holidays": offline_cfg.get("use_hk_holidays", True),
            "school_weekdays": offline_cfg.get("school_weekdays") or [0, 1, 2, 3, 4],
            "holidays": offline_cfg.get("holidays") or [],
            "exams": offline_cfg.get("exams") or [],
            "compressed": offline_cfg.get("compressed") or [],
            **{k: v for k, v in offline_cfg.items() if k in ("anchor_date", "anchor_day", "anchor_week", "term_start", "term_end")},
        }
        if is_cal_suspended or is_cal_active:
            if offline_cfg.get("anchor_week") or (calibration and calibration.get("anchor_week")):
                effective_label_mode = "odd_even"
                cycle_day, events, tags = compute_odd_even_day(
                    d,
                    snap_off_merged,
                    calibration=calibration,
                    ics_events=event_ranges,
                )
            else:
                cycle_day, events, tags = compute_offline_cycle_day(
                    d,
                    snap_off_merged,
                    calibration=calibration,
                    ics_events=event_ranges,
                    extra_school_days=explicit_makeup_days,
                )
            calibration_applied = True
        else:
            cycle_days = cal_data.get("cycle_days") or {}
            if iso in cycle_days:
                _is_sch_d, events, tags = _prepare_calendar_context(
                    d, snap_off_merged, calibration=calibration, ics_events=event_ranges,
                    extra_school_days=explicit_makeup_days,
                )
                cycle_day = cycle_days.get(iso)
                in_term = _is_sch_d.start <= d.toordinal() < _is_sch_d.end
                # Preserve explicit Saturday make-up cycle days in snapshots while still honoring holidays/exams/term bounds
                if "holiday" in tags or "exam" in tags or not in_term:
                    cycle_day = None
                if offline_cfg.get("anchor_week"):
                    effective_label_mode = "odd_even"
            elif offline_cfg.get("anchor_week"):
                effective_label_mode = "odd_even"
                cycle_day, events, tags = compute_odd_even_day(
                    d,
                    snap_off_merged,
                    calibration=calibration,
                    ics_events=event_ranges,
                )
            elif offline_cfg.get("anchor_date"):
                cycle_day, events, tags = compute_offline_cycle_day(
                    d,
                    snap_off_merged,
                    calibration=calibration,
                    ics_events=event_ranges,
                    extra_school_days=explicit_makeup_days,
                )
                calibration_applied = bool(has_shifted_suspension)
            else:
                _, events, tags = _prepare_calendar_context(
                    d, snap_off_merged, calibration=calibration, ics_events=event_ranges,
                    extra_school_days=explicit_makeup_days,
                )
                cycle_day = None
    elif is_cal_suspended or is_cal_active:
        # Typhoon / Black Rain manual calibration overrides .ics on suspended_dates and from anchor_date onward
        cal_off_cfg: dict[str, Any] = {
            "cycle_length": school_cfg.get("cycle_length") or len(config.get("cycle_days") or {}) or 6,
            "use_hk_holidays": offline_cfg.get("use_hk_holidays", True),
            "school_weekdays": offline_cfg.get("school_weekdays") or [0, 1, 2, 3, 4],
            "holidays": offline_cfg.get("holidays") or [],
            "exams": offline_cfg.get("exams") or [],
            "compressed": offline_cfg.get("compressed") or [],
        }
        if offline_cfg.get("term_start"):
            cal_off_cfg["term_start"] = offline_cfg["term_start"]
        if offline_cfg.get("term_end"):
            cal_off_cfg["term_end"] = offline_cfg["term_end"]
        cycle_day, events, tags = compute_offline_cycle_day(
            d,
            cal_off_cfg,
            calibration=calibration,
            ics_events=event_ranges,
            extra_school_days=explicit_makeup_days,
        )
        calibration_applied = True
    elif calendar_mode == "hybrid":
        cycle_days = cal_data.get("cycle_days") or {}
        if iso in cycle_days:
            _is_sch_d, events, tags = _prepare_calendar_context(
                d, offline_cfg, calibration=calibration, ics_events=event_ranges,
                extra_school_days=explicit_makeup_days,
            )
            cycle_day = cycle_days.get(iso)
            in_term = _is_sch_d.start <= d.toordinal() < _is_sch_d.end
            if "holiday" in tags or "exam" in tags or not in_term:
                cycle_day = None
        else:
            cycle_day, events, tags = compute_offline_cycle_day(
                d, offline_cfg, calibration=calibration, ics_events=event_ranges,
                extra_school_days=explicit_makeup_days,
            )
            calibration_applied = bool(has_shifted_suspension)
    else:
        cycle_days = cal_data.get("cycle_days") or {}
        cycle_day = cycle_days.get(iso)
        events = []
        tags = set()
        for ev in event_ranges:
            if ev["start"] <= iso <= ev["end"]:
                summary = str(ev.get("summary") or "").strip()
                if summary:
                    events.append(summary)
                raw_tags = ev.get("tags")
                if isinstance(raw_tags, list):
                    tags.update(str(t) for t in raw_tags if isinstance(t, str))
        if "holiday" in tags or "exam" in tags:
            cycle_day = None

    lang = normalize_lang(config.get("language"))
    is_weekend = d.weekday() >= 5
    is_holiday = "holiday" in tags
    is_compressed = "compressed" in tags
    is_exam = "exam" in tags
    lessons = _resolve_lessons(config, cycle_day, is_compressed) if cycle_day else []
    saved_tip = (config.get("day_tips") or {}).get(str(cycle_day), "") if cycle_day else ""
    tip = resolve_day_tip(saved_tip, lessons, lang=lang) if cycle_day else ""
    loc_events = [localize_event_text(ev, lang) for ev in events]

    return {
        "date": iso,
        "weekday": weekday_name(d.weekday(), lang),
        "is_weekend": is_weekend,
        "cycle_day": cycle_day,
        "cycle_label": format_cycle_slot_label(cycle_day, effective_label_mode, lang=lang),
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
    current = _to_local_dt(now_dt)
    today = current.date()
    cal_data = cal if cal is not None else sync_calendar(config, force=False)
    today_info = get_day_info(config, today, cal=cal_data)

    def _coerce_hm(raw_hm: Any, default_hm: tuple[int, int] = (15, 35)) -> tuple[int, int]:
        if isinstance(raw_hm, (list, tuple)) and len(raw_hm) >= 2:
            try:
                hour, minute = int(raw_hm[0]), int(raw_hm[1])
                if 0 <= hour < 24 and 0 <= minute < 60:
                    return hour, minute
            except (TypeError, ValueError, OverflowError):
                pass
        return default_hm

    bell = config.get("bell_schedule") or {}
    reg_hm = _coerce_hm((bell.get("regular") or {}).get("dismissal_hm"), (15, 35))
    cmp_cfg = bell.get("compressed") or {}
    cmp_hm = _coerce_hm(cmp_cfg.get("dismissal_hm"), reg_hm) if cmp_cfg.get("dismissal_hm") else reg_hm
    cutoff_hm = cmp_hm if today_info["is_compressed"] else reg_hm
    # A per-day lesson can run past a preset bell (e.g. a period 10 lab).
    # Use the times resolved for this day, including compressed periods.
    for lesson in today_info["lessons"]:
        span = _parse_time_span_minutes(str(lesson.get("time") or ""))
        if span:
            cutoff_hm = max(cutoff_hm, divmod(span[1], 60))

    if today_info["cycle_day"] and (current.hour, current.minute) < cutoff_hm:
        return {
            "info": today_info,
            "delta_days": 0,
            "is_today_ongoing": True,
            "intervening_events": [],
            "not_found": False,
        }

    intervening: list[dict[str, Any]] = []
    for offset in range(1, min(max_lookahead_days, (date.max - today).days) + 1):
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
        if cand_info["events"] and not cand_info["is_weekend"]:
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


def compact_lesson_chain(
    lessons: list[dict[str, Any]],
    subjects_cfg: dict[str, Any],
    *,
    lang: str = "zh-Hant",
) -> str:
    """Merge consecutive identical subjects into clean backtick pills for mobile-friendly Embeds."""
    if not lessons:
        return ""
    norm_lang = normalize_lang(lang)
    grouped: list[tuple[str, int]] = []
    last_period: int | None = None
    for item in lessons:
        subj = item["subject"]
        raw_p = item.get("period")
        cur_p = int(raw_p) if isinstance(raw_p, int) or (isinstance(raw_p, str) and raw_p.isdigit()) else None
        if grouped and grouped[-1][0] == subj and cur_p is not None and last_period is not None and cur_p == last_period + 1:
            grouped[-1] = (subj, grouped[-1][1] + 1)
        else:
            grouped.append((subj, 1))
        last_period = cur_p

    tokens: list[str] = []
    for subj, cnt in grouped:
        meta = lookup_subject_meta(subj, subjects_cfg, lang=norm_lang)
        if norm_lang == "zh-Hans":
            disp_subj = to_zh_hans(subj)
        elif norm_lang == "en" and re.search(r"[\u4e00-\u9fff]", subj):
            disp_subj = meta.get("name") or subj
        else:
            disp_subj = subj
        label = f"{disp_subj}×{cnt}" if cnt > 1 else disp_subj
        base_code = normalize_subject_code_base(subj)
        emoji = meta.get("emoji", "")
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
    norm = (
        str(raw or "")
        .replace("：", ":")
        .replace(".", ":")
        .replace("～", "-")
        .replace("〜", "-")
        .replace("－", "-")
        .replace("−", "-")
        .replace("—", "-")
    )
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*[-–~至到]\s*(\d{1,2}):(\d{2})\s*$", norm)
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
    now_dt = _to_local_dt(now_dt)
    if not lessons or target_date_iso != now_dt.date().isoformat():
        return None

    timed: list[tuple[int, int, dict[str, Any]]] = []
    untimed: list[int] = []
    for item in lessons:
        span = _parse_time_span_minutes(str(item.get("time") or ""))
        if span is not None:
            timed.append((span[0], span[1], item))
        else:
            untimed.append(int(item["period"]))
    if not timed:
        return None

    timed.sort(key=lambda t: (t[0], int(t[2]["period"])))
    # A missing bell is not a free period. Only make a prediction between
    # two known times if no scheduled lesson falls in that gap.
    def unknown_before(index: int) -> bool:
        prev = int(timed[index - 1][2]["period"]) if index else 0
        following = int(timed[index][2]["period"]) if index < len(timed) else None
        return any(period > prev and (following is None or period < following) for period in untimed)

    now_min = now_dt.hour * 60 + now_dt.minute
    subj_map = subjects_cfg or {}

    norm_lang = normalize_lang(lang)

    def _brief(item: dict[str, Any]) -> str:
        subj = str(item.get("subject") or "")
        meta = lookup_subject_meta(subj, subj_map, lang=norm_lang)
        zh = str(meta.get("name") or "")
        if norm_lang == "zh-Hans":
            disp_subj = to_zh_hans(subj)
        elif norm_lang == "en" and re.search(r"[\u4e00-\u9fff]", subj) and zh:
            disp_subj = zh
        else:
            disp_subj = subj
        same_name = to_zh_hans(zh).upper() == to_zh_hans(disp_subj).upper()
        label = f"P{item['period']} {disp_subj}" + (f" {zh}" if zh and not same_name else "")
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
            if idx + 1 < len(timed) and not unknown_before(idx + 1):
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
            if unknown_before(idx):
                return None
            wait = s_min - now_min
            start_hhmm = f"{s_min // 60:02d}:{s_min % 60:02d}"
            cur_b = _brief(item)
            if wait <= 90:
                banner = tr(
                    lang,
                    f"⏭️ **距離下一節還有 `{wait}` 分鐘：{cur_b}**（`{start_hhmm}` 開始）",
                    f"⏭️ **Next in `{wait}` min: {cur_b}** (starts `{start_hhmm}`)",
                )
            elif idx == 0:
                banner = tr(
                    lang,
                    f"🌅 **今日首節（`{start_hhmm}`）：{cur_b}**",
                    f"🌅 **First Period (`{start_hhmm}`): {cur_b}**",
                )
            else:
                wh, wm = divmod(wait, 60)
                wait_txt = f"{wh} 小時 {wm} 分鐘" if wm else f"{wh} 小時"
                wait_en = f"{wh}h {wm}m" if wm else f"{wh}h"
                banner = tr(
                    lang,
                    f"⏭️ **距離下一節還有 `{wait_txt}`：{cur_b}**（`{start_hhmm}` 開始）",
                    f"⏭️ **Next in `{wait_en}`: {cur_b}** (starts `{start_hhmm}`)",
                )
            return {
                "state": "before" if idx == 0 else "upcoming",
                "active_period": None,
                "next_period": int(item["period"]),
                "remaining_min": None,
                "wait_min": wait,
                "banner": banner,
            }

    if unknown_before(len(timed)):
        return None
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
    current = _to_local_dt(now_dt)
    today = current.date()
    custom_q = (custom or "").strip()
    lang = normalize_lang(config.get("language"))

    if custom_q:
        q_low = custom_q.lower()
        cal_mode = (config.get("school") or {}).get("calendar_mode", "offline")

        # Support shifted 7-day week stepping ('week:YYYY-MM-DD') from ◀️ / ▶️ on week overview cards
        m_wk_range = re.fullmatch(r"week\s*:\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2})", q_low)
        if m_wk_range:
            wk_start = _safe_parse_date(m_wk_range.group(1))
            if wk_start is not None and 1900 <= wk_start.year <= 2100:
                return {
                    "kind": "week",
                    "mode": "week",
                    "start_date": wk_start.isoformat(),
                    "end_date": (wk_start + timedelta(days=6)).isoformat(),
                    "today_iso": today.isoformat(),
                    "days": [get_day_info(config, wk_start + timedelta(days=i), cal=cal) for i in range(7)],
                    "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
                    "sync_banner": sync_banner,
                    "language": lang,
                }
            return {
                "kind": "error",
                "mode": "custom",
                "message": tr(lang, f"日期範圍 `{custom_q}` 超出支援範圍。", f"Date range `{custom_q}` is out of supported range."),
                "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
                "language": lang,
            }

        rel_kw_map = {
            "今天": 0, "今日": 0, "today": 0,
            "明天": 1, "明日": 1, "tomorrow": 1,
            "後天": 2, "后天": 2,
            "昨天": -1, "昨日": -1, "yesterday": -1,
        }
        target: date | None = None
        if q_low in rel_kw_map:
            target = today + timedelta(days=rel_kw_map[q_low])

        # Weekday queries (Mon..Sun / 週一..週日 / 禮拜一..禮拜日):
        # - In Fixed Weekly (Primary) mode, Mon..Fri jump directly to slots 1..5.
        # - In Cycle Day / Odd-Even / Live .ics modes, resolve to the nearest upcoming calendar date for that weekday!
        wd_direct_map = {
            "mon": 0, "monday": 0, "週一": 0, "周一": 0, "星期一": 0, "禮拜一": 0, "礼拜一": 0,
            "tue": 1, "tues": 1, "tuesday": 1, "週二": 1, "周二": 1, "星期二": 1, "禮拜二": 1, "礼拜二": 1,
            "wed": 2, "wednesday": 2, "週三": 2, "周三": 2, "星期三": 2, "禮拜三": 2, "礼拜三": 2,
            "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "週四": 3, "周四": 3, "星期四": 3, "禮拜四": 3, "礼拜四": 3,
            "fri": 4, "friday": 4, "週五": 4, "周五": 4, "星期五": 4, "禮拜五": 4, "礼拜五": 4,
            "sat": 5, "saturday": 5, "週六": 5, "周六": 5, "星期六": 5, "禮拜六": 5, "礼拜六": 5,
            "sun": 6, "sunday": 6, "週日": 6, "周日": 6, "週天": 6, "周天": 6, "星期日": 6, "星期天": 6, "禮拜日": 6, "礼拜日": 6, "禮拜天": 6, "礼拜天": 6,
        }
        if target is None and q_low in wd_direct_map:
            wd_idx = wd_direct_map[q_low]
            wd_slot = wd_idx + 1
            if cal_mode == "weekly" and 1 <= wd_slot <= 5 and str(wd_slot) in (config.get("cycle_days") or {}):
                lessons_wd = _resolve_lessons(config, wd_slot, compressed=False)
                saved_tip_wd = (config.get("day_tips") or {}).get(str(wd_slot), "")
                return {
                    "kind": "cycle",
                    "mode": "custom",
                    "cycle_day": wd_slot,
                    "cycle_label": format_cycle_slot_label(wd_slot, "weekly", lang=lang),
                    "lessons": lessons_wd,
                    "tip": resolve_day_tip(saved_tip_wd, lessons_wd, lang=lang),
                    "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
                    "sync_banner": None,
                    "language": lang,
                }
            # Non-weekly (or Sat/Sun): map to nearest upcoming calendar date matching this weekday
            day_offset = (wd_idx - today.weekday()) % 7
            target = today + timedelta(days=day_offset)

        # Support Odd/Even Week queries such as 'Week A Mon', 'Week B (Wed)', 'A週 週一', '單週 週一', 'A1'..'B5'
        m_wk = re.fullmatch(
            r"(?:(?:week|wk|周|週)\s*([ab])|([ab])[週周]?|([單单])[週周]?|([雙双])[週周]?)\s*[-:/（(\s]*\s*"
            r"(monday|mon|tuesday|tues|tue|wednesday|wed|thursday|thurs|thur|thu|friday|fri|[週周]?[一二三四五]|星期[一二三四五]|[禮礼]拜[一二三四五]|[1-5])"
            r"\s*[）)]?",
            q_low,
            re.I,
        )
        if m_wk:
            wk_tok = (m_wk.group(1) or m_wk.group(2) or m_wk.group(3) or m_wk.group(4) or "").upper()
            wk_idx = 1 if wk_tok in ("B", "雙", "双") else 0
            wd_tok = m_wk.group(5).lower()
            wd_map = {
                "mon": 1, "monday": 1, "週一": 1, "周一": 1, "一": 1, "星期一": 1, "禮拜一": 1, "礼拜一": 1, "1": 1,
                "tue": 2, "tues": 2, "tuesday": 2, "週二": 2, "周二": 2, "二": 2, "星期二": 2, "禮拜二": 2, "礼拜二": 2, "2": 2,
                "wed": 3, "wednesday": 3, "週三": 3, "周三": 3, "三": 3, "星期三": 3, "禮拜三": 3, "礼拜三": 3, "3": 3,
                "thu": 4, "thur": 4, "thurs": 4, "thursday": 4, "週四": 4, "周四": 4, "四": 4, "星期四": 4, "禮拜四": 4, "礼拜四": 4, "4": 4,
                "fri": 5, "friday": 5, "週五": 5, "周五": 5, "五": 5, "星期五": 5, "禮拜五": 5, "礼拜五": 5, "5": 5,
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
                    "tip": resolve_day_tip(saved_tip_wk, lessons_wk, lang=lang),
                    "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
                    "sync_banner": None,
                    "language": lang,
                }

        day_num_q: int | None = None
        m_day = re.fullmatch(r"(?:cycle\s*day\s*|day\s*|d\s*)([1-9]\d?)", q_low)
        if m_day:
            day_num_q = int(m_day.group(1))
        else:
            day_num_q = chinese_day_number(custom_q)
            if day_num_q is None:
                marker = re.fullmatch(rf"(?:cycle\s*day|day)\s*({ROMAN_PATTERN}|[a-h])", q_low, re.I)
                if marker:
                    token = marker.group(1).upper()
                    day_num_q = ROMAN_DAY_MAP.get(token) or LETTER_DAY_MAP.get(token)

        if day_num_q is not None:
            day_num = day_num_q
            if str(day_num) not in (config.get("cycle_days") or {}):
                miss_lbl = format_cycle_slot_label(day_num, cal_mode, lang=lang) or f"Day {day_num}"
                return {
                    "kind": "error",
                    "mode": "custom",
                    "message": tr(lang, f"你的課表裡找不到 `{miss_lbl}` 哦。", f"`{miss_lbl}` was not found in your timetable."),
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
                "tip": resolve_day_tip(saved_tip_day, lessons_day, lang=lang),
                "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
                "sync_banner": None,
                "language": lang,
            }

        if target is None:
            m_iso = re.fullmatch(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?", custom_q)
            if m_iso:
                try:
                    target = date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
                except ValueError:
                    return {
                        "kind": "error",
                        "mode": "custom",
                        "message": tr(lang, f"日期 `{custom_q}` 無效，請重新檢查。", f"Invalid date `{custom_q}`."),
                        "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
                        "language": lang,
                    }
            else:
                m_md = re.fullmatch(r"(\d{1,2})[-/.月](\d{1,2})日?", custom_q)
                if m_md:
                    month, day_val = int(m_md.group(1)), int(m_md.group(2))
                    # HK academic year boundary: Sep-Dec -> Sep starts current year (Jan-Aug next year);
                    # Jul-Aug summer window -> upcoming Sep & summer stay in current year (Jan-Jun next year);
                    # Jan-Jun -> Sep-Dec belong to previous calendar year.
                    if today.month >= 9:
                        year = today.year if month >= 9 else today.year + 1
                    elif today.month >= 7:
                        year = today.year if month >= 7 else today.year + 1
                    else:
                        year = today.year - 1 if month >= 9 else today.year
                    try:
                        target = date(year, month, day_val)
                    except ValueError:
                        return {
                            "kind": "error",
                            "mode": "custom",
                            "message": tr(lang, f"日期 `{custom_q}` 不存在，請重新檢查。", f"Date `{custom_q}` does not exist."),
                            "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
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
            "today_iso": today.isoformat(),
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
    if res["is_today_ongoing"]:
        ls_state = (live_status or {}).get("state")
        if ls_state == "before":
            rel_lbl = tr(lang, "今天（尚未開課）", "Today (Before School)")
        elif ls_state == "finished":
            rel_lbl = tr(lang, "今天（已完課）", "Today (Finished)")
        elif ls_state is None:
            rel_lbl = _relative_label(0, lang)
        else:
            rel_lbl = tr(lang, "今天（上課中）", "Today (In Session)")
    else:
        rel_lbl = _relative_label(res["delta_days"], lang)
    return {
        "kind": "single",
        "mode": "refresh" if sync_banner is not None else "next_school",
        "heading_prefix": tr(lang, "🎒 下一個上課天", "🎒 Next School Day"),
        "relative_label": rel_lbl,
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
    off_cfg = dict((school or {}).get("offline_config") or {})
    eff_cycle_len = (school or {}).get("cycle_length", 6)
    if school and (
        off_cfg.get("cycle_length_placeholder")
        or off_cfg.get("directory_source") in ("ics_events", "web_calendar", "ics_events_only", "web_calendar_only")
    ):
        eff_cycle_len = calibration_cycle_length(school, user.get("cycle_days") or {}, user.get("raw_class_template"))
        off_cfg["cycle_length"] = eff_cycle_len
    return {
        "school": {
            "school_key": (school or {}).get("school_key", ""),
            "name": (school or {}).get("name") or tr(lang, "未設定學校", "School Not Set"),
            "short_name": (school or {}).get("short_name") or (school or {}).get("name") or tr(lang, "學校", "School"),
            "calendar_mode": (school or {}).get("calendar_mode", "offline"),
            "cycle_length": eff_cycle_len,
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
        "offline_config": off_cfg,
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
    track_metrics: bool = True,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """
    Build structured schedule payload + runtime user_config for a Discord user in SQLite.
    Returns (payload, runtime_config). runtime_config is None if user has no profile yet.
    """
    user = db.get_user(discord_user_id)
    if user is None:
        return {"kind": "unconfigured", "language": normalize_lang(None)}, None

    # Lazy self-healing sync runs BEFORE checking school_key/lessons so newly joined unbound students self-heal
    managed_cls: dict[str, Any] | None = None
    mc_id = str(user.get("managed_class_id") or "").strip()
    if mc_id:
        managed_cls = db.get_managed_class(mc_id)
        if managed_cls is not None and int(user.get("synced_class_version") or 0) < int(managed_cls["version"]):
            from class_sync_service import sync_member_to_class

            sync_member_to_class(db, discord_user_id, managed_cls, only_if_outdated=True)
            user = db.get_user(discord_user_id)
            if user is None:
                return {"kind": "unconfigured", "language": normalize_lang(None)}, None
            managed_cls = db.get_managed_class(user.get("managed_class_id") or "")

    has_lessons = bool(user and any((user.get("cycle_days") or {}).values()))
    if not user.get("school_key") and not has_lessons:
        return {"kind": "unconfigured", "language": normalize_lang(user.get("language"))}, None

    school = db.get_school(user["school_key"]) if user.get("school_key") else None
    lang = normalize_lang(user.get("language"))
    mode_key = (mode or "next_school").strip().lower()
    custom_q = (custom or "").strip()

    has_live_ics = bool(school and ((school.get("cycle_ics_url") or "").strip() or (school.get("events_ics_url") or "").strip()))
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
            "has_live_ics": has_live_ics,
        }
    else:
        cal = sync_school_calendar(db, school["school_key"], force=False, lang=lang)

    # A refresh can discover a longer cycle. Use the length from the same
    # calendar result for the very first card as well as future cache hits.
    if school and cal.get("cycle_length"):
        school = {**school, "cycle_length": cal["cycle_length"]}
    runtime_cfg = build_runtime_user_config(user, school)
    payload = _build_payload_with_cal(
        runtime_cfg,
        cal,
        mode=("next_school" if (mode_key == "refresh" and not custom_q) else mode),
        custom=custom_q,
        now_dt=now_dt,
        sync_banner=sync_banner,
    )
    payload["calibration_active"] = bool(user.get("calibration"))
    payload["calendar_mode"] = (
        school.get("calendar_mode", "offline")
        if school is not None
        else ("timetable_only" if has_lessons else "unconfigured")
    )
    payload["has_live_ics"] = has_live_ics
    if managed_cls is not None:
        if track_metrics and payload.get("kind") != "error":
            db.increment_managed_class_query_count(managed_cls["class_id"])
        payload["class_sync"] = {
            "class_id": managed_cls["class_id"],
            "class_name": managed_cls.get("class_name") or "",
            "version": int(managed_cls["version"]),
            "last_change_note": managed_cls.get("last_change_note") or "",
            "updated_at": managed_cls.get("updated_at") or "",
            "calibration_from_class": bool(
                user.get("calibration_source") == "class" and user.get("calibration")
            ),
        }
    return payload, runtime_cfg
