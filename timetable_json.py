"""Validate personal and class timetable JSON and reconstruct editable templates."""

from __future__ import annotations

import json
import re
from typing import Any

from hk_holidays import merge_subject_metadata
from i18n import normalize_lang, to_zh_hans
from json_import import load_import_json
from timetable_bells import (
    _import_bell_schedule, _infer_grid_bell, _normalize_periods_dict, _split_time_range_minutes,
    build_bell_schedule_from_periods, guard_partial_regular_bell, normalize_day_afternoons, normalize_time_range,
)
from timetable_electives import _import_electives
from timetable_keys import _parse_json_int_field, _parse_timetable_day_key


AI_CONVERSION_PROMPT = """請幫我把這張香港中／小學課表圖片／PDF 轉換成嚴格的純 JSON 格式，只輸出單行緊湊 JSON（不要多餘解釋文字、縮進空格或換行，確保總字數小於 3800 字）。
規則：
1. 若這是個人課表或小學固定星期一至五課表，填在 `cycle_days`（循環周鍵為 "1","2"...；小學固定星期一至五請用 "1"=週一 至 "5"=週五）；若含選修分組，把選項填進 `elective_groups`，每日節次填進 `grid`。
2. 若某節選修課在特定日子使用「特例課室」（例如平時在實驗室，但 Day 1 第 1 節改在普通課室），請在該節加上 `room_override`: `{"CHEM":"R302"}`。
3. 雙老師或分班課室請保留斜線格式，例如 `"teacher":"T02/T09","room":"R301/R501"`。
4. 務必壓縮成單行輸出（不要縮進與換行），避免超過 Discord 彈窗 4000 字上限！
5. 若課表有寫每節時間，請一併填入 `bell`（如 `"bell":{"regular":{"1":"08:30-09:15",...}}`；若有壓縮／半日時間表可加 `"compressed":{...}`）。

請嚴格套用以下單行緊湊 JSON 結構：
```json
{"class_name":"4A","homeroom":"R301","cycle_length":6,"bell":{"regular":{"1":"08:30-09:15","2":"09:30-10:15","3":"10:20-11:05"}},"elective_groups":{"Elective 1":[{"subject":"CHEM","teacher":"T05","room":"C.LAB"},{"subject":"PHY","teacher":"T08","room":"P.LAB"}]},"grid":{"1":[{"period":1,"subject":"Elective 1","room_override":{"CHEM":"R302"}},{"period":2,"subject":"ENG","teacher":"T02","room":"R301"},{"period":3,"subject":"PE","teacher":"T10","room":"GYM"}]}}
```"""

AI_CONVERSION_PROMPT_EN = """Please convert this Hong Kong Primary/Secondary school timetable image/PDF into strict single-line compact JSON (no extra commentary, no indentation or newlines, under 3800 chars).
Rules:
1. For a personal or Primary fixed Mon–Fri timetable, put lessons in `cycle_days` (use "1".."5" for Mon–Fri, or "1".."N" for Cycle Days). For class timetables with elective splits, list options under `elective_groups` and slots under `grid`.
2. If an elective uses a special room on a specific period, add `"room_override":{"CHEM":"R302"}`.
3. Keep slash notation for split teachers/rooms, e.g. `"teacher":"T02/T09","room":"R301/R501"`.
4. Output strictly as ONE compact line (no pretty-printing) so it fits Discord's 4000-char modal limit.
5. If period times are shown, include `"bell":{"regular":{"1":"08:30-09:15",...}}` (and `"compressed":{...}` if shown).

Follow this exact single-line JSON schema:
```json
{"class_name":"P4A","homeroom":"R301","cycle_length":5,"bell":{"regular":{"1":"08:20-08:55","2":"08:55-09:30"}},"cycle_days":{"1":[{"period":1,"subject":"CHIN","teacher":"T01","room":"R301"},{"period":2,"subject":"GS","teacher":"T04","room":"R301"},{"period":3,"subject":"PE","teacher":"T10","room":"GYM"}]}}
```"""


def get_ai_conversion_prompt(lang: str = "zh-Hant") -> str:
    norm = normalize_lang(lang)
    if norm == "en":
        return AI_CONVERSION_PROMPT_EN
    if norm == "zh-Hans":
        return to_zh_hans(AI_CONVERSION_PROMPT)
    return AI_CONVERSION_PROMPT


def _strip_code_fences(raw_text: str) -> str:
    s = (raw_text or "").strip().lstrip("\ufeff").strip()
    if s.startswith(("{", "[")):
        try:
            json.loads(s)
            return s
        except Exception:
            pass
    m_block = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, flags=re.I | re.S)
    if m_block:
        return m_block.group(1).strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I | re.S).strip()
    return s


