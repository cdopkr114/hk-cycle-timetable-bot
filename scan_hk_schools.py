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
  .venv/bin/python scan_hk_schools.py [--level all|secondary|primary] [--workers 28] [--limit 0]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from db import TimetableDB
from schedule_engine import discover_school_ics, get_local_now
from ssrf_guard import FetchBlockedError, SSRFBlockedError

EDB_OPEN_DATA_URL = (
    "https://www.edb.gov.hk/attachment/en/student-parents/sch-info/"
    "sch-search/sch-location-info/SCH_LOC_EDB.json"
)


def fetch_edb_school_entries(level_filter: str = "all") -> list[dict[str, str]]:
    """Fetch and deduplicate official HK Primary/Secondary school websites from EDB open data."""
    req = urllib.request.Request(
        EDB_OPEN_DATA_URL,
        headers={
            "User-Agent": (
                "HKCycleTimetableBot/1.0 "
                "(+https://github.com/cdopkr114/hk-cycle-timetable-bot)"
            )
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        rows = json.loads(resp.read().decode("utf-8-sig"))

    allowed_levels = {
        "all": {"SECONDARY", "PRIMARY"},
        "secondary": {"SECONDARY"},
        "primary": {"PRIMARY"},
    }.get(level_filter.lower(), {"SECONDARY", "PRIMARY"})

    entries: list[dict[str, str]] = []
    seen_hosts: set[str] = set()
    for row in rows:
        lvl = str(row.get("SCHOOL LEVEL") or "").strip().upper()
        if lvl not in allowed_levels:
            continue
        raw_web = str(row.get("WEBSITE") or "").strip()
        if not raw_web or raw_web.lower() in ("n.a.", "na", "-", "nil", "none", "tbc"):
            continue
        if raw_web.lower().startswith("http://"):
            raw_web = "https://" + raw_web[7:]
        elif not raw_web.lower().startswith("https://"):
            raw_web = "https://" + raw_web
        parsed = urllib.parse.urlsplit(raw_web)
        host = (parsed.hostname or "").strip().lower().removeprefix("www.")
        if not host or "." not in host or host in seen_hosts:
            continue
        seen_hosts.add(host)

        zh_name = str(row.get("中文名稱") or "").strip()
        en_name = str(row.get("ENGLISH NAME") or "").strip()
        district = str(row.get("DISTRICT") or "").strip()
        entries.append(
            {
                "level": lvl,
                "host": host,
                "url": raw_web,
                "zh_name": zh_name,
                "en_name": en_name,
                "district": district,
            }
        )
    return entries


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


def _probe_one(entry: dict[str, str], *, min_cycle_days: int = 15) -> dict[str, Any]:
    """Probe one school website with discover_school_ics(include_partial=True) and classify outcome."""
    url = entry["url"]
    try:
        info = discover_school_ics(url, include_partial=True)
        src_type = info.get("source_type") or "ics_cycle"
        if src_type == "ics_cycle":
            if int(info.get("cycle_days_count", 0)) >= min_cycle_days:
                return {"status": "ics_cycle_ok", "entry": entry, "info": info}
            # Stray 1-2 day sports/camp "Day 1/2" match: fall back to events-only if events exist
            ev_url = info.get("events_ics_url") or info.get("cycle_ics_url") or ""
            ev_ranges = info.get("event_ranges") or []
            if ev_url and ev_ranges:
                info = dict(info)
                info["source_type"] = "ics_events"
                info["cycle_ics_url"] = ""
                info["events_ics_url"] = ev_url
                info["cycle_days"] = {}
                info["cycle_days_count"] = 0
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


def _save_discovered_school(db: TimetableDB, status: str, entry: dict[str, str], info: dict[str, Any]) -> str | None:
    """Persist discovered cycle .ics, events-only .ics, or web calendar into SQLite `schools` table."""
    s_key = info["school_key"]
    existing = db.get_school(s_key)
    bilingual_name, bilingual_short = _format_bilingual_names(entry, info.get("name_hint", ""))
    keep_name = existing["name"] if (existing and existing.get("name")) else bilingual_name
    keep_short = existing["short_name"] if (existing and existing.get("short_name")) else bilingual_short
    is_primary = entry.get("level", "").upper() == "PRIMARY"
    now_local = get_local_now()

    if status == "ics_cycle_ok":
        merged_off = dict((existing or {}).get("offline_config") or {})
        merged_off["directory_source"] = "ics_cycle"
        if entry.get("level"):
            merged_off["school_level"] = entry.get("level", "")
        db.upsert_school(
            school_key=s_key,
            name=keep_name,
            short_name=keep_short,
            calendar_mode="ics",
            calendar_page_url=info["calendar_page_url"],
            cycle_ics_url=info["cycle_ics_url"],
            events_ics_url=info["events_ics_url"],
            cycle_length=info["cycle_length"],
            offline_config=merged_off,
        )
        db.update_school_cache(
            s_key,
            cycle_days=info["cycle_days"],
            event_ranges=info["event_ranges"],
            synced_at_ts=now_local.timestamp(),
            synced_at_local=now_local.strftime("%Y-%m-%d %H:%M HKT"),
            last_error="",
        )
        return s_key

    # Never downgrade an existing full live cycle .ics school
    if existing and existing.get("calendar_mode") == "ics" and existing.get("cycle_ics_url"):
        return None

    if status == "ics_events_only":
        mode = "weekly" if is_primary else "offline"
        c_len = 5 if is_primary else 6
        off_cfg: dict[str, Any] = {
            "calendar_mode": mode,
            "cycle_length": c_len,
            "use_hk_holidays": True,
            "school_weekdays": [0, 1, 2, 3, 4],
            "directory_source": "ics_events",
            "school_level": entry.get("level", ""),
            "holidays": [],
            "exams": [],
            "compressed": [],
        }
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
        db.update_school_cache(
            s_key,
            cycle_days={},
            event_ranges=info.get("event_ranges") or [],
            synced_at_ts=now_local.timestamp(),
            synced_at_local=now_local.strftime("%Y-%m-%d %H:%M HKT"),
            last_error="",
        )
        return s_key

    if status == "web_calendar_only":
        # Never downgrade an existing events .ics school to plain web_calendar
        if existing and existing.get("events_ics_url"):
            return None
        mode = "weekly" if is_primary else "offline"
        c_len = 5 if is_primary else 6
        off_cfg = {
            "calendar_mode": mode,
            "cycle_length": c_len,
            "use_hk_holidays": True,
            "school_weekdays": [0, 1, 2, 3, 4],
            "directory_source": "web_calendar",
            "school_level": entry.get("level", ""),
            "holidays": [],
            "exams": [],
            "compressed": [],
        }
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
    workers: int = 28,
    limit: int = 0,
) -> dict[str, Any]:
    """Run polite concurrent scan across HK schools and upsert all 3 calendar categories into SQLite."""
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
    done = 0

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, 40))) as pool:
            futs = [pool.submit(_probe_one, e) for e in entries]
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                done += 1
                st = res["status"]
                counts[st] = counts.get(st, 0) + 1

                if st in ("ics_cycle_ok", "ics_events_only", "web_calendar_only") and "info" in res:
                    saved_key = _save_discovered_school(db, st, res["entry"], res["info"])
                    if saved_key:
                        saved_counts[st] += 1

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
        "db_directory_totals": dir_totals,
    }
    print(f"[DONE] Summary: {json.dumps(summary, ensure_ascii=False)}", flush=True)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Scan HK schools for .ics & web calendars and save to SQLite.")
    parser.add_argument("--level", choices=["all", "secondary", "primary"], default="all")
    parser.add_argument("--workers", type=int, default=28)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--db-path", type=str, default="")
    args = parser.parse_args()
    scan_and_populate(
        db_path=(args.db_path or None),
        level=args.level,
        workers=args.workers,
        limit=args.limit,
    )


if __name__ == "__main__":
    main()
