#!/usr/bin/env python3
"""
calendar_parser.py
Zero-AI-cost calendar JSON parser & Weekday Cross-Check anti-hallucination validator
for immutable HK secondary school calendar snapshots (cycle days, fixed odd/even weeks,
holidays, exams, and compressed timetable dates).
"""

from __future__ import annotations

import json
import re
import urllib.parse
from bisect import bisect_left, bisect_right
from datetime import date
from typing import Any, NamedTuple

from cycle_labels import LETTER_DAY_MAP, ROMAN_DAY_MAP, ROMAN_PATTERN, WEEKDAY_ZH, chinese_day_number
from db import infer_academic_year
from i18n import normalize_lang, to_zh_hans
from json_import import load_import_json
from models import CalendarEvent
from calendar_rules import normalize_week_parity
from ics_utils import _classify_event_tags
from school_days import parse_flexible_date
from timetable_parser import _strip_code_fences


def _parse_cycle_day_value(raw: Any) -> int | None:
    """Parse cycle day values like 1, '1', 'Day 1', 'D3', '1-IV', 'Day A', '第2日' into int."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    s = str(raw).strip()
    if not s:
        return None
    m_num = re.fullmatch(
        r"(?:(?:cycle\s*\d*\s*[-:/]?\s*)?(?:day|d)\s*(\d{1,2})|cycle\s*\d+\s*[-:/]\s*(\d{1,2})|(\d{1,2}))",
        s,
        re.I,
    )
    if m_num:
        return int(next(g for g in m_num.groups() if g is not None))
    m_rom = re.fullmatch(rf"(?:(?:c(?:ycle)?\s*)?\d{{1,2}}\s*[-/]\s*|(?:cycle\s*day\s*|day\s*))({ROMAN_PATTERN})", s, re.I)
    if m_rom:
        return ROMAN_DAY_MAP.get(m_rom.group(1).upper())
    m_let = re.fullmatch(r"(?:cycle\s*day\s*|day\s*)([a-h])", s, re.I)
    if m_let:
        return LETTER_DAY_MAP.get(m_let.group(1).upper())
    return chinese_day_number(s)


WEEKDAY_TOKEN_MAP: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "週一": 0,
    "周一": 0,
    "星期一": 0,
    "禮拜一": 0,
    "礼拜一": 0,
    "一": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "週二": 1,
    "周二": 1,
    "星期二": 1,
    "禮拜二": 1,
    "礼拜二": 1,
    "二": 1,
    "wed": 2,
    "wednesday": 2,
    "週三": 2,
    "周三": 2,
    "星期三": 2,
    "禮拜三": 2,
    "礼拜三": 2,
    "三": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "週四": 3,
    "周四": 3,
    "星期四": 3,
    "禮拜四": 3,
    "礼拜四": 3,
    "四": 3,
    "fri": 4,
    "friday": 4,
    "週五": 4,
    "周五": 4,
    "星期五": 4,
    "禮拜五": 4,
    "礼拜五": 4,
    "五": 4,
    "sat": 5,
    "saturday": 5,
    "週六": 5,
    "周六": 5,
    "星期六": 5,
    "禮拜六": 5,
    "礼拜六": 5,
    "六": 5,
    "sun": 6,
    "sunday": 6,
    "週日": 6,
    "周日": 6,
    "週天": 6,
    "周天": 6,
    "星期日": 6,
    "星期天": 6,
    "禮拜日": 6,
    "礼拜日": 6,
    "禮拜天": 6,
    "礼拜天": 6,
    "日": 6,
    "天": 6,
}

CALENDAR_AI_CONVERSION_PROMPT = """請幫我把這份香港中小學校曆（PDF / 圖片 / 網頁截圖）轉換成嚴格的純 JSON 格式，只輸出單行緊湊 JSON（不要任何解釋文字、註解、縮進空格或換行，以避開字數上限）。

