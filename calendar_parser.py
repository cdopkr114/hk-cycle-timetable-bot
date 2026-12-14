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
from datetime import date, timedelta
from typing import Any

from db import infer_academic_year
from i18n import normalize_lang, to_zh_hans
from schedule_engine import (
    LETTER_DAY_MAP,
    ROMAN_DAY_MAP,
    WEEKDAY_ZH,
    _classify_event_tags,
    normalize_week_parity,
    parse_flexible_date,
)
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
    m_num = re.fullmatch(r"(?:cycle\s*\d*\s*[-:/]?\s*)?(?:day\s*|d\s*)?(\d{1,2})", s, re.I)
    if m_num:
        return int(m_num.group(1))
    m_rom = re.fullmatch(r"(?:(?:c(?:ycle)?\s*)?\d{1,2}\s*[-/]\s*|(?:cycle\s*day\s*|day\s*))(viii|vii|vi|iv|ix|iii|ii|i|v|x)", s, re.I)
    if m_rom:
        return ROMAN_DAY_MAP.get(m_rom.group(1).upper())
    m_let = re.fullmatch(r"(?:cycle\s*day\s*|day\s*)([a-h])", s, re.I)
    if m_let:
        return LETTER_DAY_MAP.get(m_let.group(1).upper())
    m_zh = re.fullmatch(r"第\s*([1-9]\d?|[一二三四五六七八九十])\s*[日天]", s)
    if m_zh:
        tok = m_zh.group(1)
        zh_map = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
        return int(tok) if tok.isdigit() else zh_map.get(tok)
    return None

WEEKDAY_TOKEN_MAP: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "週一": 0,
    "周一": 0,
    "星期一": 0,
    "禮拜一": 0,
    "一": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "週二": 1,
    "周二": 1,
    "星期二": 1,
    "禮拜二": 1,
    "二": 1,
    "wed": 2,
    "wednesday": 2,
    "週三": 2,
    "周三": 2,
    "星期三": 2,
    "禮拜三": 2,
    "三": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "週四": 3,
    "周四": 3,
    "星期四": 3,
    "禮拜四": 3,
    "四": 3,
    "fri": 4,
    "friday": 4,
    "週五": 4,
    "周五": 4,
    "星期五": 4,
    "禮拜五": 4,
    "五": 4,
    "sat": 5,
    "saturday": 5,
    "週六": 5,
    "周六": 5,
    "星期六": 5,
    "禮拜六": 5,
    "六": 5,
    "sun": 6,
    "sunday": 6,
    "週日": 6,
    "周日": 6,
    "星期日": 6,
    "星期天": 6,
    "禮拜日": 6,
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
    if cleaned in WEEKDAY_TOKEN_MAP:
        return WEEKDAY_TOKEN_MAP[cleaned]
    if len(cleaned) >= 3 and cleaned[:3] in WEEKDAY_TOKEN_MAP:
        return WEEKDAY_TOKEN_MAP[cleaned[:3]]
    return None


