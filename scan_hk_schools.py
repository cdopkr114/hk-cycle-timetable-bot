#!/usr/bin/env python3
"""
scan_hk_schools.py
Polite concurrent scanner that reads the official Hong Kong Education Bureau (EDB)
open dataset (SCH_LOC_EDB.json), probes each primary & secondary school's public
website via discover_school_ics() (with SSRF guard & time budgets), and saves
all discovered live .ics cycle-day school calendars into SQLite `schools` table.

Usage:
  .venv/bin/python scan_hk_schools.py [--level all|secondary|primary] [--workers 24] [--limit 0]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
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
        headers={"User-Agent": "HKCycleTimetableBot/2.1 (+https://data.gov.hk)"},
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
    """Probe one school website with discover_school_ics() and classify outcome."""
    url = entry["url"]
    try:
        info = discover_school_ics(url)
        if int(info.get("cycle_days_count", 0)) < min_cycle_days:
            return {
                "status": "ics_events_only",
                "entry": entry,
                "detail": f"Only {info.get('cycle_days_count', 0)} cycle day(s) detected (< {min_cycle_days})",
            }
        return {"status": "ics_cycle_ok", "entry": entry, "info": info}
    except (SSRFBlockedError, FetchBlockedError) as err:
        return {"status": "unreachable", "entry": entry, "detail": str(err)}
    except ValueError as err:
        msg = str(err)
        if msg.startswith("已成功讀取"):
            return {"status": "ics_events_only", "entry": entry, "detail": msg}
        if msg.startswith("已找到貴校官網的 PDF 校曆"):
            return {"status": "pdf_found", "entry": entry, "detail": msg}
        if msg.startswith("已找到貴校校曆網頁"):
            return {"status": "web_calendar_only", "entry": entry, "detail": msg}
        return {"status": "no_ics_found", "entry": entry, "detail": msg}
    except Exception as err:
        return {"status": "error", "entry": entry, "detail": f"{type(err).__name__}: {err}"}


def scan_and_populate(
    *,
    db_path: Path | str | None = None,
    level: str = "all",
    workers: int = 24,
    limit: int = 0,
) -> dict[str, Any]:
    """Run polite concurrent scan across HK schools and upsert discovered .ics calendars into SQLite."""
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
        "pdf_found": 0,
        "web_calendar_only": 0,
        "no_ics_found": 0,
        "unreachable": 0,
        "error": 0,
    }
    saved_keys: list[str] = []
    done = 0

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, 40))) as pool:
            futs = [pool.submit(_probe_one, e) for e in entries]
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                done += 1
                st = res["status"]
                counts[st] = counts.get(st, 0) + 1

                if st == "ics_cycle_ok":
                    entry = res["entry"]
                    info = res["info"]
                    s_key = info["school_key"]
                    existing = db.get_school(s_key)
                    bilingual_name, bilingual_short = _format_bilingual_names(entry, info.get("name_hint", ""))
                    # Preserve existing user-customized display name if already stored
                    keep_name = (existing["name"] if (existing and existing.get("name")) else bilingual_name)
                    keep_short = (existing["short_name"] if (existing and existing.get("short_name")) else bilingual_short)
                    db.upsert_school(
                        school_key=s_key,
                        name=keep_name,
                        short_name=keep_short,
                        calendar_mode="ics",
                        calendar_page_url=info["calendar_page_url"],
                        cycle_ics_url=info["cycle_ics_url"],
                        events_ics_url=info["events_ics_url"],
                        cycle_length=info["cycle_length"],
                    )
                    now_local = get_local_now()
                    db.update_school_cache(
                        s_key,
                        cycle_days=info["cycle_days"],
                        event_ranges=info["event_ranges"],
                        synced_at_ts=now_local.timestamp(),
                        synced_at_local=now_local.strftime("%Y-%m-%d %H:%M HKT"),
                        last_error="",
                    )
                    saved_keys.append(s_key)

                if done % 100 == 0 or done == total:
                    elapsed = time.monotonic() - t0
                    print(
                        f"[PROGRESS] {done}/{total} ({elapsed:.1f}s) | "
                        f"live_ics={counts['ics_cycle_ok']} events_only={counts['ics_events_only']} "
                        f"pdf={counts['pdf_found']} web={counts['web_calendar_only']} "
                        f"none={counts['no_ics_found']} unreachable={counts['unreachable']}",
                        flush=True,
                    )
    finally:
        total_in_db = len(db.search_ics_schools("", limit=2000)) if hasattr(db, "search_ics_schools") else len(saved_keys)
        db.close()

    elapsed_total = round(time.monotonic() - t0, 1)
    summary = {
        "total_scanned": total,
        "elapsed_seconds": elapsed_total,
        "counts": counts,
        "saved_ics_count": len(saved_keys),
        "total_ics_in_db": total_in_db,
    }
    print(f"[DONE] Summary: {json.dumps(summary, ensure_ascii=False)}", flush=True)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Scan HK schools for public .ics calendars and save to SQLite.")
    parser.add_argument("--level", choices=["all", "secondary", "primary"], default="all")
    parser.add_argument("--workers", type=int, default=24)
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