重要規則（防看錯欄位）：
1. 請填寫學校英文或中文名稱 `school_name`，以及學年 `academic_year`（例如 "2026-27"）。
2. `calendar_mode` 請視乎貴校制度選填：
   - 循環周（Day 1–6 / Day 1–7 / 1-I~VI）：填 "cycle" 並寫清楚 `cycle_length`（例如 6 或 7）
   - 固定單雙周（Week A / Week B，假期不順延）：填 "odd_even"，並填 `"cycle_length": 10`
   - 固定星期一至五（香港小學／固定週，假期不順延）：填 "weekly"，並填 `"cycle_length": 5`
3. 如校曆明確標示了循環日或某基準日，請填入 `cycle_days`（例如 `{"2026-09-02":{"day":1,"weekday":"Wed"}}`）或填 `anchor_date` + `anchor_day`（單雙周則填 `"anchor_week":"A"` 或 `"B"`）。
4. 請務必從不同月份挑出 3 至 6 個日期填入 `weekday_checks`，同時寫下你在月曆格上看到的真實星期幾（Mon/Tue/Wed/Thu/Fri/Sat/Sun），供系統進行防串列交叉校驗！

請嚴格套用以下單行緊湊 JSON 結構：
```json
{"school_name":"Example Secondary School","academic_year":"2026-27","calendar_mode":"cycle","cycle_length":6,"anchor_date":"2026-09-02","anchor_day":1,"weekday_checks":[{"date":"2026-09-02","weekday":"Wed"},{"date":"2026-10-15","weekday":"Thu"},{"date":"2027-01-04","weekday":"Mon"}],"holidays":[{"start":"2026-12-21","end":"2027-01-01","label":"Christmas & New Year Holiday","weekday":"Mon"}],"exams":[{"start":"2027-01-05","end":"2027-01-15","label":"First Term Examination"}],"compressed":[{"start":"2026-11-12","end":"2026-11-12","label":"Compressed Timetable"}],"special_events":[{"start":"2026-10-22","end":"2026-10-23","label":"Sports Day"}]}
```"""

CALENDAR_AI_CONVERSION_PROMPT_EN = """Please convert this Hong Kong primary/secondary school calendar (PDF / image / screenshot) into strict minified single-line JSON (output ONLY compact JSON with no explanations, comments, indentation, or extra line breaks).

Important rules:
1. Fill in `school_name` and `academic_year` (e.g. "2026-27").
2. Choose `calendar_mode` according to the school's schedule system:
   - Cycle days (Day 1–6 / Day 1–7 / I–VI): `"cycle"` with `cycle_length` (e.g. 6 or 7)
   - Fixed Odd/Even weeks (Week A / Week B, holidays do not shift): `"odd_even"` with `"cycle_length": 10`
   - Fixed Mon–Fri (Primary schools / weekly): `"weekly"` with `"cycle_length": 5`
3. Fill in `cycle_days` (e.g. `{"2026-09-02":{"day":1,"weekday":"Wed"}}`) OR `anchor_date` + `anchor_day` (`"anchor_week":"A"` or `"B"` for odd/even).
4. Pick 3 to 6 dates across different months for `weekday_checks` using the actual weekday visible on the calendar grid (Mon/Tue/Wed/Thu/Fri/Sat/Sun) for anti-column-shift verification.

