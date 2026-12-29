"""Per-school refresh, fallbacks and cache updates."""
from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from typing import Any
from db import TimetableDB
from ops_metrics import record_metrics
from models import CalendarEvent, School
from i18n import normalize_lang, to_zh_hans, tr
from ics_utils import _build_event_ranges, _extract_cycle_days_from_events
from ssrf_guard import MAX_ICS_BYTES, SafeFetchResult, FetchBlockedError, SSRFBlockedError
from calendar_feed import _parse_complete_calendar
from schedule_clock import get_local_now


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


# Persist stable reasons, never the transport exception for known fetch failures.
_FEED_FAILURES = {
    "cloudflare": ("學校官網啟用了 Cloudflare 防爬蟲保護，請改用公開 .ics 或離線循環。",
                   "Blocked by school Cloudflare / anti-bot protection (HTTP 403/503)."),
    "login_wall": ("學校內聯網需要登入，請改用公開 .ics 或離線循環。",
                   "School intranet login required (no public .ics feed)."),
    "timeout": ("連線逾時，請稍後再試。", "Connection timed out while contacting the school server."),
    "forbidden": ("學校伺服器拒絕訪問。", "School server denied access (HTTP 401/403)."),
    "too_large": ("校曆檔案超過大小上限。", "Calendar file exceeds the safety size limit."),
    "url": ("校曆連結未通過安全檢查。", "URL blocked by HTTPS / SSRF security policy."),
    "network_error": ("無法連線至學校伺服器。", "Unable to connect to the school server."),
    "http_error": ("學校伺服器暫時無法提供校曆。", "School server fetch failed."),
    "opt_out": ("此網站已退出校曆目錄。", "This site opted out of the calendar directory."),
}


def _failure_reason(error: Exception) -> str:
    if isinstance(error, SSRFBlockedError):
        return "feed:url"
    if isinstance(error, FetchBlockedError):
        code = error.reason_code if error.reason_code in _FEED_FAILURES else "network_error"
        return f"feed:{code}"
    if isinstance(error, TimeoutError):
        return "feed:timeout"
    return str(error)[:160] or "Calendar refresh failed"


def _localize_sync_error(raw_err: str, lang: str) -> str:
    """Localize fetcher / SSRF error messages for zh-Hant, zh-Hans, and en refresh banners."""
    norm = normalize_lang(lang)
    txt = str(raw_err or "").strip()
    if txt.startswith("feed:") and (labels := _FEED_FAILURES.get(txt[5:])):
        return tr(lang, *labels)
    # Unversioned caches contain plain messages from earlier releases.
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


def _fetch_calendar_events(
    url: str, *, fetch: Callable[..., SafeFetchResult], incomplete_rules: list[str] | None = None
) -> list[dict[str, str]]:
    return _parse_complete_calendar(
        fetch(url, max_bytes=MAX_ICS_BYTES).body,
        incomplete_rules=incomplete_rules,
    )


def _merge_calendar_events(*groups: list[CalendarEvent]) -> list[CalendarEvent]:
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


def _calendar_result(school: School | None, lang: str) -> dict[str, Any]:
    row: Mapping[str, Any] = school or {}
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
    if error and not partial and row.get("synced_at_ts") and label:
        label = tr(lang, f"⚠️ 沿用快取 {label}", f"⚠️ Cached as of {label}")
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
    fetch: Callable[..., SafeFetchResult],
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

        # A source change clears last_error along with its cached data.
        retrying = bool(school["last_error"] and school["last_error"] != _PARTIAL_RRULE)
        if not retrying:
            db.refresh_backoff.reset(school_key)
        elif not force and db.refresh_backoff.waiting(school_key):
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
        elif not force and cache_fresh and not retrying:
            return _calendar_result(school, lang)

        started = time.perf_counter()
        # Activity-only refreshes must not erase a pack's explicit cycle dates.
        days = school["cache_cycle_days"] if not cycle_url else {}
        events: list[CalendarEvent] = []
        next_ext_events: Any = None
        next_cycle_len: int | None = None
        rrule_warnings: list[str] = []
        error = ""
        try:
            if cycle_url:
                cycle_events = _fetch_calendar_events(cycle_url, fetch=fetch, incomplete_rules=rrule_warnings)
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
                        _fetch_calendar_events(events_url, fetch=fetch, incomplete_rules=rrule_warnings),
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
            error = _failure_reason(err)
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
        retry_in = 0
        if error and error != _PARTIAL_RRULE:
            retry_in = db.refresh_backoff.failed(school_key)
        else:
            db.refresh_backoff.reset(school_key)
        record_metrics("calendar_refresh", started, failed=int(bool(retry_in)),
                       retry_seconds=retry_in, partial=int(error in (_PARTIAL_REFRESH, _PARTIAL_RRULE)))
        updated_len = max(int(school.get("cycle_length") or 6), next_cycle_len or 0)
        return _calendar_result({**school, "cycle_length": updated_len, "cache_cycle_days": days, "cache_events": events,
                                 "synced_at_ts": synced_at, "synced_at_local": label, "last_error": error}, lang)
