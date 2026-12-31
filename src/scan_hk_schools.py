#!/usr/bin/env python3
"""
scan_hk_schools.py
Polite concurrent scanner that reads the official Hong Kong Education Bureau (EDB)
open dataset (SCH_LOC_EDB.json), probes each primary & secondary school's public
website via discover_school_ics(include_partial=True) (with SSRF guard & budgets),
and saves all three verified calendar categories into SQLite `schools` table:
  1. Full live cycle-day .ics calendars (calendar_mode='ics')
  2. Live events/holidays-only .ics calendars (Primary='weekly', Secondary='offline' + events_ics_url)
  3. Official dynamic web calendar pages (Primary='weekly', Secondary='offline' + calendar_page_url)

Usage:
  .venv/bin/python scan_hk_schools.py [--level all|secondary|primary] [--workers 4] [--limit 0]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from db import TimetableDB, atomic
from ics_utils import make_school_key
from schedule_engine import discover_school_ics, get_local_now
from ssrf_guard import FetchBlockedError, SSRFBlockedError, safe_fetch_text

BASE_DIR = Path(__file__).resolve().parents[1]
OPT_OUT_PATH = BASE_DIR / "opt_out_hosts.json"
GENERIC_HK_HOLIDAY_TOKEN = "holiday%40group.v.calendar.google.com"

EDB_OPEN_DATA_URL = (
    "https://www.edb.gov.hk/attachment/en/student-parents/sch-info/"
    "sch-search/sch-location-info/SCH_LOC_EDB.json"
)


def _normalize_opt_out_host(raw_item: Any) -> str:
    s = str(raw_item or "").strip()
    if not s:
        return ""
    cand = s if "://" in s else f"https://{s.lstrip('/')}"
    try:
        host = (urllib.parse.urlsplit(cand).hostname or "").strip().lower()
    except ValueError:
        return ""
    host = host.rstrip(".")
    if not host:
        return ""
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        pass
    return host.rstrip(".").removeprefix("www.")


def _host_is_opted_out(url_or_host: str, opt_out: set[str]) -> bool:
    if not opt_out:
        return False
    h = _normalize_opt_out_host(url_or_host)
    if not h:
        return False
    return h in opt_out or any(h.endswith(f".{ex}") for ex in opt_out)


def load_opt_out_hosts() -> set[str]:
    """Load optional excluded hostnames from OPT_OUT_HOSTS env or opt_out_hosts.json."""
    excluded: set[str] = set()
    raw_env = os.getenv("OPT_OUT_HOSTS", "")
    for item in re.split(r"[,;\s]+", raw_env):
        h = _normalize_opt_out_host(item)
        if h:
            excluded.add(h)
    if OPT_OUT_PATH.exists():
        try:
            data = json.loads(OPT_OUT_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                for item in data:
                    h = _normalize_opt_out_host(item)
                    if h:
                        excluded.add(h)
            else:
                print(f"[WARN] {OPT_OUT_PATH.name} must be a JSON list of hostnames.", flush=True)
        except Exception as err:
            print(f"[WARN] Failed reading {OPT_OUT_PATH.name}: {type(err).__name__}: {err}", flush=True)
    return excluded


def _is_generic_holiday_feed(url: str) -> bool:
    low = urllib.parse.unquote((url or "").lower())
    return "holiday@group.v.calendar.google.com" in low or GENERIC_HK_HOLIDAY_TOKEN in (url or "").lower()


def _normalize_edb_url(raw_web: str) -> tuple[str, str, str] | None:
    """Clean raw EDB website field; return (normalized_url, bare_host, path_key) or None."""
    s = (raw_web or "").strip()
    if not s or s.lower() in ("n.a.", "na", "-", "nil", "none", "tbc"):
        return None
    s = re.split(r"[\s,;]+", s, maxsplit=1)[0].strip().rstrip(".")
    if not s:
        return None
    if s.startswith("//"):
        s = "https:" + s
    elif s.lower().startswith("http://"):
        s = "https://" + s[7:]
    elif not s.lower().startswith("https://"):
        s = "https://" + s
    try:
        parsed = urllib.parse.urlsplit(s)
        port = parsed.port
    except ValueError:
        return None
    raw_host = (parsed.hostname or "").strip().lower().rstrip(".")
    host = raw_host.removeprefix("www.")
    if not host or "." not in host:
        return None
    # Strip explicit :80 when upgrading http:// -> https://
    netloc = f"[{raw_host}]" if ":" in raw_host else raw_host
    if port is not None and port not in (80, 443):
        netloc = f"{netloc}:{port}"
    norm_path = parsed.path.rstrip("/")
    norm_url = urllib.parse.urlunsplit(("https", netloc, parsed.path, parsed.query, ""))
    # Preserve case-sensitive paths and non-tracking query parameters in dedup key
    kept_q = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid", "mc_cid", "mc_eid")
    ]
    q_key = urllib.parse.urlencode(sorted(kept_q)) if kept_q else ""
    dedup_path = f"{norm_path}?{q_key}" if q_key else norm_path
    return norm_url, host, dedup_path


def fetch_edb_school_entries(level_filter: str = "all") -> list[dict[str, str]]:
    """Fetch and deduplicate official HK Primary/Secondary school websites from EDB open data."""
    opt_out = load_opt_out_hosts()
    res = safe_fetch_text(EDB_OPEN_DATA_URL, timeout=30, max_bytes=12 * 1024 * 1024)
    rows = json.loads(res.body.lstrip("\ufeff"))

    allowed_levels = {
        "all": {"SECONDARY", "PRIMARY"},
        "secondary": {"SECONDARY"},
        "primary": {"PRIMARY"},
    }.get(level_filter.lower(), {"SECONDARY", "PRIMARY"})

    entry_by_key: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows:
        lvl = str(row.get("SCHOOL LEVEL") or "").strip().upper()
        if lvl not in allowed_levels:
            continue
        cleaned = _normalize_edb_url(str(row.get("WEBSITE") or ""))
        if cleaned is None:
            continue
        norm_url, host, path_key = cleaned
        if _host_is_opted_out(host, opt_out):
            continue
        dedup_key = (host, path_key)
        existing_entry = entry_by_key.get(dedup_key)
        # Prefer SECONDARY over PRIMARY on through-train schools sharing the same URL
        if existing_entry is not None and not (existing_entry["level"] == "PRIMARY" and lvl == "SECONDARY"):
            continue

        zh_name = str(row.get("中文名稱") or "").strip()
        en_name = str(row.get("ENGLISH NAME") or "").strip()
        district = str(row.get("DISTRICT") or "").strip()
        entry_by_key[dedup_key] = {
            "level": lvl,
            "host": host,
            "url": norm_url,
            "zh_name": zh_name,
            "en_name": en_name,
            "district": district,
        }
    return list(entry_by_key.values())


def _format_bilingual_names(entry: dict[str, str], fallback_hint: str) -> tuple[str, str]:
    zh = entry.get("zh_name", "").strip()
    en = entry.get("en_name", "").strip()
    if zh and en:
        full_name = f"{zh} ({en})"[:120]
        short_name = zh[:18]
    elif zh:
        full_name = zh[:120]
        short_name = zh[:18]
    elif en:
        full_name = en[:120]
        short_name = en[:18]
    else:
        full_name = (fallback_hint or entry["host"])[:120]
        short_name = full_name[:18]
    return full_name, short_name


def _probe_one(
    entry: dict[str, str],
    *,
    min_cycle_days: int = 15,
    opt_out_hosts: set[str] | None = None,
) -> dict[str, Any]:
    """Probe one school website with discover_school_ics(include_partial=True) and classify outcome."""
    url = entry["url"]
    try:
        if opt_out_hosts and _host_is_opted_out(url, opt_out_hosts):
            return {"status": "unreachable", "entry": entry, "detail": "opted_out"}
        exclude = (lambda target: _host_is_opted_out(target, opt_out_hosts)) if opt_out_hosts else None
        info = discover_school_ics(url, include_partial=True, is_excluded=exclude)
        final_page_url = info.get("calendar_page_url") or ""
        if opt_out_hosts and final_page_url and _host_is_opted_out(final_page_url, opt_out_hosts):
            return {"status": "unreachable", "entry": entry, "detail": "opted_out_after_redirect"}
        src_type = info.get("source_type") or "ics_cycle"
        if src_type == "ics_cycle":
            if int(info.get("cycle_days_count", 0)) >= min_cycle_days:
                return {"status": "ics_cycle_ok", "entry": entry, "info": info}
            # Stray 1-2 day sports/camp "Day 1/2" match: fall back to events-only (pairing URL strictly with its own events)
            raw_ev_url = info.get("events_ics_url") or ""
            raw_cyc_url = info.get("cycle_ics_url") or ""
            inline_evs = list(info["inline_event_ranges"]) if "inline_event_ranges" in info else list(info.get("event_ranges") or [])
            ext_evs = list(info["external_events"]) if "external_events" in info else list(info.get("event_ranges") or [])
            ev_url = ""
            ev_ranges: list[dict[str, Any]] = []
            if raw_ev_url and not _is_generic_holiday_feed(raw_ev_url) and ext_evs:
                ev_url, ev_ranges = raw_ev_url, ext_evs
            elif raw_cyc_url and not _is_generic_holiday_feed(raw_cyc_url) and inline_evs:
                ev_url, ev_ranges = raw_cyc_url, inline_evs
            elif raw_ev_url and ext_evs:
                ev_url, ev_ranges = raw_ev_url, ext_evs
            elif raw_cyc_url and inline_evs:
                ev_url, ev_ranges = raw_cyc_url, inline_evs
            if ev_url and ev_ranges:
                info = dict(info)
                info["source_type"] = "ics_events"
                info["cycle_ics_url"] = ""
                info["events_ics_url"] = ev_url
                info["cycle_days"] = {}
                info["cycle_days_count"] = 0
                info["event_ranges"] = ev_ranges
                info["external_events"] = list(ev_ranges)
                info["events_count"] = len(ev_ranges)
                info["school_key"] = make_school_key(entry["url"]) if _is_generic_holiday_feed(ev_url) else make_school_key(ev_url)
                return {"status": "ics_events_only", "entry": entry, "info": info}
            return {"status": "no_ics_found", "entry": entry, "detail": "too_few_cycle_days"}
        if src_type == "ics_events":
            return {"status": "ics_events_only", "entry": entry, "info": info}
        if src_type == "web_calendar":
            return {"status": "web_calendar_only", "entry": entry, "info": info}
        return {"status": "no_ics_found", "entry": entry, "detail": src_type}
    except (SSRFBlockedError, FetchBlockedError) as err:
        return {"status": "unreachable", "entry": entry, "detail": str(err)}
    except ValueError as err:
        msg = str(err)
        if msg.startswith("已找到貴校官網的 PDF 校曆"):
            return {"status": "pdf_found", "entry": entry, "detail": msg}
        return {"status": "no_ics_found", "entry": entry, "detail": msg}
    except Exception as err:
        return {"status": "error", "entry": entry, "detail": f"{type(err).__name__}: {err}"}


def _site_identity_key(raw_url: str) -> str:
    """Canonical site key stripping trailing slash / www. / tracking params so rescans stay stable."""
    norm = _normalize_edb_url(raw_url)
    if norm is not None:
        _, host, dedup_path = norm
        return make_school_key(f"https://{host}{dedup_path}")
    return make_school_key(raw_url)


def _resolve_directory_school_key(db: TimetableDB, entry: dict[str, str], info: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Avoid cross-school collisions on shared generic holiday feeds while staying compatible with existing rows."""
    cand_key = info["school_key"]
    site_key = _site_identity_key(entry["url"])
    legacy_site_key = make_school_key(entry["url"])
    ev_url = info.get("events_ics_url") or ""
    if _is_generic_holiday_feed(ev_url) and not info.get("cycle_ics_url"):
        cand_key = site_key

    def _find_by_site() -> dict[str, Any] | None:
        found = db.find_directory_school_by_site(site_key)
        if found is None and legacy_site_key != site_key:
            found = db.find_directory_school_by_site(legacy_site_key)
        return found

    existing = db.get_school(cand_key)
    if existing is None:
        by_site = _find_by_site()
        if by_site is not None:
            return by_site["school_key"], by_site
    if existing is not None:
        ex_off = existing.get("offline_config") or {}
        ex_host = _normalize_opt_out_host(existing.get("calendar_page_url") or "")
        entry_host = _normalize_opt_out_host(entry.get("host") or "")
        info_host = _normalize_opt_out_host(info.get("calendar_page_url") or "")
        ex_dir_site = ex_off.get("directory_site")
        same_site = ex_dir_site in (None, site_key, legacy_site_key)
        # Different school sharing the same external .ics URL -> isolate under the school's own website key
        if (ex_off.get("user_submitted_ics") or not same_site
                or (ex_host and entry_host and ex_host != entry_host and (not info_host or ex_host != info_host))):
            by_site = _find_by_site()
            if by_site is not None:
                return by_site["school_key"], by_site
            existing = db.get_school(site_key)
            if existing is None and legacy_site_key != site_key:
                existing = db.get_school(legacy_site_key)
                if existing is not None:
                    site_key = legacy_site_key
            if existing and (existing.get("offline_config") or {}).get("user_submitted_ics"):
                site_key = "dir-" + site_key
                existing = db.get_school(site_key)
            return site_key, existing
    return cand_key, existing