Strictly follow this minified JSON structure:
```json
{"school_name":"Example Secondary School","academic_year":"2026-27","calendar_mode":"cycle","cycle_length":6,"anchor_date":"2026-09-02","anchor_day":1,"weekday_checks":[{"date":"2026-09-02","weekday":"Wed"},{"date":"2026-10-15","weekday":"Thu"},{"date":"2027-01-04","weekday":"Mon"}],"holidays":[{"start":"2026-12-21","end":"2027-01-01","label":"Christmas & New Year Holiday","weekday":"Mon"}],"exams":[{"start":"2027-01-05","end":"2027-01-15","label":"First Term Examination"}],"compressed":[{"start":"2026-11-12","end":"2026-11-12","label":"Compressed Timetable"}],"special_events":[{"start":"2026-10-22","end":"2026-10-23","label":"Sports Day"}]}
```"""


def get_calendar_ai_conversion_prompt(lang: str = "zh-Hant") -> str:
    norm = normalize_lang(lang)
    if norm == "en":
        return CALENDAR_AI_CONVERSION_PROMPT_EN
    if norm == "zh-Hans":
        return to_zh_hans(CALENDAR_AI_CONVERSION_PROMPT)
    return CALENDAR_AI_CONVERSION_PROMPT


def parse_weekday_token(raw: str) -> int | None:
    """Map English/Chinese weekday strings to Python weekday integer (0=Mon .. 6=Sun)."""
    cleaned = re.sub(r"[\s.,()（）]+", "", (raw or "").strip().lower())
    if not cleaned:
        return None
    return WEEKDAY_TOKEN_MAP.get(cleaned)


def _normalize_academic_year(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return infer_academic_year()
    m_long = re.fullmatch(r"(\d{4})\s*[-–—/／]\s*(\d{4})", s)
    if m_long:
        y1, y2 = int(m_long.group(1)), int(m_long.group(2))
        if not (1900 <= y1 <= 9998) or y2 != y1 + 1:
            raise ValueError(f"`academic_year` 必須為連續有效學年：{s!r}（應為如 `2026-27`）")
        return f"{y1}-{y2 % 100:02d}"
    m_short = re.fullmatch(r"(\d{4})\s*[-–—/／]\s*(\d{2})", s)
    if m_short:
        y1, y2_s = int(m_short.group(1)), int(m_short.group(2))
        if not (1900 <= y1 <= 9998) or y2_s != (y1 + 1) % 100:
            raise ValueError(f"`academic_year` 必須為連續有效學年：{s!r}（應為如 `2026-27`）")
        return f"{y1}-{y2_s:02d}"
    raise ValueError(f"`academic_year` 格式無效：{s!r}（應為如 `2026-27`）")


def _parse_bool_flag(raw: Any, default: bool = True) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    tok = str(raw).strip().lower()
    if tok in ("false", "0", "no", "n", "off", "否"):
        return False
    if tok in ("true", "1", "yes", "y", "on", "是"):
        return True
    return default


_MAX_CAL_SOURCE_URL_LEN = 400


def _sanitize_cal_source_url(raw_candidate: Any, *, strict_length: bool = False) -> str:
    s = str(raw_candidate or "").strip()
    if len(s) > _MAX_CAL_SOURCE_URL_LEN:
        if strict_length:
            raise ValueError(f"`source_url` 超過 {_MAX_CAL_SOURCE_URL_LEN} 字元上限，請縮短連結或去除多餘查詢參數。")
        return ""
    if (
        not s
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "()[]\\" for ch in s)
    ):
        return ""
    if "://" not in s and re.match(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/.*)?$", s):
        s = "https://" + s
    try:
        parsed = urllib.parse.urlsplit(s)
        if parsed.port == 0:
            return ""
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("https", "http") or not parsed.netloc:
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    from ssrf_guard import (
        SSRFBlockedError,
        _is_disallowed_ip,
        _normalize_and_check_host,
        _parse_literal_ip,
    )

    try:
        ascii_host = _normalize_and_check_host(parsed.hostname or "")
    except SSRFBlockedError:
        return ""
    lit_ip = _parse_literal_ip(ascii_host)
    if lit_ip is not None:
        if _is_disallowed_ip(lit_ip):
            return ""
    elif "." not in ascii_host:
        return ""
    return s


_WeekdayClaims = list[tuple[date, str, str]]


def _parse_range_list(
    raw_items: Any,
    *,
    section_name: str,
    default_label: str,
    weekday_claims: _WeekdayClaims,
) -> list[dict[str, str]]:
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        raise ValueError(f"`{section_name}` 欄位必須為陣列 `[...]`。")
    if len(raw_items) > 200:
        raise ValueError(f"`{section_name}` 項目數超過 200 筆上限，請確認內容。")

    out: list[dict[str, str]] = []
    for idx, entry in enumerate(raw_items):
        if isinstance(entry, str):
            d = parse_flexible_date(entry)
            out.append({"start": d.isoformat(), "end": d.isoformat(), "label": default_label})
            continue
        if not isinstance(entry, dict):
            raise ValueError(f"`{section_name}[{idx}]` 必須是物件或日期字串。")
        raw_start = entry.get("start") or entry.get("date") or ""
        raw_end = entry.get("end") or raw_start
        start_d = parse_flexible_date(str(raw_start))
        end_d = parse_flexible_date(str(raw_end))
        if end_d < start_d:
            raise ValueError(f"`{section_name}[{idx}]` 的結束日期 `{end_d}` 早於開始日期 `{start_d}`。")
        if (end_d - start_d).days + 1 > 120:
            raise ValueError(f"`{section_name}[{idx}]` 區間超過 120 天上限（請檢查日期是否寫錯）。")
        label = (str(entry.get("label") or "").strip() or str(entry.get("summary") or "").strip() or default_label)[:120]
        out.append({"start": start_d.isoformat(), "end": end_d.isoformat(), "label": label})

        wd_str = str(entry.get("weekday") or "").strip()
        if wd_str:
            weekday_claims.append(
                (start_d, wd_str, f"{section_name}[{idx}] ({start_d.isoformat()})")
            )
    return out


class _Ranges(NamedTuple):
    holidays: list[dict[str, str]]
    exams: list[dict[str, str]]
    compressed: list[dict[str, str]]
    special_events: list[dict[str, str]]


class _Anchor(NamedTuple):
    iso: str = ""
    day: int | None = None
    week: str = ""


def _load_calendar(raw_text: str) -> dict[str, Any]:
    cleaned = _strip_code_fences(raw_text)
    if not cleaned:
        raise ValueError("貼上的校曆 JSON 內容是空的。")
    try:
        data = load_import_json(cleaned)
    except json.JSONDecodeError as err:
        raise ValueError(f"校曆 JSON 格式有誤（第 {err.lineno} 行第 {err.colno} 字）：{err.msg}。") from err
    if not isinstance(data, dict):
        raise ValueError("校曆 JSON 最外層必須是物件 `{...}`。")
    return data


def _school_name(data: dict[str, Any]) -> str:
    name = data.get("school_name")
    if isinstance(name, str) and 1 <= len(name.strip()) <= 80:
        return name.strip()

    days = data.get("cycle_days")
    if not data.get("holidays") and (
        isinstance(data.get("grid"), dict)
        or isinstance(data.get("elective_groups"), dict)
        or (isinstance(days, dict) and any(isinstance(v, list) for v in days.values()))
    ):
        raise ValueError("這份看起來是「班別課表 JSON」（而非學校校曆）！請改到 `/setup` → **「📄 課表匯入 → 📥 貼課表 JSON」** 匯入哦。")
    raise ValueError("JSON 缺少有效的 `school_name`（1–80 字學校名稱）。")


def _mode_and_length(data: dict[str, Any]) -> tuple[str, int | None]:
    """An omitted length is inferred from explicit days, with a six-day minimum."""
    mode = str(data.get("calendar_mode") or "cycle").strip().lower()
    if mode == "odd_even":
        return mode, 10
    if mode == "weekly":
        return mode, 5
    if mode not in {"cycle", "offline", "snapshot"}:
        raise ValueError(f"不支援的 `calendar_mode`: `{mode[:40]}`（應為 `cycle`、`odd_even`、`weekly` 或 `snapshot`）。")
    raw = data.get("cycle_length")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return mode, None
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise ValueError("`cycle_length` 必須為 2 到 14 的整數。")
    try:
        length = int(raw)
    except ValueError as err:
        raise ValueError("`cycle_length` 必須為 2 到 14 的整數。") from err
    if not 2 <= length <= 14:
        raise ValueError("`cycle_length` 超出合理範圍（需介於 2 到 14）。")
    return mode, length


def _parse_ranges(data: dict[str, Any], claims: _WeekdayClaims) -> _Ranges:
    def section(name: str, label: str) -> list[dict[str, str]]:
        items = data.get(name)
        if name == "special_events" and items is None:
            items = data.get("events")
        return _parse_range_list(items, section_name=name, default_label=label, weekday_claims=claims)

    return _Ranges(
        holidays=section("holidays", "學校假期"),
        exams=section("exams", "考試週"),
        compressed=section("compressed", "壓縮時間表"),
        special_events=section("special_events", "校園特別活動"),
    )


_LETTER_DAY = re.compile(r"(?:cycle\s*day\s*|day\s*)[a-h]", re.I)
_WEEK_SLOT = re.compile(
    r"(?:(?:week|wk|周|週)\s*([ab])|([ab])[週周]?|([單单])[週周]?|([雙双])[週周]?|(odd|even)(?:\s*week)?)\s*"
    r"(?:[-_/（(:：\s]*([1-5]|mon(?:day)?|tue(?:s|sday)?|wed(?:nesday)?|thu(?:r|rs|rsday)?|fri(?:day)?|[週周星期禮礼]{0,2}[一二三四五])[）)]?)?",
    re.I,
)


def _week_for_slot(slot: int) -> str:
    return "A" if slot <= 5 else "B"


def _check_slot_weekday(d: date, slot: int | str) -> None:
    if (int(slot) - 1) % 5 != d.weekday():
        raise ValueError(f"`cycle_days[{d}]` 的星期槽位 `{slot}` 與萬年曆（{WEEKDAY_ZH[d.weekday()]}）不符。")


def _odd_even_slot(raw: Any, d: date, claims: _WeekdayClaims) -> int | None:
    if not isinstance(raw, str):
        return raw if isinstance(raw, int) and not isinstance(raw, bool) else None
    token = raw.strip()
    match = _WEEK_SLOT.fullmatch(token)
    if not match or d.weekday() >= 5:
        # "Day B" means cycle day 2 elsewhere, never Week B in this mode.
        return None if _LETTER_DAY.fullmatch(token) else _parse_cycle_day_value(raw)

    week = next(part for part in match.groups()[:5] if part).upper()
    suffix = match.group(6) or ""
    if suffix.isdigit():
        _check_slot_weekday(d, suffix)
    elif suffix:
        claims.append((d, suffix, f"cycle_days[{d}]"))
    return (5 if week in ("B", "雙", "双", "EVEN") else 0) + d.weekday() + 1


def _parse_slot(raw: Any, d: date, mode: str, limit: int, claims: _WeekdayClaims) -> int:
    extra_week = None
    if isinstance(raw, dict):
        weekday = str(raw.get("weekday") or "").strip()
        if weekday:
            claims.append((d, weekday, f"cycle_days[{d}]"))
        day, week = raw.get("day"), raw.get("week")
        if day is not None and str(day).strip():
            raw = day
            if week is not None and str(week).strip():
                extra_week = week
        else:
            raw = week

    slot = _odd_even_slot(raw, d, claims) if mode == "odd_even" else _parse_cycle_day_value(raw)
    if slot is None:
        raise ValueError(f"`cycle_days[{d}]` 的循環日數值無效。")
    if not 1 <= slot <= limit:
        raise ValueError(f"`cycle_days[{d}]` 的值 `{slot}` 超出範圍（1–{limit}）。")
    if mode in ("weekly", "odd_even"):
        _check_slot_weekday(d, slot)
    if mode == "odd_even" and extra_week is not None:
        try:
            explicit = normalize_week_parity(str(extra_week))
        except (TypeError, ValueError) as err:
            raise ValueError(f"`cycle_days[{d}].week` 無效：{err}") from err
        derived = _week_for_slot(slot)
        if explicit != derived:
            raise ValueError(f"`cycle_days[{d}]` 的 `day`（Week {derived}）與 `week`（Week {explicit}）互相矛盾。")
    return slot


def _parse_cycle_days(raw: Any, mode: str, limit: int, claims: _WeekdayClaims) -> dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("`cycle_days` 必須是日期對應物件 `{...}`。")
    if len(raw) > 450:
        raise ValueError("`cycle_days` 條目超過 450 天上限，請確認內容。")
    days: dict[str, int] = {}
    for key, value in raw.items():
        d = parse_flexible_date(str(key))
        slot = _parse_slot(value, d, mode, limit, claims)
        iso = d.isoformat()
        if iso in days and days[iso] != slot:
            raise ValueError(f"`cycle_days` 內 `{iso}` 出現衝突的重複定義（{days[iso]} vs {slot}）。")
        days[iso] = slot
    return days


def _anchor_week(data: dict[str, Any], d: date, explicit_slot: int | None) -> str:
    raw_week = str(data.get("anchor_week") or "").strip()
    raw_day = data.get("anchor_day")
    derived = ""
    if raw_day is not None:
        if isinstance(raw_day, str) and _LETTER_DAY.fullmatch(raw_day.strip()):
            raise ValueError("單雙周模式請填寫 `anchor_week`（`A` 或 `B`）或 1–10 的數字槽位，不要填 `Day A/B`。")
        slot = _parse_cycle_day_value(raw_day)
        if slot is None or not 1 <= slot <= 10:
            raise ValueError("`anchor_day` 在單雙周模式下必須介於 1 到 10。")
        if (slot - 1) % 5 != d.weekday():
            raise ValueError(f"`anchor_day`（{slot}）與基準日 `{d}` 的星期（{WEEKDAY_ZH[d.weekday()]}）不符。")
        derived = _week_for_slot(slot)

    explicit = _week_for_slot(explicit_slot) if explicit_slot is not None else ""
    week = normalize_week_parity(raw_week or derived or explicit)
    if derived and derived != week:
        raise ValueError("`anchor_week` 與 `anchor_day` 所代表的單雙周不一致。")
    if explicit and explicit != week:
        raise ValueError(f"基準日 `{d}` 的 `anchor_week`（{week}）與 `cycle_days`（Week {explicit}）互相矛盾。")
    return week


def _parse_anchor(data: dict[str, Any], mode: str, length: int, days: dict[str, int]) -> _Anchor:
    if mode == "cycle" and data.get("anchor_week"):
        raise ValueError("`calendar_mode` 為 `cycle` 時不應同時填寫單雙周 `anchor_week`（如為單雙周請改填 `odd_even`）。")
    if not data.get("anchor_date"):
        if any(data.get(k) is not None and str(data[k]).strip() for k in ("anchor_day", "anchor_week")):
            raise ValueError("已填寫 `anchor_day` 或 `anchor_week`，但缺少對應的 `anchor_date`（YYYY-MM-DD）。")
        if mode == "odd_even" and days:
            # Weekend slots were rejected while normalizing days.
            first = min(days)
            return _Anchor(first, week=_week_for_slot(days[first]))
        return _Anchor()

    d = parse_flexible_date(str(data["anchor_date"]))
    iso = d.isoformat()
    explicit = days.get(iso)
    if mode == "odd_even":
        return _Anchor(iso, week=_anchor_week(data, d, explicit))
    if mode == "weekly":
        return _Anchor(iso)
    if data.get("anchor_day") is None:
        if explicit is None:
            raise ValueError("`anchor_date` 已填寫，但缺少對應的 `anchor_day`（例如 `1` 或 `Day 1`）。")
        return _Anchor(iso, day=explicit)
    day = _parse_cycle_day_value(data["anchor_day"])
    if day is None or not 1 <= day <= length:
        raise ValueError(f"`anchor_day` 必須介於 1 到 {length}（如 `1` 或 `Day 1`）。")
    if explicit is not None and explicit != day:
        raise ValueError(f"基準日 `{iso}` 的 `anchor_day`（Day {day}）與 `cycle_days`（Day {explicit}）互相矛盾。")
    return _Anchor(iso, day=day)


def _check_weekdays(raw: Any, claims: _WeekdayClaims) -> tuple[int, list[str]]:
    if raw is not None:
        if not isinstance(raw, list):
            raise ValueError("`weekday_checks` 必須是陣列 `[...]`。")
        for idx, check in enumerate(raw):
            if not isinstance(check, dict) or not check.get("date") or not check.get("weekday"):
                raise ValueError(f"`weekday_checks[{idx}]` 缺少 `date` 或 `weekday` 欄位。")
            d = parse_flexible_date(str(check["date"]))
            claims.append((d, str(check["weekday"]), f"weekday_checks[{idx}]"))

    mismatches: list[str] = []
    checked: set[date] = set()
    for d, label, source in claims:
        claimed = parse_weekday_token(label)
        if claimed is None:
            raise ValueError(f"{source} 的星期標記 `{label[:40]}` 無法識別（請用 Mon..Sun 或 週一..週日）。")
        checked.add(d)
        if claimed != d.weekday():
            mismatches.append(
                f"`{d}` 宣稱是 `{label[:40]}`，實際萬年曆是 `{WEEKDAY_ZH[d.weekday()]}`（{source}）"
            )
    return len(checked), mismatches


def _event_ranges(ranges: _Ranges) -> list[CalendarEvent]:
    events: list[CalendarEvent] = []
    for items, tag in (
        (ranges.holidays, "holiday"), (ranges.exams, "exam"),
        (ranges.compressed, "compressed"), (ranges.special_events, None),
    ):
        for item in items:
            events.append({
                "start": item["start"], "end": item["end"], "summary": item["label"],
                "tags": [tag] if tag else _classify_event_tags(item["label"]),
            })
    return events


def _preview_warnings(
    checked: int, days: dict[str, int], holidays: list[dict[str, str]],
    year: str, anchor: _Anchor, events: list[CalendarEvent],
) -> list[str]:
    warnings: list[str] = []
    if checked == 0:
        warnings.append("此 JSON 未附帶星期交叉指紋，請於下方預覽特別核對開學日與假期日期。")

    dates = sorted(days)
    sundays = [iso for iso in dates if date.fromisoformat(iso).weekday() == 6]
    if sundays:
        warnings.append(f"有 {len(sundays)} 個循環日落在星期日（例如 `{sundays[0]}`），請確認無誤。")

    # Canonical ISO dates sort chronologically. Only collect scheduled dates
    # inside closed holiday intervals, without expanding every day of each range.
    overlap: set[str] = set()
    for holiday in holidays:
        start = bisect_left(dates, holiday["start"])
        end = bisect_right(dates, holiday["end"])
        overlap.update(dates[start:end])
    if overlap:
        warnings.append(f"有 {len(overlap)} 個循環日與假期重疊（例如 `{min(overlap)}`），請確認是否調課。")

    match = re.match(r"^(\d{4})-", year)
    if match:
        ay_start = date(int(match.group(1)), 7, 1).isoformat()
        ay_end = date(int(match.group(1)) + 1, 9, 30).isoformat()
        all_dates = dates + ([anchor.iso] if anchor.iso else []) + [event["start"] for event in events]
        if all_dates and all(iso < ay_start or iso > ay_end for iso in all_dates):
            warnings.append(f"此校曆的所有日期均落在學年 `{year}`（{ay_start}～{ay_end}）以外，請確認 `academic_year` 是否正確。")
    return warnings


def _offline_config(
    data: dict[str, Any], mode: str, length: int, anchor: _Anchor, ranges: _Ranges,
) -> dict[str, Any]:
    fixed = mode in ("odd_even", "weekly")
    if not (anchor.iso or ranges.holidays or ranges.exams or ranges.compressed or fixed or "use_hk_holidays" in data):
        return {}
    return {
        "calendar_mode": mode if fixed else "offline",
        "cycle_length": length,
        "anchor_date": anchor.iso,
        "anchor_day": anchor.day,
        "anchor_week": anchor.week,
        "use_hk_holidays": _parse_bool_flag(data.get("use_hk_holidays"), True),
        "school_weekdays": [0, 1, 2, 3, 4],
        "holidays": ranges.holidays,
        "exams": ranges.exams,
        "compressed": ranges.compressed,
    }


def _invalid_calendar(error: str, mismatches: list[str] | None = None) -> dict[str, Any]:
    return {"ok": False, "error": error, "mismatches": mismatches or [], "warnings": []}


def validate_calendar_json_with_weekday_crosscheck(
    raw_text: str,
    *,
    default_source_url: str = "",
) -> dict[str, Any]:
    """Validate a calendar snapshot, checking weekday claims before producing a draft."""
    try:
        data = _load_calendar(raw_text)
        school_name = _school_name(data)
        year = _normalize_academic_year(str(data.get("academic_year") or ""))
        mode, length = _mode_and_length(data)

        # Keep the source order for the mismatch preview and first validation error.
        claims: _WeekdayClaims = []
        ranges = _parse_ranges(data, claims)
        days = _parse_cycle_days(data.get("cycle_days"), mode, length or 14, claims)
        if length is None:
            length = max(6, max(days.values(), default=0))
        anchor = _parse_anchor(data, mode, length, days)
        checked, mismatches = _check_weekdays(data.get("weekday_checks"), claims)
        if mismatches:
            return _invalid_calendar(
                "⚠️ **偵測到日期與星期交叉校驗失敗（疑似 AI 讀表串列幻覺）**：\n"
                + "\n".join(f"- {m}" for m in mismatches[:5])
                + "\n請重新核對原校曆的欄位對齊後再匯入！",
                mismatches,
            )

        if mode == "odd_even":
            # A missing weekday inherits parity from its peers, including the anchor.
            weeks: dict[tuple[int, int], str] = {}
            parities = [(day, _week_for_slot(value)) for day, value in days.items()]
            if anchor.iso:
                parities.append((anchor.iso, anchor.week))
            for iso, parity in parities:
                iso_year, iso_week, _ = date.fromisoformat(iso).isocalendar()
                if weeks.setdefault((iso_year, iso_week), parity) != parity:
                    raise ValueError(f"{iso} 所在星期同時標為 Week A 及 Week B，請檢查基準日和循環日。")

        events = _event_ranges(ranges)
        if not days and not anchor.iso and not events and mode != "weekly":
            raise ValueError("這份校曆 JSON 既沒有 `cycle_days`／`anchor_date`，也沒有假期或活動資料。")
        source_url = (
            _sanitize_cal_source_url(data.get("source_url"), strict_length=True)
            or _sanitize_cal_source_url(default_source_url, strict_length=True)
        )
    except ValueError as err:
        return _invalid_calendar(str(err))

    draft = {
        "school_name": school_name,
        "academic_year": year,
        "source_url": source_url,
        "source_sha256": "",
        "calendar_mode": mode if mode in ("odd_even", "weekly") else "snapshot",
        "cycle_length": length,
        "calendar_payload": {
            "cycle_days": days,
            "event_ranges": events,
            "offline_config": _offline_config(data, mode, length, anchor, ranges),
        },
        "summary": {
            "cycle_days": len(days),
            "holidays": len(ranges.holidays),
            "exams": len(ranges.exams),
            "compressed": len(ranges.compressed),
            "events": len(ranges.special_events),
        },
    }
    return {
        "ok": True,
        "error": "",
        "mismatches": [],
        "warnings": _preview_warnings(checked, days, ranges.holidays, year, anchor, events),
        "checked_weekdays": checked,
        "draft": draft,
    }
