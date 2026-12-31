"""Assemble day, cycle, week and next-school responses from a supplied calendar."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any
from school_days import CalendarWindow, _safe_parse_date
from models import ConfiguredSchedule, DayInfo
from hk_holidays import resolve_day_tip
from cycle_labels import ROMAN_PATTERN, chinese_day_number, LETTER_DAY_MAP, ROMAN_DAY_MAP
from i18n import normalize_lang, tr
from schedule_clock import _to_local_dt
from lesson_status import compute_live_lesson_status, _relative_label
from schedule_rules import _resolve_lessons, format_cycle_slot_label, find_next_school_day, get_day_info


def _week_payload(
    config: dict[str, Any], cal: dict[str, Any], start: date, today: date,
    lang: str, sync_banner: dict[str, Any] | None,
) -> ConfiguredSchedule:
    end = start + timedelta(days=6)
    window = CalendarWindow(
        cal, start, end, class_name=(config.get("student") or {}).get("class_name") or "",
    )
    return {
        "kind": "week",
        "mode": "week",
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "today_iso": today.isoformat(),
        "days": [get_day_info(config, start + timedelta(days=i), cal=cal, _window=window) for i in range(7)],
        "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
        "sync_banner": sync_banner,
        "language": lang,
    }


_RELATIVE_DAYS = {
    "今天": 0, "今日": 0, "today": 0,
    "明天": 1, "明日": 1, "tomorrow": 1,
    "後天": 2, "后天": 2,
    "昨天": -1, "昨日": -1, "yesterday": -1,
}
_WEEKDAYS = {
    "mon": 0, "monday": 0, "週一": 0, "周一": 0, "星期一": 0, "禮拜一": 0, "礼拜一": 0,
    "tue": 1, "tues": 1, "tuesday": 1, "週二": 1, "周二": 1, "星期二": 1, "禮拜二": 1, "礼拜二": 1,
    "wed": 2, "wednesday": 2, "週三": 2, "周三": 2, "星期三": 2, "禮拜三": 2, "礼拜三": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "週四": 3, "周四": 3, "星期四": 3, "禮拜四": 3, "礼拜四": 3,
    "fri": 4, "friday": 4, "週五": 4, "周五": 4, "星期五": 4, "禮拜五": 4, "礼拜五": 4,
    "sat": 5, "saturday": 5, "週六": 5, "周六": 5, "星期六": 5, "禮拜六": 5, "礼拜六": 5,
    "sun": 6, "sunday": 6, "週日": 6, "周日": 6, "週天": 6, "周天": 6, "星期日": 6, "星期天": 6, "禮拜日": 6, "礼拜日": 6, "禮拜天": 6, "礼拜天": 6,
}
_WEEK_SLOTS = {key: i + 1 for key, i in _WEEKDAYS.items() if i < 5}
_WEEK_SLOTS.update({key: i for i, char in enumerate("一二三四五", 1) for key in (char, str(i))})


def _odd_even_slot(q_low: str) -> int | None:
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
        wd_num = _WEEK_SLOTS.get(wd_tok)
        if wd_num is not None:
            return wk_idx * 5 + wd_num
    return None


def _cycle_number(custom_q: str) -> int | None:
    q_low = custom_q.lower()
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
    return day_num_q


def _calendar_date(custom_q: str, today: date) -> date | None:
    m_iso = re.fullmatch(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?", custom_q)
    if m_iso:
        return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
    m_md = re.fullmatch(r"(\d{1,2})[-/.月](\d{1,2})日?", custom_q)
    if not m_md:
        return None
    month, day_val = int(m_md.group(1)), int(m_md.group(2))
    # July and August use the upcoming school year, keeping summer dates in this year.
    if today.month >= 9:
        year = today.year if month >= 9 else today.year + 1
    elif today.month >= 7:
        year = today.year if month >= 7 else today.year + 1
    else:
        year = today.year - 1 if month >= 9 else today.year
    return date(year, month, day_val)


def _cycle_payload(
    config: dict[str, Any], cal: dict[str, Any], slot: int, cal_mode: str, lang: str,
) -> ConfiguredSchedule:
    lessons = _resolve_lessons(config, slot, compressed=False)
    saved_tip = (config.get("day_tips") or {}).get(str(slot), "")
    return {
        "kind": "cycle",
        "mode": "custom",
        "cycle_day": slot,
        "cycle_label": format_cycle_slot_label(slot, cal_mode, lang=lang),
        "lessons": lessons,
        "tip": resolve_day_tip(saved_tip, lessons, lang=lang),
        "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")),
        "sync_banner": None,
        "language": lang,
    }


def _live_status_for_day(
    info: DayInfo, config: dict[str, Any], current: datetime, lang: str,
) -> dict[str, Any] | None:
    if info.get("is_compressed") and not info.get("compressed_times_set"):
        return None
    return compute_live_lesson_status(
        info.get("lessons") or [],
        info["date"],
        current,
        subjects_cfg=config.get("subjects"),
        homeroom=(config.get("student") or {}).get("homeroom", ""),
        lang=lang,
    )


def _date_payload(
    config: dict[str, Any], cal: dict[str, Any], target: date, current: datetime, mode_key: str,
    prefix: str, lang: str, sync_banner: dict[str, Any] | None,
) -> ConfiguredSchedule:
    info = get_day_info(config, target, cal=cal)
    live_status = _live_status_for_day(info, config, current, lang)
    return {
        "kind": "single",
        "mode": mode_key,
        "heading_prefix": prefix,
        "relative_label": _relative_label((target - current.date()).days, lang),
        "info": info,
        "live_status": live_status,
        "intervening_events": [],
        "sync_banner": sync_banner,
        "language": lang,
    }


def _custom_payload(
    config: dict[str, Any], cal: dict[str, Any], custom_q: str, current: datetime,
    lang: str, sync_banner: dict[str, Any] | None,
) -> ConfiguredSchedule:
    today = current.date()
    q_low = custom_q.lower()
    cal_mode = (config.get("school") or {}).get("calendar_mode", "offline")
    slots = config.get("cycle_days") or {}

    def error(message: str) -> ConfiguredSchedule:
        return {
            "kind": "error", "mode": "custom", "message": message,
            "synced_at_local": cal.get("synced_at_local", tr(lang, "未知", "Unknown")), "language": lang,
        }

    # Previous and next week buttons carry an explicit starting date.
    week = re.fullmatch(r"week\s*:\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2})", q_low)
    if week:
        start = _safe_parse_date(week.group(1))
        if start is not None and 1900 <= start.year <= 2100:
            return _week_payload(config, cal, start, today, lang, sync_banner)
        return error(tr(lang, f"日期範圍 `{custom_q}` 超出支援範圍。", f"Date range `{custom_q}` is out of supported range."))

    slot = _odd_even_slot(q_low)
    if slot is not None:
        if str(slot) not in slots:
            lbl = format_cycle_slot_label(slot, "odd_even", lang=lang)
            return error(tr(lang, f"你的課表裡找不到 `{lbl}`（第 {slot} 欄）哦。", f"`{lbl}` (slot {slot}) was not found in your timetable."))
        return _cycle_payload(config, cal, slot, "odd_even", lang)

    day_num = _cycle_number(custom_q)
    if day_num is not None:
        if str(day_num) not in slots:
            label = format_cycle_slot_label(day_num, cal_mode, lang=lang) or f"Day {day_num}"
            return error(tr(lang, f"你的課表裡找不到 `{label}` 哦。", f"`{label}` was not found in your timetable."))
        return _cycle_payload(config, cal, day_num, cal_mode, lang)

    target: date | None
    if q_low in _RELATIVE_DAYS:
        target = today + timedelta(days=_RELATIVE_DAYS[q_low])
    elif q_low in _WEEKDAYS:
        idx = _WEEKDAYS[q_low]
        if cal_mode == "weekly" and idx < 5 and str(idx + 1) in slots:
            return _cycle_payload(config, cal, idx + 1, "weekly", lang)
        target = today + timedelta(days=(idx - today.weekday()) % 7)
    else:
        try:
            target = _calendar_date(custom_q, today)
        except ValueError:
            if re.match(r"\d{4}", custom_q):
                return error(tr(lang, f"日期 `{custom_q}` 無效，請重新檢查。", f"Invalid date `{custom_q}`."))
            return error(tr(lang, f"日期 `{custom_q}` 不存在，請重新檢查。", f"Date `{custom_q}` does not exist."))

    if target is None:
        return error(tr(
            lang,
            f"未能識別 `{custom_q}`，請輸入如 `Day 3`、`週三`、`12-07` 或 `2027-01-05`。",
            f"Could not parse `{custom_q}`. Try `Day 3`, `Mon`, `12-07`, or `2027-01-05`.",
        ))
    return _date_payload(config, cal, target, current, "custom", tr(lang, "🔎 指定日期", "🔎 Date Lookup"), lang, None)


def _build_payload_with_cal(
    config: dict[str, Any],
    cal: dict[str, Any],
    mode: str = "next_school",
    custom: str = "",
    now_dt: datetime | None = None,
    sync_banner: dict[str, Any] | None = None,
) -> ConfiguredSchedule:
    current = _to_local_dt(now_dt)
    today = current.date()
    custom_q = (custom or "").strip()
    lang = normalize_lang(config.get("language"))

    if custom_q:
        return _custom_payload(config, cal, custom_q, current, lang, sync_banner)

    mode_key = (mode or "next_school").strip().lower()
    if mode_key == "week":
        return _week_payload(config, cal, today, today, lang, sync_banner)

    if mode_key in ("today", "tomorrow", "day_after"):
        offset = {"today": 0, "tomorrow": 1, "day_after": 2}[mode_key]
        prefix = {
            "today": tr(lang, "📅 今天", "📅 Today"),
            "tomorrow": tr(lang, "🌅 明天", "🌅 Tomorrow"),
            "day_after": tr(lang, "🗓️ 後天", "🗓️ In 2 Days"),
        }[mode_key]
        return _date_payload(config, cal, today + timedelta(days=offset), current, mode_key, prefix, lang, sync_banner)

    res = find_next_school_day(config, now_dt=current, cal=cal)
    live_status = _live_status_for_day(res["info"], config, current, lang)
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