@atomic
def _save_discovered_school(
    db: TimetableDB,
    status: str,
    entry: dict[str, str],
    info: dict[str, Any],
    *,
    probe_started_ts: float | None = None,
) -> str | None:
    """Persist discovered cycle .ics, events-only .ics, or web calendar into SQLite `schools` table."""
    s_key, existing = _resolve_directory_school_key(db, entry, info)
    bilingual_name, bilingual_short = _format_bilingual_names(entry, info.get("name_hint", ""))
    prev_off = dict((existing or {}).get("offline_config") or {})
    if prev_off.get("user_submitted_ics"):
        return None
    if probe_started_ts is not None and existing is not None:
        ex_synced = float(existing.get("synced_at_ts") or 0.0)
        if ex_synced > probe_started_ts and status in ("ics_cycle_ok", "ics_events_only"):
            return None
    prev_off["directory_site"] = _site_identity_key(entry["url"])
    keep_name = (existing or {}).get("name") or bilingual_name
    keep_short = (existing or {}).get("short_name") or bilingual_short
    is_primary = entry.get("level", "").upper() == "PRIMARY"
    now_local = get_local_now()

    if status == "ics_cycle_ok":
        # Never downgrade an existing hybrid school to plain ics
        if existing and existing.get("calendar_mode") == "hybrid" and existing.get("cycle_ics_url"):
            return None
        merged_off = dict(prev_off)
        merged_off.pop("cycle_length_placeholder", None)
        merged_off.pop("calendar_mode", None)
        merged_off["cycle_length"] = info["cycle_length"]
        merged_off["directory_source"] = "ics_cycle"
        if entry.get("level"):
            merged_off["school_level"] = entry.get("level", "")
        next_events_url = info["events_ics_url"]
        next_event_ranges = list(info["event_ranges"] or [])
        inline_event_ranges = list(
            info["inline_event_ranges"] if "inline_event_ranges" in info else next_event_ranges
        )
        next_ext_events: Any = info.get("external_events")
        last_err = "partial_rrule_unsupported" if info.get("has_incomplete_rrule") else ""
        ex_ev = (existing.get("events_ics_url") or "").strip() if existing else ""
        failed_urls = set(info.get("failed_probe_urls") or [])
        empty_urls = set(info.get("empty_probe_urls") or [])
        same_cycle = bool(existing and existing.get("cycle_ics_url") == info["cycle_ics_url"])
        prev_ev_failed = bool(
            ex_ev and same_cycle and (ex_ev in failed_urls or (not next_events_url and info.get("events_probe_failed")))
        )
        prev_ev_confirmed_empty = bool(ex_ev and same_cycle and ex_ev in empty_urls)
        if prev_ev_confirmed_empty:
            next_events_url = ex_ev
            next_event_ranges = inline_event_ranges
            next_ext_events = []
        elif prev_ev_failed:
            # Transient events-feed failure during directory rescan: keep existing events URL & ONLY isolated external cache
            next_events_url = ex_ev
            cached_ext = existing.get("cache_external_events") if existing else None
            old_evs = list(cached_ext) if cached_ext is not None else []
            seen_ev = {(e.get("start"), e.get("end"), e.get("summary")) for e in old_evs}
            next_event_ranges = old_evs + [
                e for e in inline_event_ranges if (e.get("start"), e.get("end"), e.get("summary")) not in seen_ev
            ]
            next_ext_events = cached_ext
            last_err = "events_feed_unavailable"
        db.upsert_school(
            school_key=s_key,
            name=keep_name,
            short_name=keep_short,
            calendar_mode="ics",
            calendar_page_url=info["calendar_page_url"],
            cycle_ics_url=info["cycle_ics_url"],
            events_ics_url=next_events_url,
            cycle_length=info["cycle_length"],
            offline_config=merged_off,
        )
        cache_extra: dict[str, Any] = {}
        if next_ext_events is not None:
            cache_extra["external_events"] = next_ext_events
        db.update_school_cache(
            s_key,
            cycle_days=info["cycle_days"],
            event_ranges=next_event_ranges,
            synced_at_ts=now_local.timestamp(),
            synced_at_local=now_local.strftime("%Y-%m-%d %H:%M HKT"),
            last_error=last_err,
            **cache_extra,
        )
        return s_key

    # Never downgrade an existing full live cycle .ics or hybrid school
    if existing and existing.get("calendar_mode") in ("ics", "hybrid") and existing.get("cycle_ics_url"):
        return None

    if status == "ics_events_only":
        mode = existing.get("calendar_mode") if (existing and existing.get("calendar_mode") in ("offline", "odd_even", "weekly")) else ("weekly" if is_primary else "offline")
        c_len = int(existing.get("cycle_length") or 0) if existing else 0
        is_placeholder = c_len < 2 and not is_primary
        if c_len < 2:
            c_len = 5 if is_primary else 6
        off_cfg: dict[str, Any] = {
            "calendar_mode": mode,
            "cycle_length": c_len,
            "use_hk_holidays": True,
            "school_weekdays": [0, 1, 2, 3, 4],
            "holidays": [],
            "exams": [],
            "compressed": [],
            **prev_off,
            "directory_source": "ics_events",
            "school_level": entry.get("level", ""),
        }
        if is_placeholder or (mode == "offline" and prev_off.get("cycle_length_placeholder")):
            off_cfg["cycle_length_placeholder"] = True
        db.upsert_school(
            school_key=s_key,
            name=keep_name,
            short_name=keep_short,
            calendar_mode=mode,
            calendar_page_url=info["calendar_page_url"],
            cycle_ics_url="",
            events_ics_url=info["events_ics_url"],
            cycle_length=c_len,
            offline_config=off_cfg,
        )
        ev_list = list(info.get("event_ranges") or [])
        db.update_school_cache(
            s_key,
            cycle_days=(existing or {}).get("cache_cycle_days", {}) if mode == "odd_even" else {},
            event_ranges=ev_list,
            external_events=ev_list,
            synced_at_ts=now_local.timestamp(),
            synced_at_local=now_local.strftime("%Y-%m-%d %H:%M HKT"),
            last_error="partial_rrule_unsupported" if info.get("has_incomplete_rrule") else "",
        )
        return s_key

    if status == "web_calendar_only":
        # Never downgrade an existing events .ics school to plain web_calendar
        if existing and existing.get("events_ics_url"):
            return None
        mode = existing.get("calendar_mode") if (existing and existing.get("calendar_mode") in ("offline", "odd_even", "weekly")) else ("weekly" if is_primary else "offline")
        c_len = int(existing.get("cycle_length") or 0) if existing else 0
        is_placeholder = c_len < 2 and not is_primary
        if c_len < 2:
            c_len = 5 if is_primary else 6
        off_cfg = {
            "calendar_mode": mode,
            "cycle_length": c_len,
            "use_hk_holidays": True,
            "school_weekdays": [0, 1, 2, 3, 4],
            "holidays": [],
            "exams": [],
            "compressed": [],
            **prev_off,
            "directory_source": "web_calendar",
            "school_level": entry.get("level", ""),
        }
        if is_placeholder or (mode == "offline" and prev_off.get("cycle_length_placeholder")):
            off_cfg["cycle_length_placeholder"] = True
        db.upsert_school(
            school_key=s_key,
            name=keep_name,
            short_name=keep_short,
            calendar_mode=mode,
            calendar_page_url=info["calendar_page_url"],
            cycle_ics_url="",
            events_ics_url="",
            cycle_length=c_len,
            offline_config=off_cfg,
        )
        return s_key

    return None