_Grid = dict[str, list[dict[str, Any]]]


def _check_document(data: dict[str, Any]) -> dict[str, Any] | None:
    cand_lessons = data.get("grid") if isinstance(data.get("grid"), dict) else data.get("cycle_days")
    has_timetable_lessons = isinstance(cand_lessons, dict) and any(
        isinstance(v, list) and any(isinstance(it, dict) and it.get("subject") for it in v)
        for v in cand_lessons.values()
    )
    looks_like_calendar_json = bool(
        not has_timetable_lessons
        and data.get("school_name")
        and "grid" not in data
        and (
            isinstance(data.get("holidays"), list)
            or data.get("academic_year")
            or isinstance(data.get("weekday_checks"), list)
            or (
                isinstance(data.get("cycle_days"), dict)
                and any(re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(k)) for k in data["cycle_days"].keys())
            )
        )
    )
    if looks_like_calendar_json:
        return {
            "calendar_file": True,
            "ok": False,
            "error": (
                "你貼上的看起來是「學校校曆 JSON」（含 `school_name` / `holidays`），不是「班別課表 JSON」喔！\n"
                "👉 請改去 **「📅 校曆設定」→「🏫 校曆庫」→「📥 貼校曆 JSON」** 貼上這份資料。"
            ),
            "template": {},
        }

    if "grid" in data and isinstance(data["grid"], dict) and not data["grid"]:
        return {
            "ok": False,
            "error": "JSON 中的 `grid` 欄位是空的，請提供至少一個上課日的課堂資料。",
            "template": {},
        }

    raw_days = data.get("grid") if isinstance(data.get("grid"), dict) else data.get("cycle_days")
    if not isinstance(raw_days, dict) or not raw_days:
        return {
            "ok": False,
            "error": "JSON 缺少有效的 `grid` 或 `cycle_days` 課表欄位（格式需為 `{\"1\": [...]}`）。",
            "template": {},
        }

    return None


def _read_grid(
    raw_days: dict[str, Any], strict_periods: bool, warnings: list[str],
) -> tuple[_Grid, dict[str, Any] | None]:
    normalized_grid: dict[str, list[dict[str, Any]]] = {}
    seen_day_keys: dict[str, str] = {}
    for k, lessons in raw_days.items():
        day_num = _parse_timetable_day_key(str(k))
        if day_num is None or not isinstance(lessons, list):
            return {}, {
                "ok": False,
                "error": f"循環日 `{k}` 的格式不正確，鍵名需為數字、`Day 1`、`週一` / `Mon` 或 `Week A Mon` 且值為陣列。",
                "template": {},
            }
        if not (1 <= day_num <= 14):
            return {}, {"ok": False, "error": f"循環日 `{k}` 超出範圍（需介於 1 到 14）。", "template": {}}
        dk = str(day_num)
        if dk in seen_day_keys:
            return {}, {
                "ok": False,
                "error": f"循環日鍵名重複：`{seen_day_keys[dk]}` 與 `{k}` 均對應到 Day {day_num}。",
                "template": {},
            }
        seen_day_keys[dk] = str(k)
        day_by_period: dict[int, dict[str, Any]] = {}
        for idx, item in enumerate(lessons):
            if not isinstance(item, dict) or not isinstance(item.get("subject"), str) or not item["subject"].strip():
                return {}, {"ok": False, "error": f"Day {day_num} 第 {idx + 1} 項缺少有效的 `subject` 字串欄位。", "template": {}}
            raw_period = item.get("period")
            if raw_period is None or (isinstance(raw_period, str) and not raw_period.strip()):
                period = max(day_by_period.keys(), default=0) + 1
            else:
                parsed_p = _parse_json_int_field(raw_period)
                if parsed_p is None:
                    return {}, {"ok": False, "error": f"Day {day_num} 存在無效的節次編號 `period`（`{raw_period}`）。", "template": {}}
                period = parsed_p
            if not (1 <= period <= 16):
                return {}, {"ok": False, "error": f"Day {day_num} 的節次編號 `{period}` 超出合理範圍（需介於 1 到 16）。", "template": {}}
            if period in day_by_period:
                conflict = f"Day {day_num} 第 {period} 節重複，請檢查課堂編號。"
                if strict_periods:
                    return {}, {"ok": False, "error": conflict, "duplicate_period": (day_num, period), "template": {}}
                warnings.append(conflict)
            overrides: dict[str, str] = {}
            raw_overrides = item.get("room_override")
            if raw_overrides is not None:
                if not isinstance(raw_overrides, dict):
                    return {}, {"ok": False, "error": "`room_override` 必須為物件。", "template": {}}
                for subject, room in raw_overrides.items():
                    key = subject.strip().upper()
                    if not key or key in overrides:
                        return {}, {"ok": False, "error": f"Day {day_num} 第 {period} 節的特例課室科目空白或重複。", "template": {}}
                    if room is not None:
                        overrides[key] = str(room).strip().upper()
            day_by_period[period] = {
                "period": period,
                "time": str(item.get("time") or ""),
                "subject": item["subject"].strip(),
                "teacher": str(item.get("teacher") or "").strip(),
                "room": str(item.get("room") or "").strip(),
                "note": str(item.get("note") or "").strip(),
                "room_override": overrides,
            }
        normalized_grid[dk] = [day_by_period[p] for p in sorted(day_by_period.keys())]
        normalize_day_afternoons(normalized_grid[dk])

    total_lessons = sum(len(items) for items in normalized_grid.values())
    if total_lessons == 0:
        return {}, {"ok": False, "error": "課表 JSON 未包含任何有效課堂（總節數為 0）。", "template": {}}
    return normalized_grid, None


