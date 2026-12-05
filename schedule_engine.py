#!/usr/bin/env python3
"""
schedule_engine.py
Generic Hong Kong secondary school rotating cycle-day (.ics) calendar & timetable engine.

- Zero external API keys: fetches standard public iCalendar (.ics) feeds using Python stdlib.
- Fully config-driven via JSON (see examples/timetable.example.json).
- Supports arbitrary N-day cycles (Day 1..N), regular & compressed bell schedules,
  smart "next school day" detection, and graceful offline cache fallback.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "examples" / "timetable.example.json"
CACHE_PATH = BASE_DIR / ".calendar_cache.json"

HTTP_TIMEOUT_SECONDS = 15
WEEKDAY_ZH = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]

HOLIDAY_KEYWORDS = (
    "holiday",
    "vacation",
    "day after",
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


def _http_get_text(url: str, timeout: int = HTTP_TIMEOUT_SECONDS) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (HK-Cycle-Timetable-Bot)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _unescape_ics_text(text: str) -> str:
    text = text.replace("\\n", " ").replace("\\N", " ")
    text = text.replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
    return re.sub(r"\s+", " ", text).strip()


def _parse_ics_date_value(key_part: str, val_part: str) -> tuple[date | None, bool]:
    val = val_part.strip()
    is_all_day = "VALUE=DATE" in key_part.upper() or bool(re.fullmatch(r"\d{8}", val))
    if is_all_day:
        m = re.match(r"(\d{4})(\d{2})(\d{2})", val)
        if not m:
            return None, True
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))), True

    m_dt = re.match(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", val)
    if not m_dt:
        return None, False
    y, mo, d, hh, mm, ss, zflag = m_dt.groups()
    if zflag == "Z":
        dt_utc = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss), tzinfo=timezone.utc)
        return dt_utc.astimezone(get_tz()).date(), False
    return date(int(y), int(mo), int(d)), False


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

        start_d, start_all_day = _parse_ics_date_value(*dtstart_raw)
        if not start_d:
            continue

        if dtend_raw:
            end_d, end_all_day = _parse_ics_date_value(*dtend_raw)
            if end_d:
                if start_all_day and end_all_day and end_d > start_d:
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
    if "compressed" in low:
        tags.append("compressed")
    if any(kw in low for kw in HOLIDAY_KEYWORDS):
        tags.append("holiday")
    if "examination" in low or "term test" in low or "exam" in low:
        tags.append("exam")
    if not tags:
        tags.append("school_event")
    return tags


def _load_cache() -> dict[str, Any] | None:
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
    """Fetch public cycle & event .ics feeds defined in config, with atomic local caching."""
    school_cfg = config.get("school") or {}
    ttl = int(school_cfg.get("cache_ttl_seconds") or 21600)
    existing = _load_cache()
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
    if not cycle_url or "example_" in cycle_url:
        return {
            "synced_at_ts": now_ts,
            "synced_at_local": "示例配置模式（尚未設定真實 .ics）",
            "cycle_days_count": 0,
            "event_ranges_count": 0,
            "cycle_days": {},
            "event_ranges": [],
            "live_ok": False,
            "last_error": "未配置學校公開 .ics 連結",
        }

    try:
        cycle_raw = _http_get_text(cycle_url)
        cycle_events = parse_ics_events(cycle_raw)
        student_events = parse_ics_events(_http_get_text(events_url)) if events_url else []

        cycle_days: dict[str, int] = {}
        for ev in cycle_events:
            m = re.search(r"\bDay\s*([1-9]\d?)\b", ev["summary"], re.I)
            if not m:
                continue
            day_num = int(m.group(1))
            d_cur = date.fromisoformat(ev["start"])
            d_end = date.fromisoformat(ev["end"])
            while d_cur <= d_end:
                cycle_days[d_cur.isoformat()] = day_num
                d_cur += timedelta(days=1)

        event_ranges: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for ev in student_events:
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

        now_local = get_local_now()
        payload: dict[str, Any] = {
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
    period_map = (bell.get("compressed") if compressed else bell.get("regular")) or {}
    times = period_map.get("periods") or {}

    resolved: list[dict[str, Any]] = []
    for item in raw_items:
        p = int(item["period"])
        resolved.append(
            {
                "period": p,
                "time": str(times.get(str(p), item.get("time", ""))),
                "subject": str(item["subject"]),
                "teacher": str(item.get("teacher", "")),
                "room": str(item.get("room", "")),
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
    cal_data = cal if cal is not None else sync_calendar(config, force=False)
    cycle_days = cal_data.get("cycle_days") or {}
    event_ranges = cal_data.get("event_ranges") or []

    cycle_day = cycle_days.get(iso)
    events: list[str] = []
    tags: set[str] = set()
    for ev in event_ranges:
        if ev["start"] <= iso <= ev["end"]:
            events.append(ev["summary"])
            tags.update(ev.get("tags") or [])

    is_weekend = d.weekday() >= 5
    is_holiday = "holiday" in tags
    is_compressed = "compressed" in tags
    is_exam = "exam" in tags
    lessons = _resolve_lessons(config, cycle_day, is_compressed) if cycle_day else []
    tip = (config.get("day_tips") or {}).get(str(cycle_day), "") if cycle_day else ""

    return {
        "date": iso,
        "weekday": WEEKDAY_ZH[d.weekday()],
        "is_weekend": is_weekend,
        "cycle_day": cycle_day,
        "events": events,
        "is_holiday": is_holiday,
        "is_compressed": is_compressed,
        "is_exam": is_exam,
        "lessons": lessons,
        "tip": tip,
        "synced_at_local": cal_data.get("synced_at_local", "未知"),
        "live_ok": cal_data.get("live_ok", True),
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
    cmp_hm = tuple((bell.get("compressed") or {}).get("dismissal_hm") or [12, 50])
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
        emoji = (subjects_cfg.get(subj) or {}).get("emoji", "")
        if subj in ("PE", "CHEM", "ICT", "HIST", "CHIS", "PHY", "BIO") and emoji:
            tokens.append(f"`{label} {emoji}`")
        else:
            tokens.append(f"`{label}`")
    return " ".join(tokens)


def _relative_label(delta_days: int) -> str:
    if delta_days == 0:
        return "今天"
    if delta_days == 1:
        return "明天"
    if delta_days == 2:
        return "後天"
    if delta_days == -1:
        return "昨天"
    return f"{delta_days} 天後" if delta_days > 0 else f"{abs(delta_days)} 天前"


def build_schedule_payload(
    config: dict[str, Any],
    mode: str = "next_school",
    custom: str = "",
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Build structured view payload for Discord Embed rendering."""
    current = now_dt or get_local_now()
    today = current.date()
    custom_q = (custom or "").strip()

    if custom_q:
        q_low = custom_q.lower()
        cal = sync_calendar(config, force=False)
        m_day = re.fullmatch(r"(?:day\s*|d\s*)([1-9]\d?)", q_low)
        if m_day:
            day_num = int(m_day.group(1))
            if str(day_num) not in (config.get("cycle_days") or {}):
                return {
                    "kind": "error",
                    "mode": "custom",
                    "message": f"設定檔裡找不到 `Day {day_num}` 的課表哦。",
                    "synced_at_local": cal.get("synced_at_local", "未知"),
                }
            return {
                "kind": "cycle",
                "mode": "custom",
                "cycle_day": day_num,
                "lessons": _resolve_lessons(config, day_num, compressed=False),
                "tip": (config.get("day_tips") or {}).get(str(day_num), ""),
                "synced_at_local": cal.get("synced_at_local", "未知"),
                "sync_banner": None,
            }

        target: date | None = None
        m_iso = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", custom_q)
        if m_iso:
            try:
                target = date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
            except ValueError:
                return {"kind": "error", "mode": "custom", "message": f"日期 `{custom_q}` 無效，請重新檢查。"}
        else:
            m_md = re.fullmatch(r"(\d{1,2})[-/.月](\d{1,2})日?", custom_q)
            if m_md:
                month, day_val = int(m_md.group(1)), int(m_md.group(2))
                year = (today.year if month >= 9 else today.year + 1) if today.month >= 9 else (today.year - 1 if month >= 9 else today.year)
                try:
                    target = date(year, month, day_val)
                except ValueError:
                    return {"kind": "error", "mode": "custom", "message": f"日期 `{custom_q}` 不存在，請重新檢查。"}

        if target is not None:
            info = get_day_info(config, target, cal=cal)
            delta = (target - today).days
            return {
                "kind": "single",
                "mode": "custom",
                "heading_prefix": "🔎 指定日期",
                "relative_label": _relative_label(delta),
                "info": info,
                "intervening_events": [],
                "sync_banner": None,
            }

        return {
            "kind": "error",
            "mode": "custom",
            "message": f"未能識別 `{custom_q}`，請輸入如 `Day 3`、`12-07` 或 `2027-01-05`。",
            "synced_at_local": cal.get("synced_at_local", "未知"),
        }

    mode_key = (mode or "next_school").strip().lower()
    if mode_key == "refresh":
        cal = sync_calendar(config, force=True)
        res = find_next_school_day(config, now_dt=current, cal=cal)
        return {
            "kind": "single",
            "mode": "refresh",
            "heading_prefix": "🎒 下一個上課天",
            "relative_label": "今天（上課中）" if res["is_today_ongoing"] else _relative_label(res["delta_days"]),
            "info": res["info"],
            "intervening_events": res["intervening_events"],
            "not_found": res["not_found"],
            "sync_banner": {
                "live_ok": bool(cal.get("live_ok")),
                "synced_at_local": cal.get("synced_at_local", "未知"),
                "cycle_days_count": cal.get("cycle_days_count", 0),
                "event_ranges_count": cal.get("event_ranges_count", 0),
                "last_error": cal.get("last_error", ""),
            },
        }

    cal = sync_calendar(config, force=False)
    if mode_key == "week":
        return {
            "kind": "week",
            "mode": "week",
            "start_date": today.isoformat(),
            "end_date": (today + timedelta(days=6)).isoformat(),
            "days": [get_day_info(config, today + timedelta(days=i), cal=cal) for i in range(7)],
            "synced_at_local": cal.get("synced_at_local", "未知"),
            "sync_banner": None,
        }

    if mode_key in ("today", "tomorrow", "day_after"):
        offset = {"today": 0, "tomorrow": 1, "day_after": 2}[mode_key]
        prefix = {"today": "📅 今天", "tomorrow": "🌅 明天", "day_after": "🗓️ 後天"}[mode_key]
        info = get_day_info(config, today + timedelta(days=offset), cal=cal)
        return {
            "kind": "single",
            "mode": mode_key,
            "heading_prefix": prefix,
            "relative_label": _relative_label(offset),
            "info": info,
            "intervening_events": [],
            "sync_banner": None,
        }

    res = find_next_school_day(config, now_dt=current, cal=cal)
    return {
        "kind": "single",
        "mode": "next_school",
        "heading_prefix": "🎒 下一個上課天",
        "relative_label": "今天（上課中）" if res["is_today_ongoing"] else _relative_label(res["delta_days"]),
        "info": res["info"],
        "intervening_events": res["intervening_events"],
        "not_found": res["not_found"],
        "sync_banner": None,
    }
