"""Find public subscriptions under one time budget, then rank validated feeds."""
from __future__ import annotations

import re
import time
import urllib.parse
from collections.abc import Callable
from typing import Any
from models import CalendarEvent
from ics_utils import (
    DISCOVER_TIME_BUDGET_SECONDS,
    _build_event_ranges,
    _build_www_fallback_url,
    _clean_school_title,
    _extract_candidate_ics_urls as _ics_extract_candidate_ics_urls,
    _extract_cycle_days_from_events,
    _filter_promising_script_urls,
    _find_calendar_pdf_links,
    _find_same_origin_calendar_subpages,
    make_school_key,
)
from ssrf_guard import MAX_ICS_BYTES, SafeFetchResult, FetchBlockedError, SSRFBlockedError
from calendar_feed import _parse_complete_calendar


def discover_school_ics(
    raw_url: str, *, fetch: Callable[..., SafeFetchResult], validate: Callable[..., str],
    include_partial: bool = False, is_excluded: Callable[[str], bool] | None = None,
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

    def _fetch_page(page_url: str) -> SafeFetchResult:
        if is_excluded and is_excluded(page_url):
            raise FetchBlockedError("opt_out", "此網站已退出校曆目錄。")
        # The fetcher validates DNS at request time and on each redirect.
        validate(page_url, resolve_dns=False)
        timeout = _remaining_timeout(8, min_needed=0.5)
        if timeout is None:
            raise FetchBlockedError("timeout", "連線逾時，請稍後再試。")
        return fetch(page_url, timeout=timeout, max_bytes=MAX_ICS_BYTES, is_excluded=is_excluded)

    def candidates_for(page_url: str, text: str) -> list[str]:
        return _ics_extract_candidate_ics_urls(page_url, text, validator=validate)

    direct_candidates = candidates_for(url, "")
    calendar_pdfs: list[str] = []
    found_calendar_subpages: list[str] = []

    if direct_candidates:
        if is_excluded and is_excluded(url):
            raise FetchBlockedError("opt_out", "此網站已退出校曆目錄。")
        validate(url, resolve_dns=False)
        # Google Calendar share/embed links (?cid= / ?src=) often redirect unauthenticated
        # requests to accounts.google.com; probe their derived public basic.ics feeds directly.
        final_url = url
        body = ""
        candidates = list(direct_candidates)
    else:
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
            return _direct_feed(body, final_url, include_partial)

        candidates = candidates_for(final_url, body)
        calendar_pdfs = _find_calendar_pdf_links(final_url, body, on_calendar_subpage=False, limit=2)
        found_calendar_subpages = []

        def _scan_promising_scripts(page_u: str, page_html: str, limit: int) -> None:
            for abs_js in _filter_promising_script_urls(page_u, page_html, limit=limit):
                if len(candidates) >= 2:
                    break
                js_to = _remaining_timeout(4)
                if js_to is None:
                    break
                try:
                    js_res = fetch(abs_js, timeout=js_to, is_excluded=is_excluded)
                    for c in candidates_for(js_res.final_url, js_res.body):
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
                    sub_res = fetch(sub_url, timeout=sub_to, is_excluded=is_excluded)
                except Exception:
                    continue
                if sub_res.final_url not in found_calendar_subpages:
                    found_calendar_subpages.append(sub_res.final_url)
                for c in candidates_for(sub_res.final_url, sub_res.body):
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
            feed = fetch(cand_url, timeout=cand_to, max_bytes=MAX_ICS_BYTES, is_excluded=is_excluded)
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

    return _rank_feeds(probed, final_url, body, include_partial, rrule_warn_by_url, failed_probe_urls, probe_failed)


def _direct_feed(body: str, final_url: str, include_partial: bool) -> dict[str, Any]:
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


def _rank_feeds(
    probed: list[tuple[str, list[dict[str, str]], dict[str, int]]],
    final_url: str, body: str, include_partial: bool, rrule_warn_by_url: dict[str, bool],
    failed_probe_urls: list[str], probe_failed: bool,
) -> dict[str, Any]:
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
    external_ev_ranges: list[CalendarEvent] = []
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