def _resolve_bells(
    data: dict[str, Any], normalized_grid: _Grid, strict_periods: bool, warnings: list[str],
) -> tuple[dict[str, Any], bool, bool]:
    max_p = max((it["period"] for items in normalized_grid.values() for it in items), default=7)
    preset_key = "hk_9p" if max_p >= 9 else ("hk_8p" if max_p == 8 else "hk_7p")

    bell: dict[str, Any] | None = None
    bell_from_source = False
    clear_compressed = False

    raw_bell = data.get("bell")
    if isinstance(raw_bell, dict) and raw_bell:
        if isinstance(raw_bell.get("regular"), dict):
            reg_raw = raw_bell.get("regular") or {}
            cmp_raw = raw_bell.get("compressed") if isinstance(raw_bell.get("compressed"), dict) else None
        else:
            reg_raw = raw_bell
            cmp_raw = None
        norm_reg_bell = _normalize_periods_dict(reg_raw, strict=strict_periods)
        if cmp_raw is not None:
            _normalize_periods_dict(cmp_raw, strict=strict_periods)
        if norm_reg_bell:
            built_bell = build_bell_schedule_from_periods(reg_raw, cmp_raw)
            if (built_bell.get("regular") or {}).get("periods"):
                bell = built_bell
                bell_from_source = True
                clear_compressed = cmp_raw == {}

    source_regular: dict[str, Any] = {}
    if bell is None and isinstance(data.get("bell_schedule"), dict):
        if strict_periods:
            raw_bs = data["bell_schedule"]
            if isinstance(raw_bs.get("regular"), dict) and isinstance(raw_bs["regular"].get("periods"), dict):
                _normalize_periods_dict(raw_bs["regular"]["periods"], strict=True)
            if isinstance(raw_bs.get("compressed"), dict) and isinstance(raw_bs["compressed"].get("periods"), dict):
                _normalize_periods_dict(raw_bs["compressed"]["periods"], strict=True)
        bell = _import_bell_schedule(data["bell_schedule"])
        bell_from_source = bool(bell)
        if bell:
            source_regular = data["bell_schedule"]["regular"]
            clear_compressed = data["bell_schedule"].get("compressed") == {}

    if bell is not None:
        if guard_partial_regular_bell(bell["regular"], max_p, source=source_regular):
            warnings.append("JSON 鐘點未涵蓋末節，已參考預設放學時間，請核對。")
    else:
        inferred_reg: dict[str, str] = {}
        conflicting_inf: set[str] = set()
        for items in normalized_grid.values():
            for it in items:
                norm_t = normalize_time_range(str(it.get("time") or ""))
                if norm_t and _split_time_range_minutes(norm_t) is not None:
                    pk = str(it["period"])
                    if pk in inferred_reg and inferred_reg[pk] != norm_t:
                        conflicting_inf.add(pk)
                    elif pk not in conflicting_inf:
                        inferred_reg[pk] = norm_t
        for pk in conflicting_inf:
            inferred_reg.pop(pk, None)
        bell, bell_from_source = _infer_grid_bell(inferred_reg, conflicting_inf, max_p, preset_key, normalized_grid)
        if (inferred_reg or conflicting_inf) and not bell_from_source:
            warnings.append("JSON 課表僅包含部分節次時間（未涵蓋末節），已保留預設放學時間。")
    return bell, bell_from_source, clear_compressed


