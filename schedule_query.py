"""Load consistent profile inputs, repair outdated membership and record query counts."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any
from calendar_rules import calibration_cycle_length
from db import TimetableDB
from models import SchedulePayload, School, UserProfile
from hk_holidays import get_default_bell_schedule, merge_subject_metadata
from i18n import normalize_lang, tr
from class_members import sync_member_to_class
from schedule_payload import _build_payload_with_cal


def build_runtime_user_config(user: UserProfile, school: School | None) -> dict[str, Any]:
    """Combine SQLite user and school records into a unified schedule config dictionary."""
    lang = normalize_lang(user.get("language"))
    bell = user.get("bell_schedule") or get_default_bell_schedule("hk_7p")
    subjects = merge_subject_metadata(user.get("subjects"))
    off_cfg = dict((school.get("offline_config") if school else None) or {})
    eff_cycle_len = school.get("cycle_length", 6) if school else 6
    school_name = school.get("name") if school else None
    short_name = school.get("short_name") if school else None
    if school and (
        off_cfg.get("cycle_length_placeholder")
        or off_cfg.get("directory_source") in ("ics_events", "web_calendar", "ics_events_only", "web_calendar_only")
    ):
        eff_cycle_len = calibration_cycle_length(school, user.get("cycle_days") or {}, user.get("raw_class_template"))
        off_cfg["cycle_length"] = eff_cycle_len
    return {
        "school": {
            "school_key": (school.get("school_key", "") if school else ""),
            "name": school_name or tr(lang, "未設定學校", "School Not Set"),
            "short_name": short_name or school_name or tr(lang, "學校", "School"),
            "calendar_mode": (school.get("calendar_mode", "offline") if school else "offline"),
            "cycle_length": eff_cycle_len,
        },
        "student": {
            "class_name": user.get("class_name", ""),
            "homeroom": user.get("homeroom", ""),
            "electives_summary": user.get("electives_summary", ""),
            "electives_pending": bool((user.get("raw_class_template") or {}).get("electives_pending")),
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
    refresh: Callable[..., dict[str, Any]],
) -> tuple[SchedulePayload, dict[str, Any] | None]:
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
            sync_member_to_class(db, discord_user_id, managed_cls, only_if_outdated=True)
            user = db.get_user(discord_user_id)
            if user is None:
                return {"kind": "unconfigured", "language": normalize_lang(None)}, None
            managed_cls = db.get_managed_class(user.get("managed_class_id") or "")

    has_lessons = bool(user and any((user.get("cycle_days") or {}).values()))
    if not user.get("school_key") and not has_lessons:
        return {"kind": "unconfigured", "language": normalize_lang(user.get("language"))}, None

    school_key = user.get("school_key")
    school = db.get_school(school_key) if school_key else None
    lang = normalize_lang(user.get("language"))
    mode_key = (mode or "next_school").strip().lower()
    custom_q = (custom or "").strip()

    has_live_ics = bool(school and ((school.get("cycle_ics_url") or "").strip() or (school.get("events_ics_url") or "").strip()))
    sync_banner: dict[str, Any] | None = None
    cal: dict[str, Any]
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
        cal = refresh(db, school["school_key"], force=True, lang=lang)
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
        cal = refresh(db, school["school_key"], force=False, lang=lang)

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
