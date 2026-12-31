"""Public schedule API and legacy single-file mode. Runtime adapters are bound here."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

import calendar_discovery
import calendar_refresh
from calendar_refresh import _localize_synced_label, _localize_sync_error
import schedule_query
import schedule_rules
from calendar_rules import (
    _build_date_lookup, calibration_cycle_length, expand_date_ranges, format_date_spans,
    normalize_week_parity, parse_date_ranges_text,
)
from cycle_labels import LETTER_DAY_MAP, ROMAN_DAY_MAP, WEEKDAY_ZH
from db import TimetableDB
from ics_utils import (
    _filter_promising_script_urls, _build_event_ranges, _classify_event_tags, _extract_cycle_days_from_events,
    _extract_candidate_ics_urls as _ics_extract_candidate_ics_urls, make_school_key, parse_ics_events,
)
from lesson_status import compact_lesson_chain, compute_live_lesson_status, _parse_time_span_minutes
from models import ConfiguredSchedule, DayInfo, SchedulePayload
from schedule_clock import get_local_now, get_tz
from schedule_payload import _build_payload_with_cal, _WEEKDAYS, _RELATIVE_DAYS
from schedule_query import build_runtime_user_config
from schedule_rules import compute_offline_cycle_day, compute_odd_even_day, compute_weekly_day, format_cycle_slot_label
from school_days import CalendarWindow, parse_flexible_date
from ssrf_guard import safe_fetch_text, validate_public_https_url

BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = BASE_DIR / "examples" / "timetable.example.json"
CACHE_PATH = BASE_DIR / ".calendar_cache.json"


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
    return calendar_discovery.discover_school_ics(
        raw_url, include_partial=include_partial, is_excluded=is_excluded,
        fetch=safe_fetch_text, validate=validate_public_https_url,
    )


def sync_school_calendar(
    db: TimetableDB,
    school_key: str,
    *,
    force: bool = False,
    lang: str = "zh-Hant",
) -> dict[str, Any]:
    return calendar_refresh.sync_school_calendar(
        db, school_key, force=force, lang=lang, fetch=safe_fetch_text,
    )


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
        parsed_cycle_evs = calendar_refresh._fetch_calendar_events(cycle_url, fetch=safe_fetch_text)
        cycle_days = _extract_cycle_days_from_events(parsed_cycle_evs)
        if not cycle_days:
            raise ValueError("日曆沒有可辨識的循環日。")
        event_ranges = _build_event_ranges(parsed_cycle_evs, exclude_pure_cycle_markers=True)
        if events_url and events_url != cycle_url:
            ext_ev = _build_event_ranges(calendar_refresh._fetch_calendar_events(events_url, fetch=safe_fetch_text), exclude_pure_cycle_markers=True)
            event_ranges = calendar_refresh._merge_calendar_events(ext_ev, event_ranges)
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


def get_day_info(
    config: dict[str, Any],
    target: date | str,
    cal: dict[str, Any] | None = None,
    *, _window: CalendarWindow | None = None,
) -> DayInfo:
    data = cal if cal is not None else sync_calendar(config)
    return schedule_rules.get_day_info(config, target, data, _window=_window)


def find_next_school_day(
    config: dict[str, Any],
    now_dt: datetime | None = None,
    cal: dict[str, Any] | None = None,
    max_lookahead_days: int = 60,
) -> dict[str, Any]:
    data = cal if cal is not None else sync_calendar(config)
    return schedule_rules.find_next_school_day(config, now_dt, data, max_lookahead_days)


def build_schedule_payload(
    config: dict[str, Any],
    mode: str = "next_school",
    custom: str = "",
    now_dt: datetime | None = None,
) -> ConfiguredSchedule:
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


def build_user_schedule_payload(
    db: TimetableDB,
    discord_user_id: str | int,
    *,
    mode: str = "next_school",
    custom: str = "",
    now_dt: datetime | None = None,
    track_metrics: bool = True,
) -> tuple[SchedulePayload, dict[str, Any] | None]:
    return schedule_query.build_user_schedule_payload(
        db, discord_user_id, mode=mode, custom=custom, now_dt=now_dt,
        track_metrics=track_metrics, refresh=sync_school_calendar,
    )