def parse_ai_json_timetable(raw_text: str, *, strict_periods: bool = False) -> dict[str, Any]:
    """
    Track B entry point: parse and strictly validate JSON produced by any free AI
    (or edited manually from examples/timetable.example.json).
    Supports both resolved personal 'cycle_days' and class templates ('grid' + 'elective_groups').
    Legacy cycle_days readers can still deduplicate periods. All interactive
    imports use strict_periods so a conflict cannot overwrite a student's work.
    """
    cleaned = _strip_code_fences(raw_text)
    if not cleaned:
        return {"ok": False, "error": "貼上的 JSON 內容是空的。", "template": {}}

    try:
        data = load_import_json(cleaned)
    except json.JSONDecodeError as err:
        return {
            "ok": False,
            "error_position": (err.lineno, err.colno),
            "error": f"JSON 格式有誤（第 {err.lineno} 行第 {err.colno} 字）：{err.msg}。請確認沒有漏掉括號或逗號。",
            "template": {},
        }

    except ValueError as err:
        return {"ok": False, "error": str(err), "template": {}}

    if not isinstance(data, dict):
        return {"ok": False, "error": "JSON 最外層必須是一個物件 `{...}`。", "template": {}}

    error = _check_document(data)
    if error is not None:
        return error
    warnings: list[str] = []
    raw_days = data["grid"] if isinstance(data.get("grid"), dict) else data["cycle_days"]
    normalized_grid, error = _read_grid(raw_days, strict_periods or "grid" in data, warnings)
    if error is not None:
        return error
    try:
        normalized_groups, selected = _import_electives(data)
        bell, bell_from_source, clear_compressed = _resolve_bells(data, normalized_grid, strict_periods, warnings)
    except ValueError as err:
        return {"ok": False, "error": str(err), "template": {}}

    student = data["student"] if isinstance(data.get("student"), dict) else {}
    class_name = str(data.get("class_name") or student.get("class_name") or "").strip()
    homeroom = str(data.get("homeroom") or student.get("homeroom") or "").strip()
    max_day = max((int(k) for k in normalized_grid.keys()), default=6)
    if "cycle_length" in data and data["cycle_length"] is not None:
        raw_cl = data["cycle_length"]
        parsed_cl = _parse_json_int_field(raw_cl) if not isinstance(raw_cl, str) or raw_cl.strip() else None
        if parsed_cl is None:
            return {"ok": False, "error": "`cycle_length` 欄位必須為整數（例如 6 或 7）。", "template": {}}
        cycle_len = parsed_cl
    else:
        cycle_len = max_day
    if not (1 <= cycle_len <= 14):
        return {"ok": False, "error": f"`cycle_length` 超出合理範圍（需介於 1 到 14）。", "template": {}}
    if cycle_len < max_day:
        return {
            "ok": False,
            "error": f"`cycle_length`（{cycle_len}）不可小於課表中出現的最大日數（Day {max_day}）。",
            "template": {},
        }

    raw_tips = data.get("day_tips")
    normalized_tips: dict[str, str] = {}
    if isinstance(raw_tips, dict):
        for tk, tv in raw_tips.items():
            tip_s = str(tv or "").strip()
            if not tip_s:
                continue
            d_num = _parse_timetable_day_key(str(tk))
            if d_num is not None and 1 <= d_num <= 14:
                if str(d_num) in normalized_tips:
                    return {"ok": False, "error": f"Day {d_num} 的 `day_tips` 重複。", "template": {}}
                normalized_tips[str(d_num)] = tip_s

    template = {
        "class_name": class_name,
        "homeroom": homeroom,
        "electives_summary": str(student.get("electives_summary") or data.get("electives_summary") or ""),
        "cycle_length": cycle_len,
        "bell_schedule": bell,
        "bell_from_source": bell_from_source,
        "subjects": merge_subject_metadata(data.get("subjects")),
        "elective_groups": normalized_groups,
        "grid": normalized_grid,
        "day_tips": normalized_tips,
        "source_track": "ai_json",
    }
    if clear_compressed:
        # A backup can explicitly turn compression off. A missing block in
        # an ordinary import should still preserve the user's existing bells.
        template["clear_compressed"] = True
    if selected:
        template["selected_electives"] = selected
        if data.get("electives_pending") is True:
            template["electives_pending"] = True
    edits = data.get("personal_lesson_edits")
    if isinstance(edits, dict) and normalized_groups:
        template["personal_lesson_edits"] = {
            key: {field: item[field] for field in ("option", "teacher", "room", "inherit") if field in item}
            for key, item in edits.items()
            if re.fullmatch(r"(?:[1-9]|1[0-4]):(?:[1-9]|1[0-6])", key) and isinstance(item, dict)
            and all(isinstance(item.get(field), str) for field in ("option", "teacher", "room"))
            and ("inherit" not in item or item["inherit"] in ("teacher", "room"))
        }
    return {"ok": True, "error": "", "template": template, "warnings": warnings,
            "personal_backup": "day_tips" in data and "electives_summary" in data}