def _normalize_academic_year(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return infer_academic_year()
    m_long = re.fullmatch(r"(\d{4})\s*[-/]\s*(\d{4})", s)
    if m_long:
        return f"{m_long.group(1)}-{m_long.group(2)[-2:]}"
    m_short = re.fullmatch(r"(\d{4})\s*[-/]\s*(\d{2})", s)
    if m_short:
        return f"{m_short.group(1)}-{m_short.group(2)}"
    raise ValueError(f"`academic_year` 格式無效：{s!r}（應為如 `2026-27`）")


def _parse_range_list(
    raw_items: Any,
    *,
    section_name: str,
    default_label: str,
    weekday_claims: list[tuple[date, str, str]],
) -> list[dict[str, str]]:
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        raise ValueError(f"`{section_name}` 欄位必須為陣列 `[...]`。")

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
        if (end_d - start_d).days > 120:
            raise ValueError(f"`{section_name}[{idx}]` 區間超過 120 天上限（請檢查日期是否寫錯）。")
        label = str(entry.get("label") or entry.get("summary") or default_label).strip()[:120]
        out.append({"start": start_d.isoformat(), "end": end_d.isoformat(), "label": label})

        if entry.get("weekday"):
            weekday_claims.append(
                (start_d, str(entry["weekday"]), f"{section_name}[{idx}] ({start_d.isoformat()})")
            )
    return out


def validate_calendar_json_with_weekday_crosscheck(
    raw_text: str,
    *,
    default_source_url: str = "",
) -> dict[str, Any]:
    """
    Validate a calendar JSON payload and enforce Date + Weekday cross-check verification
    to catch AI column-alignment hallucinations before creating a calendar snapshot.
    """
    cleaned = _strip_code_fences(raw_text)
    if not cleaned:
        return {"ok": False, "error": "貼上的校曆 JSON 內容是空的。", "mismatches": [], "warnings": []}

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as err:
        return {
            "ok": False,
            "error": f"校曆 JSON 格式有誤（第 {err.lineno} 行第 {err.colno} 字）：{err.msg}。",
            "mismatches": [],
            "warnings": [],
        }

    if not isinstance(data, dict):
        return {"ok": False, "error": "校曆 JSON 最外層必須是物件 `{...}`。", "mismatches": [], "warnings": []}

    school_name = str(data.get("school_name") or "").strip()
    if not school_name or len(school_name) > 80:
        has_timetable_cycle_days = isinstance(data.get("cycle_days"), dict) and any(
            isinstance(v, list) for v in data["cycle_days"].values()
        )
        if (
            isinstance(data.get("grid"), dict)
            or isinstance(data.get("elective_groups"), dict)
            or has_timetable_cycle_days
        ) and not data.get("holidays"):
            return {
                "ok": False,
                "error": "這份看起來是「班別課表 JSON」（而非學校校曆）！請改到 `/setup` → **「📄 課表匯入 → 📥 貼課表 JSON」** 匯入哦。",
                "mismatches": [],
                "warnings": [],
            }
        return {
            "ok": False,
            "error": "JSON 缺少有效的 `school_name`（1–80 字學校名稱）。",
            "mismatches": [],
            "warnings": [],
        }

    try:
        academic_year = _normalize_academic_year(str(data.get("academic_year") or ""))
    except ValueError as err:
        return {"ok": False, "error": str(err), "mismatches": [], "warnings": []}

    raw_mode = str(data.get("calendar_mode") or "cycle").strip().lower()
    if raw_mode not in {"cycle", "offline", "snapshot", "odd_even", "weekly"}:
        return {
            "ok": False,
            "error": f"不支援的 `calendar_mode`: `{raw_mode}`（應為 `cycle`、`odd_even`、`weekly` 或 `snapshot`）。",
            "mismatches": [],
            "warnings": [],
        }

    if raw_mode == "odd_even":
        cycle_len = 10
    elif raw_mode == "weekly":
        cycle_len = 5
    else:
        try:
            cycle_len = int(data.get("cycle_length") or 6)
        except (TypeError, ValueError):
            return {"ok": False, "error": "`cycle_length` 必須為 2 到 14 的整數。", "mismatches": [], "warnings": []}
        if not (2 <= cycle_len <= 14):
            return {"ok": False, "error": "`cycle_length` 超出合理範圍（需介於 2 到 14）。", "mismatches": [], "warnings": []}

    weekday_claims: list[tuple[date, str, str]] = []
    try:
        holidays = _parse_range_list(
            data.get("holidays"),
            section_name="holidays",
            default_label="學校假期",
            weekday_claims=weekday_claims,
        )
        exams = _parse_range_list(
            data.get("exams"),
            section_name="exams",
            default_label="考試週",
            weekday_claims=weekday_claims,
        )
        compressed = _parse_range_list(
            data.get("compressed"),
            section_name="compressed",
            default_label="壓縮時間表",
            weekday_claims=weekday_claims,
        )
        special_events = _parse_range_list(
            data.get("special_events") if data.get("special_events") is not None else data.get("events"),
            section_name="special_events",
            default_label="校園特別活動",
            weekday_claims=weekday_claims,
        )
    except ValueError as err:
        return {"ok": False, "error": str(err), "mismatches": [], "warnings": []}

    # Explicit per-date cycle_days
    norm_cycle_days: dict[str, int] = {}
    raw_cycle_days = data.get("cycle_days")
    if raw_cycle_days is not None:
        if not isinstance(raw_cycle_days, dict):
            return {"ok": False, "error": "`cycle_days` 必須是日期對應物件 `{...}`。", "mismatches": [], "warnings": []}
        max_slot = 5 if raw_mode == "weekly" else (10 if raw_mode == "odd_even" else 14)
        for raw_d, val in raw_cycle_days.items():
            try:
                d_obj = parse_flexible_date(str(raw_d))
            except ValueError as err:
                return {"ok": False, "error": str(err), "mismatches": [], "warnings": []}
            if isinstance(val, dict):
                raw_day_val = val.get("day") if val.get("day") is not None else val.get("week")
                if val.get("weekday"):
                    weekday_claims.append((d_obj, str(val["weekday"]), f"cycle_days[{d_obj.isoformat()}]"))
            else:
                raw_day_val = val
            day_num: int | None = None
            if raw_mode == "odd_even" and isinstance(raw_day_val, str):
                m_oe_val = re.match(
                    r"^\s*(?:(?:week|wk|周|週)\s*([ab])|([ab])|([單单])[週周]?|([雙双])[週周]?)\b",
                    raw_day_val,
                    re.I,
                )
                if m_oe_val and d_obj.weekday() < 5:
                    wk_tok = (m_oe_val.group(1) or m_oe_val.group(2) or m_oe_val.group(3) or m_oe_val.group(4) or "").upper()
                    day_num = (5 if wk_tok in ("B", "雙", "双") else 0) + d_obj.weekday() + 1
            if day_num is None:
                day_num = _parse_cycle_day_value(raw_day_val)
            if day_num is None:
                return {"ok": False, "error": f"`cycle_days[{d_obj.isoformat()}]` 的循環日數值無效。", "mismatches": [], "warnings": []}
            if not (1 <= day_num <= max_slot):
                return {"ok": False, "error": f"`cycle_days[{d_obj.isoformat()}]` 的值 `{day_num}` 超出範圍（1–{max_slot}）。", "mismatches": [], "warnings": []}
            norm_cycle_days[d_obj.isoformat()] = day_num
        if raw_mode not in ("odd_even", "weekly") and norm_cycle_days:
            cycle_len = max(cycle_len, max(norm_cycle_days.values()))

    # Optional anchor_date + anchor_day / anchor_week
    anchor_date_iso = ""
    anchor_day_int: int | None = None
    anchor_week = ""
    if data.get("anchor_date"):
        try:
            a_d = parse_flexible_date(str(data["anchor_date"]))
            anchor_date_iso = a_d.isoformat()
        except ValueError as err:
            return {"ok": False, "error": str(err), "mismatches": [], "warnings": []}
        if raw_mode == "odd_even" or data.get("anchor_week"):
            try:
                raw_wk = str(data.get("anchor_week") or "")
                if not raw_wk and data.get("anchor_day"):
                    parsed_ad = _parse_cycle_day_value(data["anchor_day"])
                    if parsed_ad is not None:
                        raw_wk = "A" if parsed_ad <= 5 else "B"
                anchor_week = normalize_week_parity(raw_wk)
            except (TypeError, ValueError) as err:
                return {"ok": False, "error": str(err), "mismatches": [], "warnings": []}
        elif raw_mode != "weekly":
            if data.get("anchor_day") is not None:
                parsed_ad = _parse_cycle_day_value(data["anchor_day"])
                if parsed_ad is None or not (1 <= parsed_ad <= cycle_len):
                    return {"ok": False, "error": f"`anchor_day` 必須介於 1 到 {cycle_len}（如 `1` 或 `Day 1`）。", "mismatches": [], "warnings": []}
                anchor_day_int = parsed_ad
            elif anchor_date_iso in norm_cycle_days:
                anchor_day_int = norm_cycle_days[anchor_date_iso]
            elif not norm_cycle_days:
                return {
                    "ok": False,
                    "error": "`anchor_date` 已填寫，但缺少對應的 `anchor_day`（例如 `1` 或 `Day 1`）。",
                    "mismatches": [],
                    "warnings": [],
                }

    # Weekday cross-check fingerprints
    raw_checks = data.get("weekday_checks")
    if raw_checks is not None:
        if not isinstance(raw_checks, list):
            return {"ok": False, "error": "`weekday_checks` 必須是陣列 `[...]`。", "mismatches": [], "warnings": []}
        for idx, chk in enumerate(raw_checks):
            if not isinstance(chk, dict) or not chk.get("date") or not chk.get("weekday"):
                return {
                    "ok": False,
                    "error": f"`weekday_checks[{idx}]` 缺少 `date` 或 `weekday` 欄位。",
                    "mismatches": [],
                    "warnings": [],
                }
            try:
                chk_d = parse_flexible_date(str(chk["date"]))
            except ValueError as err:
                return {"ok": False, "error": str(err), "mismatches": [], "warnings": []}
            weekday_claims.append((chk_d, str(chk["weekday"]), f"weekday_checks[{idx}]"))

    mismatches: list[str] = []
    checked_weekdays = 0
    for chk_d, raw_wd, src_label in weekday_claims:
        parsed_wd = parse_weekday_token(raw_wd)
        if parsed_wd is None:
            return {
                "ok": False,
                "error": f"{src_label} 的星期標記 `{raw_wd}` 無法識別（請用 Mon..Sun 或 週一..週日）。",
                "mismatches": [],
                "warnings": [],
            }
        checked_weekdays += 1
        actual_wd = chk_d.weekday()
        if parsed_wd != actual_wd:
            mismatches.append(
                f"`{chk_d.isoformat()}` 宣稱是 `{raw_wd}`，實際萬年曆是 `{WEEKDAY_ZH[actual_wd]}`（{src_label}）"
            )

    if mismatches:
        return {
            "ok": False,
            "error": (
                "⚠️ **偵測到日期與星期交叉校驗失敗（疑似 AI 讀表串列幻覺）**：\n"
                + "\n".join(f"- {m}" for m in mismatches[:5])
                + "\n請重新核對原校曆的欄位對齊後再匯入！"
            ),
            "mismatches": mismatches,
            "warnings": [],
        }

    # Build normalized event_ranges & collect non-fatal preview warnings
    event_ranges: list[dict[str, Any]] = []
    holiday_date_set: set[str] = set()
    for rng in holidays:
        event_ranges.append({"start": rng["start"], "end": rng["end"], "summary": rng["label"], "tags": ["holiday"]})
        cur = date.fromisoformat(rng["start"])
        end = date.fromisoformat(rng["end"])
        while cur <= end:
            holiday_date_set.add(cur.isoformat())
            cur += timedelta(days=1)
    for rng in exams:
        event_ranges.append({"start": rng["start"], "end": rng["end"], "summary": rng["label"], "tags": ["exam"]})
    for rng in compressed:
        event_ranges.append({"start": rng["start"], "end": rng["end"], "summary": rng["label"], "tags": ["compressed"]})
    for rng in special_events:
        event_ranges.append(
            {
                "start": rng["start"],
                "end": rng["end"],
                "summary": rng["label"],
                "tags": _classify_event_tags(rng["label"]),
            }
        )

    warnings: list[str] = []
    if checked_weekdays == 0:
        warnings.append("此 JSON 未附帶星期交叉指紋，請於下方預覽特別核對開學日與假期日期。")

    sunday_hits = [iso for iso in sorted(norm_cycle_days) if date.fromisoformat(iso).weekday() == 6]
    if sunday_hits:
        warnings.append(f"有 {len(sunday_hits)} 個循環日落在星期日（例如 `{sunday_hits[0]}`），請確認無誤。")

    holiday_overlap = [iso for iso in sorted(norm_cycle_days) if iso in holiday_date_set]
    if holiday_overlap:
        warnings.append(f"有 {len(holiday_overlap)} 個循環日與假期重疊（例如 `{holiday_overlap[0]}`），請確認是否調課。")

    if not norm_cycle_days and not anchor_date_iso and not event_ranges and raw_mode != "weekly":
        return {
            "ok": False,
            "error": "這份校曆 JSON 既沒有 `cycle_days`／`anchor_date`，也沒有假期或活動資料。",
            "mismatches": [],
            "warnings": [],
        }

    effective_mode = (
        "odd_even"
        if raw_mode == "odd_even"
        else ("weekly" if raw_mode == "weekly" else "snapshot")
    )
    offline_cfg: dict[str, Any] = {}
    if anchor_date_iso or holidays or exams or compressed or raw_mode in ("odd_even", "weekly"):
        offline_cfg = {
            "calendar_mode": "odd_even" if raw_mode == "odd_even" else ("weekly" if raw_mode == "weekly" else "offline"),
            "cycle_length": cycle_len,
            "anchor_date": anchor_date_iso,
            "anchor_day": anchor_day_int,
            "anchor_week": anchor_week,
            "use_hk_holidays": bool(data.get("use_hk_holidays", True)),
            "school_weekdays": [0, 1, 2, 3, 4],
            "holidays": holidays,
            "exams": exams,
            "compressed": compressed,
        }

    raw_source_url = str(data.get("source_url") or default_source_url or "").strip()[:300]
    source_url = ""
    if raw_source_url:
        cand_url = raw_source_url
        if "://" not in cand_url and re.match(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/.*)?$", cand_url):
            cand_url = "https://" + cand_url
        parsed_src = urllib.parse.urlsplit(cand_url)
        if parsed_src.scheme.lower() in ("https", "http") and parsed_src.netloc and "." in (parsed_src.hostname or ""):
            source_url = cand_url
    draft = {
        "school_name": school_name,
        "academic_year": academic_year,
        "source_url": source_url,
        "source_sha256": "",
        "calendar_mode": effective_mode,
        "cycle_length": cycle_len,
        "calendar_payload": {
            "cycle_days": norm_cycle_days,
            "event_ranges": event_ranges,
            "offline_config": offline_cfg,
        },
        "summary": {
            "cycle_days": len(norm_cycle_days),
            "holidays": len(holidays),
            "exams": len(exams),
            "compressed": len(compressed),
            "events": len(special_events),
        },
    }
    return {
        "ok": True,
        "error": "",
        "mismatches": [],
        "warnings": warnings,
        "checked_weekdays": checked_weekdays,
        "draft": draft,
    }
