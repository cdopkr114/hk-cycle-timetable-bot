"""Resolve school days and lessons from a supplied calendar without network or storage access."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, cast
from school_days import CalendarWindow, _prepare_calendar_context, _safe_parse_date, parse_flexible_date
from models import DayInfo, Lesson
from hk_holidays import resolve_day_tip
from i18n import localize_event_text, normalize_lang, tr, weekday_name
from schedule_clock import _to_local_dt
from calendar_rules import normalize_week_parity
from lesson_status import _parse_time_span_minutes
from timetable_bells import normalize_day_afternoons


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


def compute_offline_cycle_day(
    target_date: date,
    offline_cfg: dict[str, Any],
    calibration: dict[str, Any] | None = None,
    *,
    ics_events: list[dict[str, Any]] | None = None,
    _window: CalendarWindow | None = None,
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
        _window=_window,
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
    _window: CalendarWindow | None = None,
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
        _window=_window,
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
    _window: CalendarWindow | None = None,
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
        _window=_window,
    )
    if not _is_school_day(target_date) or target_date.weekday() >= 5:
        return None, events, tags
    return target_date.weekday() + 1, events, tags


# ---------- Legacy & Unified Runtime Schedule Resolution ----------


def _resolve_lessons(config: dict[str, Any], cycle_day: int, compressed: bool) -> list[Lesson]:
    raw_items = (config.get("cycle_days") or {}).get(str(cycle_day)) or []
    bell = config.get("bell_schedule") or {}
    cmp_periods = ((bell.get("compressed") or {}).get("periods")) or {}
    reg_periods = ((bell.get("regular") or {}).get("periods")) or {}
    use_compressed_times = bool(compressed and cmp_periods)
    times = cmp_periods if use_compressed_times else reg_periods

    resolved: list[Lesson] = []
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
    if not use_compressed_times:
        # Older templates can still contain unqualified times in day-specific slots.
        normalize_day_afternoons(resolved, shared=times)
    return resolved


def _snapshot_day(
    d: date, config: dict[str, Any], offline_cfg: dict[str, Any], cal_data: dict[str, Any],
    window: CalendarWindow, override: bool, has_shifted_suspension: bool,
) -> tuple[int | None, list[str], set[str], bool, str]:
    iso = d.isoformat()
    school_cfg = config.get("school") or {}
    calibration = config.get("calibration")
    explicit_makeup_days = window.makeup_days
    calibration_applied = False
    effective_label_mode = "snapshot"
    snap_off_merged = {
        "cycle_length": offline_cfg.get("cycle_length") or school_cfg.get("cycle_length") or len(config.get("cycle_days") or {}) or 6,
        "use_hk_holidays": offline_cfg.get("use_hk_holidays", True),
        "school_weekdays": offline_cfg.get("school_weekdays") or [0, 1, 2, 3, 4],
        "holidays": offline_cfg.get("holidays") or [],
        "exams": offline_cfg.get("exams") or [],
        "compressed": offline_cfg.get("compressed") or [],
        **{k: v for k, v in offline_cfg.items() if k in ("anchor_date", "anchor_day", "anchor_week", "term_start", "term_end")},
    }
    if override:
        if offline_cfg.get("anchor_week") or (calibration and calibration.get("anchor_week")):
            effective_label_mode = "odd_even"
            cycle_day, events, tags = compute_odd_even_day(
                d,
                snap_off_merged,
                calibration=calibration,
                _window=window,
            )
        else:
            cycle_day, events, tags = compute_offline_cycle_day(
                d,
                snap_off_merged,
                calibration=calibration,
                _window=window,
                extra_school_days=explicit_makeup_days,
            )
        calibration_applied = True
    else:
        cycle_days = cal_data.get("cycle_days") or {}
        if iso in cycle_days:
            _is_sch_d, events, tags = _prepare_calendar_context(
                d, snap_off_merged, calibration=calibration, _window=window,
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
                _window=window,
            )
        elif offline_cfg.get("anchor_date"):
            cycle_day, events, tags = compute_offline_cycle_day(
                d,
                snap_off_merged,
                calibration=calibration,
                _window=window,
                extra_school_days=explicit_makeup_days,
            )
            calibration_applied = bool(has_shifted_suspension)
        else:
            _, events, tags = _prepare_calendar_context(
                d, snap_off_merged, calibration=calibration, _window=window,
                extra_school_days=explicit_makeup_days,
            )
            cycle_day = None
    return cycle_day, events, tags, calibration_applied, effective_label_mode


def _feed_day(
    d: date, config: dict[str, Any], offline_cfg: dict[str, Any], cal_data: dict[str, Any],
    window: CalendarWindow, override: bool, has_shifted_suspension: bool,
) -> tuple[int | None, list[str], set[str], bool]:
    iso = d.isoformat()
    school_cfg = config.get("school") or {}
    calendar_mode = school_cfg.get("calendar_mode", "ics")
    calibration = config.get("calibration")
    explicit_makeup_days = window.makeup_days
    calibration_applied = False
    if override:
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
            _window=window,
            extra_school_days=explicit_makeup_days,
        )
        calibration_applied = True
    elif calendar_mode == "hybrid":
        cycle_days = cal_data.get("cycle_days") or {}
        if iso in cycle_days:
            _is_sch_d, events, tags = _prepare_calendar_context(
                d, offline_cfg, calibration=calibration, _window=window,
                extra_school_days=explicit_makeup_days,
            )
            cycle_day = cycle_days.get(iso)
            in_term = _is_sch_d.start <= d.toordinal() < _is_sch_d.end
            if "holiday" in tags or "exam" in tags or not in_term:
                cycle_day = None
        else:
            cycle_day, events, tags = compute_offline_cycle_day(
                d, offline_cfg, calibration=calibration, _window=window,
                extra_school_days=explicit_makeup_days,
            )
            calibration_applied = bool(has_shifted_suspension)
    else:
        cycle_days = cal_data.get("cycle_days") or {}
        cycle_day = cycle_days.get(iso)
        events = []
        tags = set()
        for ev in window.events:
            if ev["start"] <= iso <= ev["end"]:
                summary = str(ev.get("summary") or "").strip()
                if summary:
                    events.append(summary)
                raw_tags = ev.get("tags")
                if isinstance(raw_tags, list):
                    tags.update(str(t) for t in raw_tags if isinstance(t, str))
        if "holiday" in tags or "exam" in tags:
            cycle_day = None

    return cycle_day, events, tags, calibration_applied


def _coerce_hm(raw_hm: Any, default_hm: tuple[int, int] = (15, 35)) -> tuple[int, int]:
    if isinstance(raw_hm, (list, tuple)) and len(raw_hm) >= 2:
        try:
            hour, minute = int(raw_hm[0]), int(raw_hm[1])
            if 0 <= hour < 24 and 0 <= minute < 60:
                return hour, minute
        except (TypeError, ValueError, OverflowError):
            pass
    return default_hm


def _compressed_end_pending(compressed: dict[str, Any], lessons: list[Lesson]) -> bool:
    """An inferred end of P1 cannot dismiss a day with a scheduled, untimed P5."""
    periods = compressed.get("periods") or {}
    if not periods or not lessons or lessons[-1]["time"]:
        return False
    last_known = max((int(k) for k in periods if str(k).isdigit() and len(str(k)) <= 2), default=0)
    if last_known >= lessons[-1]["period"]:
        return False
    span = _parse_time_span_minutes(str(periods.get(str(last_known)) or ""))
    cutoff = _coerce_hm(compressed.get("dismissal_hm"), (0, 0))
    # A separately configured later dismissal remains authoritative.
    return not span or cutoff <= divmod(span[1], 60)


def get_day_info(
    config: dict[str, Any],
    target: date | str,
    cal: dict[str, Any],
    *, _window: CalendarWindow | None = None,
) -> DayInfo:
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
    cal_data = cal
    window = _window if _window is not None else CalendarWindow(
        cal_data, d, d, class_name=(config.get("student") or {}).get("class_name") or "",
    )
    explicit_makeup_days = window.makeup_days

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
            _window=window,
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
            school_days, events, tags = _prepare_calendar_context(d, offline_cfg, calibration=calibration, _window=window)
            if iso in cal_cycle_days:
                cycle_day = cal_cycle_days.get(iso)
            else:
                # The outer guard requires a known peer offset when this date is missing.
                cycle_day = cast(int, same_week_parity_offset) + d.weekday() + 1
            if not school_days(d) or d.weekday() >= 5:
                cycle_day = None
        else:
            cycle_day, events, tags = compute_odd_even_day(
                d,
                offline_cfg,
                calibration=calibration,
                _window=window,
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
            _window=window,
        )
        cal_anchor_used = bool(
            is_cal_active
            or (cal_anchor_parsed is not None and cal_has_anchor_val and not offline_cfg.get("anchor_date") and cycle_day is not None)
        )
        calibration_applied = bool(cal_anchor_used or is_cal_suspended or has_shifted_suspension)
    elif calendar_mode == "snapshot":
        cycle_day, events, tags, calibration_applied, effective_label_mode = _snapshot_day(
            d, config, offline_cfg, cal_data, window, is_cal_suspended or is_cal_active, has_shifted_suspension,
        )
    else:
        cycle_day, events, tags, calibration_applied = _feed_day(
            d, config, offline_cfg, cal_data, window, is_cal_suspended or is_cal_active, has_shifted_suspension,
        )

    lang = normalize_lang(config.get("language"))
    is_weekend = d.weekday() >= 5
    is_holiday = "holiday" in tags
    is_compressed = "compressed" in tags
    is_exam = "exam" in tags
    lessons = _resolve_lessons(config, cycle_day, is_compressed) if cycle_day else []
    saved_tip = (config.get("day_tips") or {}).get(str(cycle_day), "") if cycle_day else ""
    tip = resolve_day_tip(saved_tip, lessons, lang=lang) if cycle_day else ""
    loc_events = [localize_event_text(ev, lang) for ev in events]
    compressed = (config.get("bell_schedule") or {}).get("compressed") or {}

    return {
        "date": iso,
        "weekday": weekday_name(d.weekday(), lang),
        "is_weekend": is_weekend,
        "cycle_day": cycle_day,
        "cycle_label": format_cycle_slot_label(cycle_day, effective_label_mode, lang=lang),
        "events": loc_events,
        "is_holiday": is_holiday,
        "is_compressed": is_compressed,
        "compressed_times_set": bool(compressed.get("periods")),
        "compressed_end_pending": is_compressed and _compressed_end_pending(compressed, lessons),
        "explicitly_empty": bool(cycle_day and (config.get("cycle_days") or {}).get(str(cycle_day)) == []),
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
    now_dt: datetime | None,
    cal: dict[str, Any],
    max_lookahead_days: int = 60,
) -> dict[str, Any]:
    current = _to_local_dt(now_dt)
    today = current.date()
    cal_data = cal
    horizon = max(0, min(max_lookahead_days, (date.max - today).days))
    window = CalendarWindow(
        cal_data, today, today + timedelta(days=horizon), class_name=(config.get("student") or {}).get("class_name") or "",
    )
    today_info = get_day_info(config, today, cal=cal_data, _window=window)

    bell = config.get("bell_schedule") or {}
    reg_hm = _coerce_hm((bell.get("regular") or {}).get("dismissal_hm"), (15, 35))
    cmp_cfg = bell.get("compressed") or {}
    cmp_hm = _coerce_hm(cmp_cfg.get("dismissal_hm"), reg_hm) if cmp_cfg.get("dismissal_hm") else reg_hm
    cutoff_hm = cmp_hm if today_info["is_compressed"] else reg_hm
    if today_info["compressed_end_pending"]:
        cutoff_hm = max(cutoff_hm, reg_hm)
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
    for offset in range(1, horizon + 1):
        cand = today + timedelta(days=offset)
        cand_info = get_day_info(config, cand, cal=cal_data, _window=window)
        if cand_info["cycle_day"]:
            return {
                "info": cand_info,
                "delta_days": offset,
                "is_today_ongoing": False,
                "intervening_events": intervening[:3],
                "not_found": False,
            }
        if len(intervening) < 3 and cand_info["events"] and not cand_info["is_weekend"]:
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