def scan_and_populate(
    *,
    db_path: Path | str | None = None,
    level: str = "all",
    workers: int = 4,
    limit: int = 0,
) -> dict[str, Any]:
    """Run polite concurrent scan across HK schools and upsert all 3 calendar categories into SQLite."""
    load_dotenv(BASE_DIR / ".env")
    t0 = time.monotonic()
    entries = fetch_edb_school_entries(level_filter=level)
    if limit > 0:
        entries = entries[:limit]
    total = len(entries)
    print(f"[INFO] Loaded {total} unique HK school websites (level={level}), scanning with {workers} workers...", flush=True)

    db = TimetableDB(db_path)
    counts: dict[str, int] = {
        "ics_cycle_ok": 0,
        "ics_events_only": 0,
        "web_calendar_only": 0,
        "pdf_found": 0,
        "no_ics_found": 0,
        "unreachable": 0,
        "error": 0,
    }
    saved_counts = {"ics_cycle_ok": 0, "ics_events_only": 0, "web_calendar_only": 0}
    save_errors = 0
    done = 0

    opt_out = load_opt_out_hosts()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, 40))) as pool:
            # Release completed feed bodies as they are saved, even on large rescans.
            fut_start: dict[concurrent.futures.Future, float] = {}
            for e in entries:
                started_ts = time.time()
                fut_start[pool.submit(_probe_one, e, opt_out_hosts=opt_out)] = started_ts
            for fut in concurrent.futures.as_completed(list(fut_start.keys())):
                probe_ts = fut_start.pop(fut, None)
                res = fut.result()
                done += 1
                st = res["status"]
                counts[st] = counts.get(st, 0) + 1

                if st in ("ics_cycle_ok", "ics_events_only", "web_calendar_only") and "info" in res:
                    try:
                        saved_key = _save_discovered_school(
                            db, st, res["entry"], res["info"], probe_started_ts=probe_ts
                        )
                        if saved_key:
                            saved_counts[st] += 1
                    except Exception as save_err:
                        counts["error"] = counts.get("error", 0) + 1
                        save_errors += 1
                        print(
                            f"[WARN] Failed saving {res['entry'].get('host', '?')}: {type(save_err).__name__}",
                            flush=True,
                        )

                if done % 100 == 0 or done == total:
                    elapsed = time.monotonic() - t0
                    print(
                        f"[PROGRESS] {done}/{total} ({elapsed:.1f}s) | "
                        f"live_ics={counts['ics_cycle_ok']} events_ics={counts['ics_events_only']} "
                        f"web_cal={counts['web_calendar_only']} pdf={counts['pdf_found']} "
                        f"none={counts['no_ics_found']} unreachable={counts['unreachable']}",
                        flush=True,
                    )
        dir_totals = db.count_directory_schools()
    finally:
        db.close()

    elapsed_total = round(time.monotonic() - t0, 1)
    summary = {
        "total_scanned": total,
        "elapsed_seconds": elapsed_total,
        "counts": counts,
        "saved_counts": saved_counts,
        "save_errors": save_errors,
        "db_directory_totals": dir_totals,
    }
    print(f"[DONE] Summary: {json.dumps(summary, ensure_ascii=False)}", flush=True)
    return summary


def main() -> None:
    load_dotenv(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description="Scan HK schools for .ics & web calendars and save to SQLite.")
    parser.add_argument("--level", choices=["all", "secondary", "primary"], default="all")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--db-path", type=str, default="")
    args = parser.parse_args()
    summary = scan_and_populate(
        db_path=(args.db_path or None),
        level=args.level,
        workers=args.workers,
        limit=args.limit,
    )
    if summary.get("save_errors", 0) > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
