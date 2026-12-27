#!/usr/bin/env python3
"""
timetable_parser.py
Dual-track, zero-AI-cost timetable import engine for Hong Kong secondary schools:
- Track A: Local pdfplumber PDF table & elective legend parser handling glued times,
  split multi-row cells, Break/Recess/Lunch rows, dual-teacher/dual-room split classes,
  and per-period special room overrides (e.g. Elective 1 -> CHEM: R302 vs C.LAB).
- Track B: Copy-ready free-AI conversion prompt + strict JSON validator/normalizer
  so any school format (eClass/aSc/WebSAMS/Excel/photo) imports with 100% accuracy
  at zero AI server cost.
"""

from __future__ import annotations

import gc
import io
import json
import re
from copy import deepcopy
from collections.abc import Mapping
from typing import Any

from cycle_labels import ROMAN_DAY_MAP, ROMAN_PATTERN, ZH_DAY_MAP
from hk_holidays import (
    DEFAULT_SUBJECTS,
    build_auto_day_reminders,
    get_default_bell_schedule,
    merge_subject_metadata,
)
from i18n import normalize_lang, to_zh_hans
from json_import import load_import_json

MAX_PDF_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_PDF_PAGES = 3

BREAK_BANNER_RE = re.compile(
    r"\b(?:break|recess|lunch|morning\s*assembly)\b|小息|午膳|午飯|午饭|早會|早会",
    re.I,
)
NON_LESSON_RE = re.compile(
    r"\b(?:break|recess|lunch|morning\s*assembly|assembly|form\s*period)\b|小息|午膳|午飯|午饭|早會|早会",
    re.I,
)
DAY_HEADER_RE = re.compile(r"\b(?:Day|Cycle\s*Day|D)\s*([1-9]\d?)\b", re.I)
DAY_ZH_HEADER_RE = re.compile(r"(?:第\s*([1-9]\d?|十[一二三四]|[一二三四五六七八九十])\s*[日天]|循[環环][日周週]\s*([1-9]\d?|十[一二三四]|[一二三四五六七八九十]))")
DAY_ROMAN_HEADER_RE = re.compile(rf"\b(?:Day|Cycle\s*Day)\s*({ROMAN_PATTERN})\b", re.I)
DAY_ALPHA_HEADER_RE = re.compile(r"\b(?:Day|Cycle\s*Day)\s*([A-H])\b", re.I)
WEEKDAY_HEADER_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"(?:\bMon(?:day)?\b|[週周]一|星期一)", re.I), 1),
    (re.compile(r"(?:\bTue(?:s|sday)?\b|[週周]二|星期二)", re.I), 2),
    (re.compile(r"(?:\bWed(?:nesday)?\b|[週周]三|星期三)", re.I), 3),
    (re.compile(r"(?:\bThu(?:r|rs|rsday)?\b|[週周]四|星期四)", re.I), 4),
    (re.compile(r"(?:\bFri(?:day)?\b|[週周]五|星期五)", re.I), 5),
]


def _extract_header_day_num(cell_text: str) -> int | None:
    """Parse cycle day number from 'Day 1', 'D1', '第1日', '第一日', '循環日3', 'Day IV', or 'Day A..H'."""
    s = (cell_text or "").strip()
    if not s:
        return None
    m_d = DAY_HEADER_RE.search(s)
    if m_d:
        d_num = int(m_d.group(1))
        if 1 <= d_num <= 14:
            return d_num
    m_zh = DAY_ZH_HEADER_RE.search(s)
    if m_zh:
        tok = m_zh.group(1) or m_zh.group(2) or ""
        if tok.isdigit():
            d_num = int(tok)
            if 1 <= d_num <= 14:
                return d_num
        elif tok in ZH_DAY_MAP:
            return ZH_DAY_MAP[tok]
    m_rom = DAY_ROMAN_HEADER_RE.search(s)
    if m_rom:
        return ROMAN_DAY_MAP.get(m_rom.group(1).upper())
    m_alp = DAY_ALPHA_HEADER_RE.search(s)
    if m_alp:
        return ord(m_alp.group(1).upper()) - ord("A") + 1
    return None


def _extract_header_weekday_num(cell_text: str) -> int | None:
    s = (cell_text or "").strip()
    if not s:
        return None
    for pat, wd_num in WEEKDAY_HEADER_PATTERNS:
        if pat.search(s):
            return wd_num
    return None


def _extract_merged_week_hints(above_row: list[str | None] | None, width: int) -> dict[int, str]:
    """Propagate merged banner headers like 'Week B | None | None | Week A' across columns."""
    hints: dict[int, str] = {}
    if not above_row:
        return hints
    cur_wk = ""
    for col_idx in range(width):
        cell = str(above_row[col_idx] or "").strip() if col_idx < len(above_row) else ""
        if cell:
            if re.search(r"(?:week|wk)\s*B\b|[雙双B][週周]|\beven\b", cell, re.I):
                cur_wk = "B"
            elif re.search(r"(?:week|wk)\s*A\b|[單单A][週周]|\bodd\b", cell, re.I):
                cur_wk = "A"
            else:
                cur_wk = ""
        if cur_wk:
            hints[col_idx] = cur_wk
    return hints


def _detect_row_day_map(
    row: list[str | None],
    *,
    min_days: int = 3,
    above_row: list[str | None] | None = None,
) -> dict[int, int]:
    """Return {col_idx: day_num} if a header row contains enough cycle days or weekdays (supports 10-col Week A/B)."""
    row_days: dict[int, int] = {}
    for col_idx, cell in enumerate(row):
        if not cell:
            continue
        d_num = _extract_header_day_num(str(cell))
        if d_num is not None:
            row_days[col_idx] = d_num
    if len(row_days) >= min_days:
        return row_days
    week_hints = _extract_merged_week_hints(above_row, len(row))
    row_wd: dict[int, int] = {}
    seen_wd: set[int] = set()
    for col_idx, cell in enumerate(row):
        if not cell:
            continue
        s = str(cell)
        wd_num = _extract_header_weekday_num(s)
        if wd_num is not None:
            is_explicit_b = bool(re.search(r"(?:week|wk)\s*B\b|[雙双B][週周]|\beven\b", s, re.I))
            is_explicit_a = bool(re.search(r"(?:week|wk)\s*A\b|[單单A][週周]|\bodd\b", s, re.I))
            hint = week_hints.get(col_idx, "")
            if is_explicit_b or (not is_explicit_a and hint == "B"):
                row_wd[col_idx] = wd_num + 5
            elif is_explicit_a or hint == "A":
                row_wd[col_idx] = wd_num
            elif wd_num in seen_wd and (wd_num + 5) not in row_wd.values():
                row_wd[col_idx] = wd_num + 5
            else:
                row_wd[col_idx] = wd_num
                seen_wd.add(wd_num)
    return row_wd if len(row_wd) >= min_days else {}


def _maybe_transpose_day_rows_table(
    tbl: list[list[str | None]],
    *,
    min_days: int = 3,
) -> list[list[str | None]] | None:
    """
    Detect landscape/transposed HK timetables where Days (Day 1..N or Mon..Fri) run down
    the left column and Periods run across the top row; return a transposed copy if detected.
    """
    min_rows = 4 if min_days >= 3 else (min_days + 1)
    if not tbl or len(tbl) < min_rows:
        return None
    max_cols = max((len(r) for r in tbl if r), default=0)
    if max_cols < 3:
        return None
    for probe_col in (0, 1):
        col_vals = [r[probe_col] if probe_col < len(r) else None for r in tbl]
        day_rows = _detect_row_day_map(col_vals, min_days=min_days)
        if len(day_rows) >= min_days:
            padded = [list(r) + [None] * (max_cols - len(r)) for r in tbl]
            return [[padded[r_idx][c_idx] for r_idx in range(len(padded))] for c_idx in range(max_cols)]
    return None

KNOWN_TEACHER_SKIP = frozenset({"ROOM", "RM", "VENUE", "TEACHER", "DAY", "PERIOD", "TIME", "ELECTIVE", "CLASS", "BREAK", "LUNCH"})
_ROOM_ATOM = (
    r"(?:[A-Z]{0,3}\d{3,4}[A-Z]?|[A-Z]{1,3}-\d{2,4}[A-Z]?|[GR]\d{2}[A-Z]?|"
    r"[A-Z]\.?LAB|LAB\d*|COMP\d*|MMLC\d*|PLGR|GYM|HALL|ART|MUS|LIB)"
)
COMMON_ROOM_RE = re.compile(rf"^{_ROOM_ATOM}(?:/{_ROOM_ATOM})*$", re.I)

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


def _normalize_group_key(name: str) -> str:
    s = re.sub(r"[\s_\-]+", "", (name or "").strip().lower())
    zh_map = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5"}
    for k, v in zh_map.items():
        s = s.replace(k, v)
    m = re.fullmatch(r"(?:elective|elec|block|opt|x|e|選修組|选修组|選修科|选修科|選修|选修)(\d+)", s)
    if m:
        return f"elective{m.group(1)}"
    return s


def _canonical_group_label(raw: str) -> str:
    norm = _normalize_group_key(raw)
    m = re.fullmatch(r"elective(\d+)", norm)
    if m:
        return f"Elective {m.group(1)}"
    return raw.strip() or "Elective 1"


_FULLWIDTH_TRANS = str.maketrans("０１２３４５６７８９：–—～〜－−", "0123456789:--~~--")


def _normalize_time_token_to_hm(tok: str, mer: str = "") -> tuple[int, int] | None:
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", (tok or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= mm <= 59):
        return None
    mer_low = (mer or "").strip().lower().rstrip(".")
    if mer_low in ("pm", "p.m", "下午"):
        if not (1 <= hh <= 12):
            return None
        if hh != 12:
            hh += 12
    elif mer_low in ("am", "a.m", "上午"):
        if not (1 <= hh <= 12):
            return None
        if hh == 12:
            hh = 0
    if not (0 <= hh <= 23):
        return None
    return hh, mm


def normalize_time_range(raw: str) -> str:
    """Normalize glued, full-width, dot-separated, AM/PM, or multi-line time strings."""
    s = re.sub(r"\s+", " ", (raw or "").translate(_FULLWIDTH_TRANS)).strip()
    if not s:
        return ""
    # Strip room identifiers like 'Room 1.02' or 'Rm. 2.04' so dots aren't misread as times
    s = re.sub(r"\b(?:Room|Rm\.?|Hall)\s*\d+[.:]\d+[A-Z]?\b", " ", s, flags=re.I)
    m_glued = re.search(
        r"(上午|下午)?\s*(\d{1,2}[:.]\d{2})\s*(a\.?m\.?|p\.?m\.?)?\s*(?:[-~至到]|to)?\s*(上午|下午)?\s*(\d{1,2}[:.]\d{2})(?!\d)\s*(a\.?m\.?|p\.?m\.?)?",
        s,
        re.I,
    )
    if not m_glued:
        return ""
    mer1 = m_glued.group(1) or m_glued.group(3) or ""
    mer2 = m_glued.group(4) or m_glued.group(6) or ""
    hm1 = _normalize_time_token_to_hm(m_glued.group(2), mer1)
    hm2 = _normalize_time_token_to_hm(m_glued.group(5), mer2)
    if hm1 is None or hm2 is None:
        return ""
    h1, m1 = hm1
    h2, m2 = hm2
    mer1_low = mer1.strip().lower().rstrip(".")
    mer2_low = mer2.strip().lower().rstrip(".")
    if not mer1_low and mer2_low in ("am", "a.m", "上午") and h1 == 12:
        h1 = 0
    # Propagate afternoon meridiem across ranges like '下午1:40-2:25' / '1:40 PM - 2:25' / '7:00-7:45 PM'
    if mer1_low in ("pm", "p.m", "下午") and not mer2_low and 1 <= h2 <= 11 and (h2 + 12) * 60 + m2 > h1 * 60 + m1:
        h2 += 12
    elif not mer2_low and h1 == 12 and 1 <= h2 <= 6:
        h2 += 12
    if not mer1_low and mer2_low in ("pm", "p.m", "下午") and 1 <= h1 <= 11 and (h1 + 12) * 60 + m1 < h2 * 60 + m2:
        h1 += 12
    if h1 * 60 + m1 >= h2 * 60 + m2:
        return ""
    return f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}"


def _parse_hm_minutes(hm: str) -> int | None:
    m = re.fullmatch(r"(\d{2}):(\d{2})", (hm or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh * 60 + mm


def _split_time_range_minutes(rng: str) -> tuple[int, int, str, str] | None:
    norm = normalize_time_range(rng)
    if not norm or "-" not in norm:
        return None
    start_s, end_s = norm.split("-", 1)
    start_m = _parse_hm_minutes(start_s)
    end_m = _parse_hm_minutes(end_s)
    if start_m is None or end_m is None or start_m >= end_m:
        return None
    return start_m, end_m, start_s, end_s


def parse_bell_periods_text(raw_text: str, *, lang: str = "zh-Hant") -> dict[str, str]:
    """
    Parse user-entered bell period lines/items into normalized {'1': '08:30-09:15', ...}.
    Supports newline, comma, or semicolon delimiters and optional leading 'P1' / '1:' prefixes.
    Only accepts explicit period numbers positioned BEFORE the time range so trailing notes
    like '08:30-09:15 (10 min break)' are never misread as Period 10.
    """
    from i18n import tr as _tr

    cleaned = (raw_text or "").replace("，", "\n").replace(",", "\n").replace("；", "\n").replace(";", "\n")
    periods: dict[str, str] = {}
    next_p = 1
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        norm_line = line.translate(_FULLWIDTH_TRANS)
        # A glued separator in "P3:09:30" is part of the prefix, not "3:09".
        norm_line = re.sub(r"^((?:P|Period)?\s*\d{1,2}):(?=\d{1,2}[:.]\d{2})", r"\1 ", norm_line, flags=re.I)
        p_num: int | None = None
        tm = ""
        m_glued = re.match(r"^\s*P?(\d{1,2})(\d{2}:\d{2}.*)$", norm_line, re.I)
        if m_glued and int(m_glued.group(2)[:2]) <= 23:
            cand_p = int(m_glued.group(1))
            if not (1 <= cand_p <= 16):
                raise ValueError(
                    _tr(
                        lang,
                        f"節次編號「{cand_p}」超出合理範圍（最多支援 16 節）。",
                        f"Period number `{cand_p}` is out of range (supports 1–16).",
                    )
                )
            p_num = cand_p
            tm = normalize_time_range(m_glued.group(2))
        if not tm:
            m_first_t = re.search(r"\d{1,2}[:.]\d{2}", norm_line)
            prefix = norm_line[:m_first_t.start()].strip() if m_first_t else norm_line
            if NON_LESSON_RE.search(prefix):
                raise ValueError(
                    _tr(
                        lang,
                        f"無法辨識時段「{line}」，請用 `08:30-09:15` 格式且確保結束時間晚於開始時間。",
                        f"Could not parse period time `{line}`. Use `08:30-09:15` with end time after start time.",
                    )
                )
            tm = normalize_time_range(norm_line)
            if prefix:
                m_pref = re.fullmatch(
                    r"\(?(?:P|Period|第)?\s*(\d{1,2})\s*[節节]?\s*(?:[:：.、)\]-])?\s*(?:上午|下午|AM|PM)?\s*\(?",
                    prefix,
                    re.I,
                )
                if m_pref:
                    cand_p = int(m_pref.group(1))
                    if not (1 <= cand_p <= 16):
                        raise ValueError(
                            _tr(
                                lang,
                                f"節次編號「{cand_p}」超出合理範圍（最多支援 16 節）。",
                                f"Period number `{cand_p}` is out of range (supports 1–16).",
                            )
                        )
                    p_num = cand_p

        if not tm or _split_time_range_minutes(tm) is None:
            raise ValueError(
                _tr(
                    lang,
                    f"無法辨識時段「{line}」，請用 `08:30-09:15` 格式且確保結束時間晚於開始時間。",
                    f"Could not parse period time `{line}`. Use `08:30-09:15` with end time after start time.",
                )
            )
        assigned_p = p_num if p_num is not None else next_p
        if not (1 <= assigned_p <= 16):
            raise ValueError(
                _tr(
                    lang,
                    f"節次編號「{assigned_p}」超出合理範圍（最多支援 16 節）。",
                    f"Period number `{assigned_p}` is out of range (supports 1–16).",
                )
            )
        if str(assigned_p) in periods:
            raise ValueError(_tr(lang, f"第 {assigned_p} 節的鐘點重複。", f"Duplicate time for period {assigned_p}."))
        periods[str(assigned_p)] = tm
        next_p = max(next_p, assigned_p + 1)
    ordered = _infer_afternoon_rollover(_normalize_periods_dict(periods))
    for previous, current in zip(ordered, ordered[1:], strict=False):
        if current[2] < previous[3]:
            raise ValueError(_tr(
                lang, f"第 {previous[0]}、{current[0]} 節時間重疊或次序有誤。",
                f"Periods {previous[0]} and {current[0]} overlap or are out of order.",
            ))
    return {str(item[0]): f"{item[4]}-{item[5]}" for item in ordered}


def format_bell_periods_text(periods: dict[str, str] | None) -> str:
    """
    Format {'1': '08:30-09:15', ...} sorted by period as clean multi-line text for Modal editing.
    Preserves explicit 'P{n}' prefixes whenever period numbers are not strictly contiguous from 1.
    """
    if not isinstance(periods, dict):
        return ""
    items: list[tuple[int, str]] = []
    for k, v in periods.items():
        if str(k).strip().isdigit() and str(v or "").strip():
            items.append((int(str(k).strip()), str(v).strip()))
    items.sort(key=lambda x: x[0])
    if not items:
        return ""
    if all(p == idx + 1 for idx, (p, _) in enumerate(items)):
        return "\n".join(rng for _, rng in items)
    return "\n".join(f"P{p} {rng}" for p, rng in items)


def _normalize_periods_dict(
    raw_periods: Any,
    *,
    strict: bool = False,
) -> list[tuple[int, str, int, int, str, str]]:
    if not isinstance(raw_periods, dict):
        return []
    parsed: list[tuple[int, str, int, int, str, str]] = []
    seen_p: set[int] = set()
    for k, v in raw_periods.items():
        m_p = re.fullmatch(r"(?:p|period)?\s*(\d{1,2})", str(k).strip(), re.I)
        if not m_p:
            continue
        p_num = int(m_p.group(1))
        if not (1 <= p_num <= 16):
            if strict:
                raise ValueError(f"鐘點節次編號 `{k}` 超出範圍（需介於 1 到 16）。")
            continue
        parts = _split_time_range_minutes(str(v or ""))
        if parts is None:
            continue
        if p_num in seen_p:
            if strict:
                raise ValueError(f"鐘點設定中第 {p_num} 節重複（例如 `1` 與 `P1` 同時存在）。")
            continue
        seen_p.add(p_num)
        sm, em, s_str, e_str = parts
        parsed.append((p_num, f"{s_str}-{e_str}", sm, em, s_str, e_str))
    parsed.sort(key=lambda x: x[0])
    if strict:
        ordered = _infer_afternoon_rollover(parsed)
        for prev, curr in zip(ordered, ordered[1:], strict=False):
            if curr[2] < prev[3]:
                raise ValueError(f"鐘點設定中第 {prev[0]}、{curr[0]} 節時間重疊或次序有誤。")
    return parsed


def _infer_afternoon_rollover(
    items: list[tuple[int, str, int, int, str, str]],
) -> list[tuple[int, str, int, int, str, str]]:
    """Promote ambiguous 12-hour afternoon times (e.g. '1:40-2:25' after '12:05-12:50') by +12h."""
    if not items:
        return items
    adjusted: list[tuple[int, str, int, int, str, str]] = []
    seen_noon = False
    prev_em = -1
    for p_num, rng, sm, em, s_str, e_str in items:
        is_rollover = (
            (seen_noon or (prev_em >= 11 * 60 and sm < prev_em))
            and 60 <= sm <= 6 * 60 + 59
            and em <= 7 * 60 + 59
        )
        if is_rollover:
            sm += 720
            em += 720
            s_str = f"{sm // 60:02d}:{sm % 60:02d}"
            e_str = f"{em // 60:02d}:{em % 60:02d}"
            rng = f"{s_str}-{e_str}"
            seen_noon = True
        if em >= 11 * 60 + 30:
            seen_noon = True
        prev_em = em
        adjusted.append((p_num, rng, sm, em, s_str, e_str))
    return adjusted


def build_bell_schedule_from_periods(
    regular_periods: dict[str, str],
    compressed_periods: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Derive a complete school-specific bell_schedule (regular + optional compressed)
    from actual period time ranges: computes dismissal_hm, lunch break split,
    and compressed break sections dynamically without hardcoded school presets.
    """
    reg_items = _infer_afternoon_rollover(_normalize_periods_dict(regular_periods))
    if not reg_items:
        return {"regular": {}, "compressed": {}}

    reg_map = {str(p): rng for p, rng, _, _, _, _ in reg_items}
    first_p, _, _, _, first_start, _ = reg_items[0]
    last_p, _, _, last_end_m, _, last_end = reg_items[-1]
    dismissal_hm = [last_end_m // 60, last_end_m % 60]

    best_gap = -1
    split_pair: tuple[tuple[int, str, int, int, str, str], tuple[int, str, int, int, str, str]] | None = None
    for idx in range(len(reg_items) - 1):
        a = reg_items[idx]
        b = reg_items[idx + 1]
        gap = b[2] - a[3]
        # Treat >=35 min gaps in the midday window (11:00–15:00) or >=60 min breaks after 09:00 as lunch/session splits
        is_lunch_gap = (gap >= 35 and a[3] >= 11 * 60 and b[2] <= 15 * 60) or (
            gap >= 60 and a[3] >= 9 * 60 and b[2] <= 15 * 60
        )
        if is_lunch_gap and gap > best_gap:
            best_gap = gap
            split_pair = (a, b)

    if split_pair is not None:
        a, b = split_pair
        afternoon_start_period = b[0]
        morning_label = f"☀️ 上午課表（P{first_p}–P{a[0]} · {first_start}–{a[5]}）"
        afternoon_label = f"🌤️ 下午課表（P{b[0]}–P{last_p} · {b[4]}–{last_end} 放學）"
    else:
        afternoon_start_period = last_p + 1
        morning_label = f"☀️ 今日課表（P{first_p}–P{last_p} · {first_start}–{last_end} 放學）"
        afternoon_label = "🌤️ 下午課表"

    regular_block: dict[str, Any] = {
        "morning_label": morning_label,
        "afternoon_label": afternoon_label,
        "dismissal_hm": dismissal_hm,
        "afternoon_start_period": afternoon_start_period,
        "periods": reg_map,
    }

    cmp_items = _infer_afternoon_rollover(_normalize_periods_dict(compressed_periods))
    compressed_block: dict[str, Any] = {}
    if cmp_items:
        cmp_map = {str(p): rng for p, rng, _, _, _, _ in cmp_items}
        c_first_start = cmp_items[0][4]
        c_last_end_m = cmp_items[-1][3]
        c_last_end = cmp_items[-1][5]
        c_dismissal_hm = [c_last_end_m // 60, c_last_end_m % 60]

        groups: list[list[int]] = [[cmp_items[0][0]]]
        for idx in range(len(cmp_items) - 1):
            gap = cmp_items[idx + 1][2] - cmp_items[idx][3]
            if gap >= 10:
                groups.append([cmp_items[idx + 1][0]])
            else:
                groups[-1].append(cmp_items[idx + 1][0])

        sec_icons = ["☀️", "🌤️", "🕛", "🕐"]
        sec_names = ["第一段", "第二段", "第三段", "第四段"]
        sections: list[dict[str, Any]] = []
        if len(groups) == 1:
            p_list = groups[0]
            sections.append(
                {
                    "label": f"☀️ 壓縮課表（P{p_list[0]}–P{p_list[-1]} · {c_first_start}–{c_last_end} 完課）",
                    "periods": p_list,
                }
            )
        else:
            for g_idx, p_list in enumerate(groups):
                icon = sec_icons[min(g_idx, len(sec_icons) - 1)]
                name = sec_names[g_idx] if g_idx < len(sec_names) else f"第 {g_idx + 1} 段"
                p_span = f"P{p_list[0]}" if len(p_list) == 1 else f"P{p_list[0]}–P{p_list[-1]}"
                end_suffix = f" · {c_last_end} 完課" if g_idx == len(groups) - 1 else ""
                sections.append(
                    {
                        "label": f"{icon} {name}（{p_span}{end_suffix}）",
                        "periods": p_list,
                    }
                )

        compressed_block = {
            "summary_note": f"已按壓縮時間表排時（{c_first_start}–{c_last_end} 完課）",
            "dismissal_hm": c_dismissal_hm,
            "sections": sections,
            "periods": cmp_map,
        }

    return {
        "regular": regular_block,
        "compressed": compressed_block,
    }


def parse_period_and_time(cell_text: str) -> tuple[int | None, str]:
    """
    Extract (period_number, normalized_time_range) from messy period/time cells such as:
    - '1' / 'P1' / '第1節' / '第一節' / 'P3-4'
    - '1\\n08:30-09:15'
    - '108:30-09:15' (glued period 1 + 08:30)
    - '1\\n08:3009:15'
    """
_ZH_PERIOD_MAP = {**ZH_DAY_MAP, "十五": 15, "十六": 16}
_ZH_PERIOD_RE = re.compile(
    r"第\s*([零〇一二三四五六七八九十百]+)"
    r"(?:\s*[節节]?\s*[-/至到~]\s*第?\s*([零〇一二三四五六七八九十百]+))?\s*[節节]?"
)


def _parse_period_range_and_time(cell_text: str) -> tuple[int | None, int | None, str, bool]:
    """
    Internal parser returning (start_period, end_period, normalized_time, invalid_explicit_period).
    Supports 'P3:09:30-10:15', 'P3-4', '108:30-09:15', and detects out-of-range explicit periods (e.g. P17).
    """
    txt = (cell_text or "").translate(_FULLWIDTH_TRANS).strip()
    if not txt or BREAK_BANNER_RE.search(txt):
        return None, None, "", False

    # Separate colon-delimited prefix + HH:MM (e.g. 'P3:09:30-10:15' or '3:09:30-10:15')
    m_colon_p = re.match(
        r"^\s*(?:P|Period|第)\s*(\d{1,2})(?:\s*[-/]\s*(\d{1,2}))?\s*[節节]?\s*[:：]\s*(\d{1,2}[:.]\d{2}.*)$",
        txt,
        re.I | re.S,
    )
    if m_colon_p:
        p1 = int(m_colon_p.group(1))
        p2 = int(m_colon_p.group(2)) if m_colon_p.group(2) else p1
        tm = normalize_time_range(m_colon_p.group(3))
        if 1 <= p1 <= 16 and 1 <= p2 <= 16 and p2 >= p1:
            return p1, p2, tm, False
        return None, None, tm, True
    m_num_colon = re.match(
        r"^\s*(\d{1,2})\s*[:：]\s*(\d{1,2}[:.]\d{2}\s*[-~至到]\s*\d{1,2}[:.]\d{2}.*)$",
        txt,
        re.I | re.S,
    )
    if m_num_colon:
        p1 = int(m_num_colon.group(1))
        tm = normalize_time_range(m_num_colon.group(2))
        if 1 <= p1 <= 16:
            return p1, p1, tm, False
        return None, None, tm, True

    # Separate glued period digit + HH:MM (e.g. '108:30-09:15' -> '1' and '08:30-09:15')
    # Careful: '10:15' has ':' right after two digits, whereas '108:30' has 3 digits before ':'!
    m_glued_p = re.match(r"^\s*P?(\d{1,2})(\d{2}:\d{2}.*)$", txt, re.I | re.S)
    if m_glued_p and int(m_glued_p.group(2)[:2]) <= 23:
        p_num = int(m_glued_p.group(1))
        tm = normalize_time_range(m_glued_p.group(2))
        if 1 <= p_num <= 16:
            return p_num, p_num, tm, False
        return None, None, tm, True

    tm = normalize_time_range(txt)
    cleaned_no_time = re.sub(
        r"(?:上午|下午)?\s*\d{1,2}[:.]\d{2}\s*(?:a\.?m\.?|p\.?m\.?)?(?:\s*(?:[-~至到]|to)?\s*(?:上午|下午)?\s*\d{1,2}[:.]\d{2}\s*(?:a\.?m\.?|p\.?m\.?)?)?",
        " ",
        txt,
        flags=re.I,
    )
    cleaned_no_time = re.sub(r"[\(（]?\b\d+\s*(?:mins?|minutes?|分鐘|分钟)\b[\)）]?", " ", cleaned_no_time, flags=re.I)
    cleaned_no_time = re.sub(r"\b(?:Hall|Room|Rm\.?)\s*\d+[A-Z]?\b", " ", cleaned_no_time, flags=re.I)

    # Consume the entire numeral before checking limits. Periods go up to 16,
    # whereas the shared cycle-day vocabulary stops at 14.
    m_zh_p = _ZH_PERIOD_RE.search(cleaned_no_time)
    if m_zh_p:
        p1 = _ZH_PERIOD_MAP.get(m_zh_p.group(1))
        p2 = _ZH_PERIOD_MAP.get(m_zh_p.group(2) or m_zh_p.group(1))
        if p1 is None or p2 is None or p2 < p1:
            return None, None, tm, True
        return p1, p2, tm, False

    # Prefer anchored / explicitly labelled period markers (supports double-period 'P3-4' -> (3, 4))
    m_pref = re.search(
        r"(?:^|\b)(?:P|Period|第)\s*(\d{1,3})(?:\s*[-/]\s*(\d{1,3}))?\s*[節节]?(?:\b|$)",
        cleaned_no_time,
        re.I,
    )
    if m_pref:
        p1 = int(m_pref.group(1))
        p2 = int(m_pref.group(2)) if m_pref.group(2) else p1
        if 1 <= p1 <= 16 and 1 <= p2 <= 16 and p2 >= p1:
            return p1, p2, tm, False
        return None, None, tm, True

    m_plain = re.search(r"^\s*(\d{1,3})(?:\s*[-/]\s*(\d{1,3}))?\s*[節节]?\s*$", cleaned_no_time)
    if m_plain:
        p1 = int(m_plain.group(1))
        p2 = int(m_plain.group(2)) if m_plain.group(2) else p1
        if 1 <= p1 <= 16 and 1 <= p2 <= 16 and p2 >= p1:
            return p1, p2, tm, False
        return None, None, tm, True

    m_any = re.search(r"\b(\d{1,3})\b", cleaned_no_time)
    if m_any:
        p_num = int(m_any.group(1))
        if 1 <= p_num <= 16:
            return p_num, p_num, tm, False
        return None, None, tm, True

    return None, None, tm, False


def parse_period_and_time(cell_text: str) -> tuple[int | None, str]:
    p1, _, tm, _ = _parse_period_range_and_time(cell_text)
    return p1, tm


ELECTIVE_SLOT_RE = re.compile(
    r"^(?:(?:Elective|Elec|Block|Opt)\s*\d{1,2}|[XE]\s*[1-9]|(?:選修|选修)[組组科]?\s*[一二三四五1-9])$",
    re.I,
)
_LEGEND_GROUP_PREFIX = r"(?:(?:Elective|Elec|Block|Opt)\s*\d{1,2}|[XE]\s*[1-9]|(?:選修|选修)[組组科]?\s*[一二三四五1-9])"

MULTI_WORD_SUBJECT_PREFIXES: tuple[tuple[str, str], ...] = (
    ("business, accounting and financial studies", "BAFS"),
    ("business accounting and financial studies", "BAFS"),
    ("information and communication technology", "ICT"),
    ("information & communication technology", "ICT"),
    ("citizenship, economics and society", "CES"),
    ("citizenship economics and society", "CES"),
    ("citizenship and social development", "CS"),
    ("citizenship & social development", "CS"),
    ("ethics and religious studies", "ERS"),
    ("ethics & religious studies", "ERS"),
    ("design and technology", "DAT"),
    ("design & technology", "DAT"),
    ("technology and living", "T&L"),
    ("integrated humanities", "IH"),
    ("physical education", "PE"),
    ("primary humanities", "PH"),
    ("chinese literature", "CHIL"),
    ("english literature", "ELIT"),
    ("integrated science", "IS"),
    ("life-wide learning", "LWL"),
    ("life wide learning", "LWL"),
    ("computer literacy", "CL"),
    ("religious studies", "RS"),
    ("religious education", "RME"),
    ("chinese language", "CHIN"),
    ("english language", "ENG"),
    ("chinese history", "CHIS"),
    ("general studies", "GS"),
    ("primary science", "PS"),
    ("life and society", "L&S"),
    ("life & society", "L&S"),
    ("home economics", "HE"),
    ("civic education", "CIV"),
    ("moral education", "MCE"),
    ("reading period", "READ"),
    ("life education", "LP"),
    ("world history", "HIST"),
    ("class teacher", "CT"),
    ("form teacher", "CT"),
    ("english oral", "ENGO"),
    ("visual arts", "VA"),
    ("visual art", "VA"),
)

ENG_MULTIWORD_ROOM_RE = re.compile(
    r"\b(?:Covered\s+Playground|Multi-?Purpose\s+Room|Activity\s+Room|Lecture\s+Theatre|"
    r"Computer\s+Room|Comp\.?\s*Room|Art\s+Room|Music\s+Room|Science\s+Lab|Chem\.?\s*Lab|"
    r"Phys\.?\s*Lab|Bio\.?\s*Lab|Sports\s+Hall|School\s+Hall|Playground|Gymnasium|Library)\b",
    re.I,
)
ZH_SPECIAL_ROOM_RE = re.compile(
    r"[\u4e00-\u9fff]{0,2}(?:雨天操場|雨天操场|多用途室|實驗室|实验室|電腦室|电脑室|音樂室|音乐室|"
    r"視藝室|视艺室|美術室|美术室|圖書館|图书馆|體育館|体育馆|活動室|活动室|醫療室|医疗室|"
    r"演講廳|演讲厅|語言室|语言室|科學室|科学室|家政室|地理室|舞蹈室|操場|操场|禮堂|礼堂|"
    r"課室|课室|球場|球场)(?:\s*[A-Z0-9-]+)?",
    re.I,
)
ENG_TITLED_TEACHER_RE = re.compile(
    r"\b(?:Mr|Ms|Mrs|Miss|Dr)\.?\s+(?:[A-Z]\.\s*)*[A-Z][A-Za-z'’-]+",
)
ZH_TEACHER_RE = re.compile(
    r"[\u4e00-\u9fff]{1,3}(?:老師|老师|姑娘|主任|先生|小姐|Sir|Miss|Ms\.?)",
    re.I,
)


def _extract_subject_and_remainder(first_line: str) -> tuple[str, str]:
    """Recognize multi-word English subject prefixes before falling back to first-token splitting."""
    s = (first_line or "").strip()
    if not s:
        return "", ""
    low = s.lower()
    for phrase, code in MULTI_WORD_SUBJECT_PREFIXES:
        if low == phrase:
            return code, ""
        if low.startswith(phrase) and len(s) > len(phrase) and s[len(phrase)] in " \t,/|(":
            return code, s[len(phrase):].strip(" \t,|")
    m_colon = re.match(r"^([A-Z0-9&]{2,10})\s*[:：=@]\s*(.+)$", s, re.I)
    if m_colon and not m_colon.group(1).isdigit() and m_colon.group(1).upper() not in KNOWN_TEACHER_SKIP:
        return m_colon.group(1).upper(), m_colon.group(2).strip()
    parts = s.split(None, 1)
    subj = parts[0].upper()
    rem = parts[1].strip() if len(parts) > 1 else ""
    return subj, rem


def _extract_teacher_room_from_segment(
    seg: str,
    *,
    teacher: str,
    room: str,
    collect_notes: bool = False,
) -> tuple[str, str, list[str]]:
    """Extract English/Chinese titled teachers and special rooms, plus standard code tokens."""
    working = (seg or "").strip()
    notes: list[str] = []
    if not working:
        return teacher, room, notes

    if not room:
        m_er = ENG_MULTIWORD_ROOM_RE.search(working)
        if m_er:
            room = re.sub(r"\s+", " ", m_er.group(0)).strip()
            working = (working[:m_er.start()] + " " + working[m_er.end():]).strip()

    if not room:
        m_zr = ZH_SPECIAL_ROOM_RE.search(working)
        if m_zr:
            room = m_zr.group(0).strip()
            working = (working[:m_zr.start()] + " " + working[m_zr.end():]).strip()

    if not teacher:
        m_et = ENG_TITLED_TEACHER_RE.search(working)
        if m_et:
            teacher = re.sub(r"\s+", " ", m_et.group(0)).strip()
            working = (working[:m_et.start()] + " " + working[m_et.end():]).strip()

    if not teacher:
        m_zt = ZH_TEACHER_RE.search(working)
        if m_zt:
            teacher = m_zt.group(0).strip()
            working = (working[:m_zt.start()] + " " + working[m_zt.end():]).strip()

    # Collapse spaces around '/' between short code tokens (e.g. 'T02 / T09' -> 'T02/T09', 'R301 / R501' -> 'R301/R501')
    working = re.sub(r"(?<=[A-Za-z0-9.])\s*/\s*(?=[A-Za-z0-9])", "/", working)
    for tok in working.replace("|", " ").split():
        up = tok.strip("()[]（）【】:：=@").upper()
        if not up or up in KNOWN_TEACHER_SKIP:
            continue
        if "/" in up and not teacher and not room:
            # A slash may join two teachers, two rooms, or both sets of codes.
            rooms, teachers = [], []
            for part in up.split("/"):
                (rooms if COMMON_ROOM_RE.fullmatch(part) else teachers).append(part)
            if rooms and teachers and all(
                part not in KNOWN_TEACHER_SKIP and re.fullmatch(r"[A-Z][A-Z0-9]{1,5}", part)
                for part in teachers
            ):
                teacher, room = "/".join(teachers), "/".join(rooms)
                continue
        if COMMON_ROOM_RE.match(up) and not room:
            room = up
        elif not teacher and re.fullmatch(r"[A-Z][A-Z0-9]{1,5}(?:/[A-Z][A-Z0-9]{1,5})*", up):
            teacher = up
        elif "/" in up and any(ch.isdigit() for ch in up) and not room:
            room = up
        elif not room and re.fullmatch(r"[A-Z0-9./-]{2,14}", up) and any(ch.isdigit() for ch in up):
            room = up
        elif collect_notes:
            notes.append(tok)

    return teacher, room, notes


def _extract_inline_room_overrides(
    text: str,
    *,
    allow_space_override: bool = False,
    elective_group_keys: set[str] | None = None,
) -> tuple[str, dict[str, str]]:
    """
    Detect inline per-period special room overrides such as:
      'Elective 1\\nCHEM: R302'
      'Elective 1 (CHEM R302)'
      'X1 [CHEM=R302]'
      'Elective 1\\nCHEM R302' (when allow_space_override=True inside elective slots)
    Returns (cleaned_text, {SUBJECT: ROOM}).
    """
    overrides: dict[str, str] = {}
    cleaned_lines: list[str] = []

    # First check parenthetical/bracketed overrides:
    # Only allow space-separated pairs (e.g. 'CHEM R302') inside elective slots
    # so normal cells like 'MATH (LKW R405)' or 'PE (BOYS GYM)' keep teacher/room intact.
    def _paren_sub(m: re.Match[str]) -> str:
        inner = m.group(1)
        valid_pairs: list[tuple[str, str]] = []
        if allow_space_override:
            for subj, sep, rm in re.findall(
                r"\b([A-Z0-9&]{2,6})\s*([:=@]|\s)\s*([A-Z0-9./-]{2,14})\b",
                inner,
                re.I,
            ):
                s_up, r_up = subj.upper(), rm.upper()
                if s_up.isdigit() or s_up in KNOWN_TEACHER_SKIP:
                    continue
                if sep.strip():
                    valid_pairs.append((s_up, r_up))
                elif COMMON_ROOM_RE.match(r_up) or any(ch.isdigit() for ch in r_up):
                    valid_pairs.append((s_up, r_up))
        else:
            for subj, rm in re.findall(
                r"\b([A-Z0-9&]{2,6})\s*[:=@]\s*([A-Z0-9./-]{2,14})\b",
                inner,
                re.I,
            ):
                s_up = subj.upper()
                if not s_up.isdigit() and s_up not in KNOWN_TEACHER_SKIP:
                    valid_pairs.append((s_up, rm.upper()))
        if valid_pairs:
            for subj, rm in valid_pairs:
                overrides[subj] = rm
            return ""
        return m.group(0)

    working = re.sub(r"[\(\[（]([^()\[\]（）]+)[\)\]）]", _paren_sub, text)
    eq_keys = elective_group_keys or set()

    for line_idx, raw_line in enumerate(working.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        # Never treat line 0 elective slot headers like 'Block 10' or normal 'CHEM: R302' cells as room overrides
        if line_idx == 0 and (
            not allow_space_override
            or ELECTIVE_SLOT_RE.fullmatch(line)
            or _normalize_group_key(line) in eq_keys
        ):
            cleaned_lines.append(line)
            continue
        m_ov = re.match(r"^([A-Z0-9&]{2,6})\s*[:=@]\s*([A-Z0-9./-]{2,14})$", line, re.I)
        if m_ov and not m_ov.group(1).isdigit() and m_ov.group(1).upper() not in KNOWN_TEACHER_SKIP:
            overrides[m_ov.group(1).upper()] = m_ov.group(2).upper()
            continue
        if allow_space_override:
            m_sp = re.match(r"^([A-Z0-9&]{2,6})\s+([A-Z0-9./-]{2,14})$", line, re.I)
            if m_sp:
                cand_subj = m_sp.group(1).upper()
                cand_room = m_sp.group(2).upper()
                if (
                    not cand_subj.isdigit()
                    and cand_subj not in KNOWN_TEACHER_SKIP
                    and (COMMON_ROOM_RE.match(cand_room) or any(ch.isdigit() for ch in cand_room))
                ):
                    overrides[cand_subj] = cand_room
                    continue
        cleaned_lines.append(line)

    return "\n".join(cleaned_lines).strip(), overrides


def _parse_lesson_cell(
    cell_text: str,
    *,
    elective_group_keys: set[str],
    default_homeroom: str = "",
) -> dict[str, Any] | None:
    """
    Parse a single timetable grid cell into {subject, teacher, room, note, room_override}.
    Preserves dual-teacher / dual-room split classes (e.g. T02/T09, R301/R501) and
    inline per-period room overrides.
    """
    raw = (cell_text or "").strip()
    if not raw or BREAK_BANNER_RE.search(raw):
        return None

    raw_lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw.splitlines() if ln.strip()]
    first_raw = raw_lines[0] if raw_lines else ""
    first_raw_base = re.sub(r"\s*[\(\[（][^()\[\]（）]*[\)\]）]\s*$", "", first_raw).strip()
    looks_like_elective = (
        _normalize_group_key(first_raw_base) in elective_group_keys
        or bool(ELECTIVE_SLOT_RE.fullmatch(first_raw_base))
    )

    cleaned_txt, overrides = _extract_inline_room_overrides(
        raw,
        allow_space_override=looks_like_elective,
        elective_group_keys=elective_group_keys,
    )
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in cleaned_txt.splitlines() if ln.strip()]
    if not lines:
        return None

    first = lines[0]
    norm_first = _normalize_group_key(first)
    is_elective_slot = (
        norm_first in elective_group_keys
        or bool(ELECTIVE_SLOT_RE.fullmatch(first))
    )

    if is_elective_slot:
        return {
            "subject": _canonical_group_label(first),
            "teacher": "",
            "room": "",
            "note": "選修組別" if not overrides else f"含特例課室覆蓋({', '.join(f'{k}→{v}' for k, v in overrides.items())})",
            "room_override": overrides,
        }

    subj, first_rem = _extract_subject_and_remainder(first)
    teacher = ""
    room = ""
    extra_notes: list[str] = []

    if len(lines) == 1:
        teacher, room, _ = _extract_teacher_room_from_segment(
            first_rem,
            teacher=teacher,
            room=room,
            collect_notes=False,
        )
        return {
            "subject": subj,
            "teacher": teacher,
            "room": room or default_homeroom,
            "note": "",
            "room_override": overrides,
        }

    # Multi-line cell: parse optional remainder on line 0 plus subsequent teacher/room lines
    if first_rem:
        teacher, room, rem_notes = _extract_teacher_room_from_segment(
            first_rem,
            teacher=teacher,
            room=room,
            collect_notes=True,
        )
        extra_notes.extend(rem_notes)

    for tok_line in lines[1:]:
        teacher, room, ln_notes = _extract_teacher_room_from_segment(
            tok_line,
            teacher=teacher,
            room=room,
            collect_notes=True,
        )
        extra_notes.extend(ln_notes)

    return {
        "subject": subj,
        "teacher": teacher,
        "room": room or default_homeroom,
        "note": " ".join(extra_notes),
        "room_override": overrides,
    }


def _parse_horizontal_elective_columns(table: list[list[str | None]]) -> dict[str, list[dict[str, str]]]:
    """
    Parse horizontal multi-column elective legend tables where each column is a block:
      | Elective 1                  | Elective 2                |
      | CHEM/PHY/BIO\nT05/T08/T09\nC.LAB/P.LAB/B.LAB | ...    |
    """
    groups: dict[str, list[dict[str, str]]] = {}
    header_idx = -1
    col_map: dict[int, str] = {}
    for idx, row in enumerate(table[:2]):
        cand: dict[int, str] = {}
        for col_idx, cell in enumerate(row):
            txt = re.sub(r"\s+", " ", (cell or "")).strip()
            if txt and ELECTIVE_SLOT_RE.fullmatch(txt):
                cand[col_idx] = _canonical_group_label(txt)
        if len(cand) >= 2:
            header_idx = idx
            col_map = cand
            break

    if header_idx < 0:
        return groups

    for col_idx, grp_label in col_map.items():
        lines: list[str] = []
        for row in table[header_idx + 1:]:
            if col_idx >= len(row) or not row[col_idx]:
                continue
            for ln in str(row[col_idx]).splitlines():
                cleaned = re.sub(r"\s+", " ", ln).strip()
                if cleaned:
                    lines.append(cleaned)
        if not lines:
            continue

        slash_rows = (
            [[p.strip().upper() for p in ln.split("/") if p.strip()] for ln in lines if "/" in ln]
            if not any(re.search(r"[\(\[（【][^()\[\]（）【】]*/[^()\[\]（）【】]*[\)\]）】]", ln) for ln in lines)
            else []
        )
        if slash_rows:
            subjects = slash_rows[0]
            teachers = slash_rows[1] if len(slash_rows) > 1 and len(slash_rows[1]) == len(subjects) else []
            rooms = slash_rows[2] if len(slash_rows) > 2 and len(slash_rows[2]) == len(subjects) else []
            if not rooms and len(slash_rows) == 2 and len(slash_rows[1]) == len(subjects):
                if all(COMMON_ROOM_RE.match(tok) for tok in slash_rows[1]):
                    rooms = slash_rows[1]
                    teachers = []
            for idx, subj in enumerate(subjects):
                opt = {
                    "subject": subj,
                    "teacher": teachers[idx] if idx < len(teachers) else "",
                    "room": rooms[idx] if idx < len(rooms) else "",
                }
                groups.setdefault(grp_label, [])
                if opt not in groups[grp_label]:
                    groups[grp_label].append(opt)
        else:
            for ln in lines:
                for raw_item in _split_top_level_delims(ln):
                    cand_opt = _parse_compact_legend_item(raw_item)
                    if cand_opt is not None:
                        groups.setdefault(grp_label, [])
                        if cand_opt not in groups[grp_label]:
                            groups[grp_label].append(cand_opt)
    return groups


def _parse_compact_legend_item(raw_item: str) -> dict[str, str] | None:
    """Parse one compact legend option like 'CHEM (T05 / C.LAB)' or 'ICT (T06 / R402)'."""
    item_str = raw_item.strip()
    if not item_str:
        return None
    subj = ""
    teacher = ""
    room = ""
    m_paren = re.match(r"^(.+?)\s*[\(（\[]([^()（）\[\]]+)[\)）\]]\s*$", item_str)
    if m_paren:
        subj_raw = m_paren.group(1).strip()
        subj_cand, _ = _extract_subject_and_remainder(subj_raw)
        subj = subj_cand if subj_cand else subj_raw
        inner = m_paren.group(2).strip()
        if re.search(r"\s+/\s+|\s*\|\s*", inner):
            meta_parts = [p.strip() for p in re.split(r"\s+/\s+|\s*\|\s*", inner) if p.strip()]
        elif "/" in inner:
            meta_parts = [p.strip() for p in inner.split("/", 1) if p.strip()]
        else:
            meta_parts = [p.strip() for p in inner.split() if p.strip()]
        if len(meta_parts) >= 2:
            teacher = meta_parts[0].upper() if meta_parts[0].isascii() and not ENG_TITLED_TEACHER_RE.match(meta_parts[0]) else meta_parts[0]
            room = meta_parts[1].upper() if meta_parts[1].isascii() and not ENG_MULTIWORD_ROOM_RE.match(meta_parts[1]) else meta_parts[1]
        elif len(meta_parts) == 1:
            tok0 = meta_parts[0]
            if COMMON_ROOM_RE.match(tok0.upper()) or ZH_SPECIAL_ROOM_RE.search(tok0):
                room = tok0.upper() if tok0.isascii() else tok0
            else:
                teacher = tok0.upper() if tok0.isascii() and not ENG_TITLED_TEACHER_RE.match(tok0) else tok0
    else:
        clean_item = re.sub(r"[()（）\[\]|]+|\s+/\s+", " ", item_str)
        toks = [t.strip("/·•") for t in clean_item.split() if t.strip("/·•")]
        if toks:
            subj = toks[0].upper() if toks[0].isascii() else toks[0]
            if len(toks) == 2 and "/" in toks[1]:
                t_part, r_part = [p.strip() for p in toks[1].split("/", 1)]
                teacher = t_part.upper() if t_part.isascii() else t_part
                room = r_part.upper() if r_part.isascii() else r_part
            else:
                if len(toks) > 1:
                    teacher = toks[1].upper() if toks[1].isascii() else toks[1]
                if len(toks) > 2:
                    room = toks[2].upper() if toks[2].isascii() else toks[2]
    if not subj:
        return None
    return {"subject": subj, "teacher": teacher, "room": room}


def _split_top_level_delims(text: str) -> list[str]:
    """Split on comma/semicolon delimiters only at bracket depth 0."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch in "([（【":
            depth += 1
            buf.append(ch)
        elif ch in ")]）】":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch in ",，;；、" and depth == 0:
            tok = "".join(buf).strip()
            if tok:
                parts.append(tok)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_elective_legend_table(table: list[list[str | None]]) -> dict[str, list[dict[str, str]]]:
    """
    Parse an elective group legend table such as:
    | Group | Subject | Teacher | Room |
    | Elective 1 | CHEM | T05 | C.LAB |
    | Elective 1 | PHY  | T08 | P.LAB |
    or horizontal multi-column slash-aligned blocks,
    or compact cells like 'Elective 1: CHEM (T05 / C.LAB), PHY (T08 / P.LAB)'.
    """
    if not table:
        return {}

    horiz = _parse_horizontal_elective_columns(table)
    if horiz:
        return horiz

    groups: dict[str, list[dict[str, str]]] = {}

    current_group = ""
    for row in table:
        raw_non_empty = [str(c).strip() for c in row if c and str(c).strip()]
        cells = [re.sub(r"\s+", " ", (c or "")).strip() for c in row]
        non_empty = [c for c in cells if c]
        if not non_empty:
            continue
        joined_low = " ".join(non_empty).lower()
        if ("subject" in joined_low or "科目" in joined_low) and (
            "group" in joined_low or "block" in joined_low or "選修" in joined_low or "选修" in joined_low
        ):
            continue

        # Detect group name in first non-empty column if it looks like Elective N / Block N / X1
        first = non_empty[0]
        raw_first = raw_non_empty[0]
        m_colon = re.match(
            rf"^({_LEGEND_GROUP_PREFIX})\s*[:：]\s*(.+)$",
            raw_first,
            re.I | re.S,
        )
        if m_colon:
            grp_label = _canonical_group_label(m_colon.group(1))
            raw_chunks = [m_colon.group(2)] + raw_non_empty[1:]
            for chunk in raw_chunks:
                for sub_line in chunk.splitlines():
                    sub_clean = re.sub(r"\s+", " ", sub_line).strip()
                    if not sub_clean:
                        continue
                    for raw_item in _split_top_level_delims(sub_clean):
                        cand_opt = _parse_compact_legend_item(raw_item)
                        if cand_opt is not None:
                            groups.setdefault(grp_label, [])
                            if cand_opt not in groups[grp_label]:
                                groups[grp_label].append(cand_opt)
            current_group = grp_label
            continue

        if ELECTIVE_SLOT_RE.fullmatch(first):
            current_group = _canonical_group_label(first)
            rem = non_empty[1:]
        else:
            rem = non_empty

        if current_group and rem:
            subj_raw, extra_rem = _extract_subject_and_remainder(rem[0])
            subj = subj_raw if subj_raw else rem[0].strip()
            teacher = ""
            room = ""

            def _fmt_teacher(val: str) -> str:
                v = val.strip()
                if not v:
                    return ""
                return v.upper() if v.isascii() and not ENG_TITLED_TEACHER_RE.match(v) else v

            def _fmt_room(val: str) -> str:
                v = val.strip()
                if not v:
                    return ""
                if not v.isascii() or ENG_MULTIWORD_ROOM_RE.search(v) or (
                    " " in v and any(ch.islower() for ch in v)
                ):
                    return v
                return v.upper()

            if extra_rem and len(rem) == 1:
                teacher, room, _ = _extract_teacher_room_from_segment(
                    extra_rem,
                    teacher="",
                    room="",
                    collect_notes=False,
                )
            else:
                if len(rem) > 1:
                    raw_t = rem[1].strip()
                    # Handle merged "T05 / C.LAB" vs dual-teacher "T05/T09" vs room-only "P.LAB"
                    if "/" in raw_t and len(rem) == 2:
                        parts = [p.strip() for p in raw_t.split("/", 1)]
                        p0, p1 = parts[0], parts[1]
                        p0_is_room = bool(COMMON_ROOM_RE.match(p0.upper()) or ZH_SPECIAL_ROOM_RE.search(p0))
                        p1_is_room = bool(COMMON_ROOM_RE.match(p1.upper()) or ZH_SPECIAL_ROOM_RE.search(p1))
                        if p0_is_room and p1_is_room:
                            room = f"{_fmt_room(p0)}/{_fmt_room(p1)}"
                        elif p1_is_room and not p0_is_room:
                            teacher, room = _fmt_teacher(p0), _fmt_room(p1)
                        elif (
                            not p0_is_room
                            and not p1_is_room
                            and re.fullmatch(r"(?:[A-Z]{2,5}|T\d{1,3}|[A-Z]{1,3}\d{1,2})", p0, re.I)
                            and re.fullmatch(r"(?:[A-Z]{2,5}|T\d{1,3}|[A-Z]{1,3}\d{1,2})", p1, re.I)
                        ):
                            teacher = f"{_fmt_teacher(p0)}/{_fmt_teacher(p1)}"
                        else:
                            teacher, room = _fmt_teacher(p0), _fmt_room(p1)
                    elif (
                        len(rem) == 2
                        and (COMMON_ROOM_RE.match(raw_t.upper()) or ZH_SPECIAL_ROOM_RE.search(raw_t))
                        and not ENG_TITLED_TEACHER_RE.match(raw_t)
                        and not ZH_TEACHER_RE.search(raw_t)
                    ):
                        room = _fmt_room(raw_t)
                    else:
                        teacher = _fmt_teacher(raw_t)
                if len(rem) > 2:
                    room = _fmt_room(rem[2])
            groups.setdefault(current_group, [])
            cand_opt = {"subject": subj, "teacher": teacher, "room": room}
            if cand_opt not in groups[current_group]:
                groups[current_group].append(cand_opt)

    return groups


def _extract_metadata_from_text(full_text: str) -> tuple[str, str]:
    """Extract optional class_name and homeroom from PDF header text."""
    class_name = ""
    homeroom = ""
    m_cls = re.search(r"(?:Class|班別|班别|班級|班级)\s*[:：]\s*([A-Z0-9.-]{1,8})", full_text, re.I)
    if m_cls:
        class_name = m_cls.group(1).upper()
    m_rm = re.search(r"(?:Homeroom|Home\s*Room|Room|班房|課室|课室)\s*[:：]\s*([A-Z0-9.-]{2,12})", full_text, re.I)
    if m_rm:
        homeroom = m_rm.group(1).upper()
    if not class_name or not homeroom:
        for ln in (full_text or "").splitlines():
            clean_ln = ln.strip()
            if not clean_ln or DAY_HEADER_RE.search(clean_ln) or "period" in clean_ln.lower():
                continue
            m_hdr = re.match(r"^([PS]?[1-6][A-Z])\s+.+?\s+([A-Z]?\d{3,4}[A-Z]?)$", clean_ln, re.I)
            if m_hdr:
                if not class_name:
                    class_name = m_hdr.group(1).upper()
                if not homeroom:
                    homeroom = m_hdr.group(2).upper()
                break
    return class_name, homeroom


def guard_partial_regular_bell(
    regular: dict[str, Any], last_period: int, *, source: dict[str, Any] | None = None,
    previous_cutoff: list[int] | None = None,
) -> bool:
    """Avoid inferring dismissal and session labels from a partial list of bells."""
    if max(map(int, regular["periods"])) >= last_period:
        return False
    source = source or {}
    preset = get_default_bell_schedule(
        "hk_9p" if last_period >= 9 else ("hk_8p" if last_period == 8 else "hk_7p")
    )["regular"]
    last_end = max(t[3] for t in _normalize_periods_dict(regular["periods"]))
    cutoff = regular["dismissal_hm"]
    inferred = cutoff[0] * 60 + cutoff[1] <= last_end
    if inferred:
        fallback = preset["dismissal_hm"]
        if (isinstance(previous_cutoff, list) and len(previous_cutoff) == 2
                and all(type(n) is int for n in previous_cutoff)
                and 0 <= previous_cutoff[0] <= 23 and 0 <= previous_cutoff[1] <= 59
                and previous_cutoff[0] * 60 + previous_cutoff[1] > last_end):
            fallback = previous_cutoff
        regular["dismissal_hm"] = max(fallback, list(divmod(last_end, 60)))
    for key in ("morning_label", "afternoon_label"):
        if not isinstance(source.get(key), str) or not source[key].strip():
            regular[key] = ""
    split = _parse_json_int_field(source.get("afternoon_start_period"))
    if split is None or not 1 <= split <= 17:
        regular["afternoon_start_period"] = preset["afternoon_start_period"]
    return inferred


def _infer_grid_bell(
    times: dict[str, str], day_specific: set[str], last_period: int, preset_key: str,
) -> tuple[dict[str, Any], bool]:
    """Keep only clocks which can safely apply to every day in a PDF or JSON grid."""
    known = _infer_afternoon_rollover(_normalize_periods_dict(times))
    # Different days can have adjacent periods that overlap when superimposed.
    # Both original times are already on the lessons, so leave those slots local.
    local = set(day_specific)
    for index, (p, _, start, *_) in enumerate(known):
        for earlier, _, _, end, *_ in known[:index]:
            if start < end:
                local.update((str(earlier), str(p)))
    shared = {str(p): span for p, span, *_ in known if str(p) not in local}
    if str(last_period) in shared:
        return build_bell_schedule_from_periods(shared), True

    bell = get_default_bell_schedule(preset_key)
    regular = bell["regular"]
    # The renderer prefers global times. An incompatible preset would both
    # mask an imported time and make the backup fail strict re-import.
    for p, span, start, end, *_ in _normalize_periods_dict(regular["periods"]):
        if str(p) in local or str(p) in shared:
            continue
        if all(end <= ks if p < k else start >= ke for k, _, ks, ke, *_ in known):
            shared[str(p)] = span
    regular["periods"] = shared
    return bell, False


def _continuation_header(
    table: list[list[str | None]], start_day: int,
) -> tuple[dict[int, int], int]:
    """Accept a narrow final panel only when its entire header extends the prior days."""
    week_ab_re = re.compile(
        r"^(?:(?:week|wk)\s*[ab]|(?:單|雙|单|双)[週周])\s*(?:[-–—:/]|\s)+\s*"
        r"(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|fri(?:day)?|[週周][一二三四五]|星期[一二三四五])$",
        re.I,
    )
    patterns = (DAY_HEADER_RE, DAY_ZH_HEADER_RE, DAY_ROMAN_HEADER_RE, DAY_ALPHA_HEADER_RE,
                week_ab_re, *(pattern for pattern, _ in WEEKDAY_HEADER_PATTERNS))
    for index, row in enumerate(table[:4]):
        above = table[index - 1] if index else None
        days = _detect_row_day_map(row, min_days=1, above_row=above)
        if not days or index + 1 >= len(table):
            continue
        first = min(days)
        if first > 2 or list(days) != list(range(first, len(row))):
            continue
        if list(days.values()) != list(range(start_day, start_day + len(days))):
            continue
        if not all(any(p.fullmatch((c or "").strip()) for p in patterns) for c in row[first:]):
            continue
        # A room such as D5 in an elective legend is not a day heading.
        # Scan past leading assembly/blank rows to verify the panel has actual period/time rows.
        if first and not any(
            parse_period_and_time(c or "") != (None, "")
            for data_row in table[index + 1:]
            for c in data_row[:first]
        ):
            continue
        return days, index
    return {}, 0


def parse_timetable_tables(
    tables: list[list[list[str | None]]],
    full_text: str = "",
    *,
    strict_periods: bool = False,
) -> dict[str, Any]:
    """
    Core Track A parser working over extracted table grids + optional page text.
    Returns {'ok': bool, 'template': dict, 'confidence': str, 'warnings': list[str], 'error': str}.
    """
    warnings: list[str] = []
    class_name, homeroom = _extract_metadata_from_text(full_text)

    elective_groups: dict[str, list[dict[str, str]]] = {}
    main_grid_tables: list[tuple[list[list[str | None]], dict[int, int], int]] = []
    header_days: set[int] = set()

    def invalid(message: str) -> dict[str, Any]:
        return {"ok": False, "confidence": "low", "warnings": warnings, "error": message, "template": {}}

    # 1. Identify main timetable grid (plus matching continuation-page tables) vs elective legend tables
    for tbl in tables:
        if not tbl:
            continue
        if len(tbl) < 2:
            parsed_legend = _parse_elective_legend_table(tbl)
            for g_name, opts in parsed_legend.items():
                elective_groups.setdefault(g_name, [])
                for opt in opts:
                    if opt not in elective_groups[g_name]:
                        elective_groups[g_name].append(opt)
            continue
        candidate_tbl = tbl
        found_days: dict[int, int] = {}
        hdr_idx = 0
        # Scan top 4 rows for Day 1..N / 第1日 / Day I..VIII / Day A..H, or Mon..Fri headers (with merged Week A/B above)
        for r_i, row in enumerate(candidate_tbl[:4]):
            above = candidate_tbl[r_i - 1] if r_i > 0 else None
            row_days = _detect_row_day_map(row, above_row=above)
            if len(row_days) >= 3:
                found_days = row_days
                hdr_idx = r_i
                break

        # Support landscape/transposed tables where Days are in the left column and Periods on top
        if len(found_days) < 3:
            transposed = _maybe_transpose_day_rows_table(tbl)
            if transposed is not None:
                for r_i, row in enumerate(transposed[:4]):
                    above = transposed[r_i - 1] if r_i > 0 else None
                    row_days = _detect_row_day_map(row, above_row=above)
                    if len(row_days) >= 3:
                        candidate_tbl = transposed
                        found_days = row_days
                        hdr_idx = r_i
                        break

        if not found_days and header_days:
            found_days, hdr_idx = _continuation_header(tbl, max(header_days) + 1)
            if not found_days:
                trans_cont = _maybe_transpose_day_rows_table(tbl, min_days=1)
                if trans_cont is not None:
                    c_days, c_hdr = _continuation_header(trans_cont, max(header_days) + 1)
                    if c_days:
                        candidate_tbl = trans_cont
                        found_days, hdr_idx = c_days, c_hdr

        if found_days:
            if len(set(found_days.values())) != len(found_days):
                return invalid("PDF 課表有重複的日期欄，請核對循環日或單雙週標題後再匯入。")
            main_grid_tables.append((candidate_tbl, found_days, hdr_idx))
            header_days.update(found_days.values())
        else:
            parsed_legend = _parse_elective_legend_table(tbl)
            for g_name, opts in parsed_legend.items():
                elective_groups.setdefault(g_name, [])
                for opt in opts:
                    if opt not in elective_groups[g_name]:
                        elective_groups[g_name].append(opt)

    if not main_grid_tables or len(header_days) < 3:
        return {
            "ok": False,
            "confidence": "low",
            "warnings": warnings,
            "error": (
                "未能從 PDF 表格辨識出標準的 `Day 1–N` 或 `週一至週五` 課表欄（可能是掃描圖片 PDF、eClass 特殊排版或自製格式）。\n"
                "💡 建議改點 **「📋 AI Prompt」**（免費 AI 轉 JSON）：複製提示詞丟給任意免費 AI，10 秒轉成 JSON 後點 **「📥 貼課表 JSON」** 就能 100% 匯入！"
            ),
            "template": {},
        }

    # Number vertical continuations after the same days, but restart at P1
    # for horizontal splits. A page boundary always ends a split cell.
    stitched_rows: list[tuple[int, str, dict[int, str]]] = []
    regular_periods: dict[str, str] = {}
    conflicting_bell_periods: set[str] = set()
    last_period: dict[int, int] = {}
    for table, day_col_map, hdr_idx in main_grid_tables:
        first_day_col = min(day_col_map)
        next_p = max(last_period.get(d, 0) for d in day_col_map.values()) + 1
        last_raw_meta = ""
        can_stitch = False
        # Pre-scan table to distinguish genuine free-period slots from unlabelled recess/lunch rows
        table_has_explicit_periods = False
        lesson_durs: list[int] = []
        for probe_row in table[hdr_idx + 1:]:
            if not probe_row or probe_row == table[hdr_idx]:
                continue
            pr_meta = "\n".join(str(c).strip() for c in probe_row[:first_day_col] if c)
            pr_num, pr_time = parse_period_and_time(pr_meta)
            if pr_num is not None:
                table_has_explicit_periods = True
            has_pr_cells = any(
                col < len(probe_row) and probe_row[col] and str(probe_row[col]).strip()
                for col in day_col_map
            )
            if has_pr_cells and pr_time:
                pr_rng = _split_time_range_minutes(pr_time)
                if pr_rng is not None:
                    lesson_durs.append(pr_rng[1] - pr_rng[0])
        typical_dur = sorted(lesson_durs)[len(lesson_durs) // 2] if lesson_durs else 0
        for row in table[hdr_idx + 1:]:
            if not row or not any(str(c or "").strip() for c in row):
                continue
            if row == table[hdr_idx]:
                can_stitch = False
                continue
            meta_text = "\n".join(str(c).strip() for c in row[:first_day_col] if c)
            p_num, p_end, p_time, bad_explicit_p = _parse_period_range_and_time(meta_text)
            if bad_explicit_p:
                if strict_periods:
                    return invalid(f"PDF 課表出現無效節次編號（`{meta_text[:30]}`），僅支援 1–16 節。")
                warnings.append(f"已略過無效節次編號行（`{meta_text[:30]}`），請核對課表。")
                can_stitch = False
                continue
            if p_num is None and NON_LESSON_RE.search(meta_text):
                can_stitch = False
                continue
            cell_map = {
                day: str(row[col]).strip() for col, day in day_col_map.items()
                if col < len(row) and row[col] and str(row[col]).strip()
            }
            if p_num is None and cell_map and all(NON_LESSON_RE.search(c) for c in cell_map.values()):
                can_stitch = False
                continue

            if p_num is None and (p_time or first_day_col == 0):
                # Skip unlabelled recess/lunch break rows without disturbing genuine free-period slots
                if not cell_map:
                    is_break_row = table_has_explicit_periods
                    if not is_break_row and p_time:
                        rng_m = _split_time_range_minutes(p_time)
                        if rng_m is not None:
                            dur_m = rng_m[1] - rng_m[0]
                            if dur_m <= 25 or (
                                typical_dur > 0 and (dur_m < typical_dur * 0.65 or dur_m > typical_dur * 1.45)
                            ):
                                is_break_row = True
                    if is_break_row:
                        can_stitch = False
                        continue
                # The same time range may reappear on a repeated or overlapping page.
                p_num = next((int(p) for p, t in regular_periods.items() if p_time and t == p_time), next_p)
                p_end = p_num
                if p_num > 16:
                    return invalid("PDF 課表自動辨識超過 16 節，請核對分頁或節次標題。")
            if p_num is not None:
                if p_time:
                    pk = str(p_num)
                    if pk in regular_periods and regular_periods[pk] != p_time:
                        conflicting_bell_periods.add(pk)
                    elif pk not in conflicting_bell_periods:
                        regular_periods[pk] = p_time
                stitched_rows.append((p_num, p_time, cell_map))
                next_p = max(next_p, (p_end or p_num) + 1)
                last_raw_meta = meta_text if not p_time else ""
                can_stitch = True
            elif can_stitch and (meta_text or cell_map):
                prev_p, prev_t, prev_cells = stitched_rows[-1]
                stitched_time = False
                if meta_text and not prev_t and last_raw_meta:
                    comb_t = normalize_time_range(f"{last_raw_meta} {meta_text}".strip())
                    if comb_t:
                        pk = str(prev_p)
                        if pk in regular_periods and regular_periods[pk] != comb_t:
                            conflicting_bell_periods.add(pk)
                        elif pk not in conflicting_bell_periods:
                            regular_periods[pk] = comb_t
                        stitched_rows[-1] = (prev_p, comb_t, prev_cells)
                        stitched_time = True
                if cell_map and (not meta_text or stitched_time):
                    for day_num, extra in cell_map.items():
                        if not BREAK_BANNER_RE.search(extra):
                            prev_cells[day_num] = (prev_cells.get(day_num, "") + "\n" + extra).strip()
                if meta_text:
                    last_raw_meta = ""
        for day in day_col_map.values():
            last_period[day] = next_p - 1
    for pk in conflicting_bell_periods:
        regular_periods.pop(pk, None)

    # 3. Parse every lesson cell (deduplicating repeated period numbers per day)
    elective_keys = {_normalize_group_key(k) for k in elective_groups.keys()}
    grid_by_day_period: dict[str, dict[int, dict[str, Any]]] = {}

    conflict = False
    for p_num, p_time, cell_map in stitched_rows:
        for day_num, raw_cell in sorted(cell_map.items()):
            parsed_cell = _parse_lesson_cell(
                raw_cell,
                elective_group_keys=elective_keys,
                default_homeroom=homeroom,
            )
            if parsed_cell is None:
                continue
            day_key = str(day_num)
            day_bucket = grid_by_day_period.setdefault(day_key, {})
            lesson = {"period": p_num, "time": p_time, **parsed_cell}
            previous = day_bucket.get(p_num)
            if previous is None:
                day_bucket[p_num] = lesson
                continue
            if not previous["time"]:
                previous["time"] = p_time
            if not lesson["time"]:
                lesson["time"] = previous["time"]
            if previous != lesson:
                message = f"PDF 課表 Day {day_num} P{p_num} 出現不同課堂資料。"
                if strict_periods:
                    return invalid(message + "請核對是否混入其他班別的課表。")
                if not conflict:
                    warnings.append(message + "重複節次只保留第一筆，請核對。")
                conflict = True

    grid: dict[str, list[dict[str, Any]]] = {
        dk: [bucket[p] for p in sorted(bucket.keys())]
        for dk, bucket in grid_by_day_period.items()
        if bucket
    }
    total_lessons = sum(len(items) for items in grid.values())

    if len(grid) < 3 or total_lessons < 6:
        return {
            "ok": False,
            "confidence": "low",
            "warnings": warnings,
            "error": (
                f"PDF 只辨識到 {len(grid)} 個循環日、共 {total_lessons} 節課，資料不完整（可能是純掃描圖片或合併儲存格過於複雜）。\n"
                "💡 建議改用 **「📋 AI Prompt」** ＋ **「📥 貼課表 JSON」**（免費 AI 轉 JSON）通道，零成本保證 100% 準確！"
            ),
            "template": {},
        }

    # Build bell schedule directly from parsed PDF period times when complete up to max_period
    max_period = max((item["period"] for items in grid.values() for item in items), default=7)
    preset_key = "hk_9p" if max_period >= 9 else ("hk_8p" if max_period == 8 else "hk_7p")
    bell, bell_from_source = _infer_grid_bell(regular_periods, conflicting_bell_periods, max_period, preset_key)
    if regular_periods and not bell_from_source:
        warnings.append("PDF 僅辨識到部分節次鐘點（未涵蓋末節），已保留預設放學時間，建議稍後核對鐘點。")

    cycle_length = max(header_days)
    complete = len(grid) == cycle_length and total_lessons >= cycle_length * 5
    confidence = "high" if complete and not conflict else "medium"
    if not complete:
        warnings.append("部分節次可能為空堂或被合併儲存格略過，匯入後建議用 `/timetable Day 1` 核對一次。")

    template = {
        "class_name": class_name or "MyClass",
        "homeroom": homeroom,
        "cycle_length": cycle_length,
        "bell_schedule": bell,
        "bell_from_source": bell_from_source,
        "subjects": deepcopy(DEFAULT_SUBJECTS),
        "elective_groups": elective_groups,
        "grid": grid,
        "day_tips": {},
        "source_track": "pdf",
    }
    return {
        "ok": True,
        "confidence": confidence,
        "warnings": warnings,
        "error": "",
        "template": template,
    }


def parse_timetable_pdf(
    pdf_bytes: bytes,
    *,
    max_bytes: int = MAX_PDF_BYTES,
    max_pages: int = MAX_PDF_PAGES,
) -> dict[str, Any]:
    """Track A entry point: parse uploaded timetable PDF bytes using pdfplumber."""
    if not pdf_bytes:
        return {"ok": False, "confidence": "low", "warnings": [], "error": "上傳的 PDF 檔案是空的。", "template": {}}
    if len(pdf_bytes) > max_bytes:
        return {
            "ok": False,
            "confidence": "low",
            "warnings": [],
            "error": f"PDF 檔案過大（上限 {max_bytes // (1024 * 1024)} MB）。",
            "template": {},
        }

    try:
        import pdfplumber  # Lazy import so unit tests or lightweight tools stay fast
    except ImportError:
        return {
            "ok": False,
            "confidence": "low",
            "warnings": [],
            "error": "本機未安裝 `pdfplumber` 依賴。",
            "template": {},
        }

    all_tables: list[list[list[str | None]]] = []
    text_parts: list[str] = []

    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            if len(pdf.pages) > max_pages:
                return {
                    "ok": False,
                    "confidence": "low",
                    "warnings": [],
                    "error": f"PDF 頁數超過上限（最多 {max_pages} 頁，請只上傳課表那一頁）。",
                    "template": {},
                }
            for page in pdf.pages:
                txt = page.extract_text() or ""
                if txt:
                    text_parts.append(txt)
                tables = page.extract_tables() or []
                if not tables:
                    # Fallback for borderless / shaded HK school timetable PDFs
                    tables = page.extract_tables(
                        {"vertical_strategy": "text", "horizontal_strategy": "text"}
                    ) or []
                for tbl in tables:
                    if tbl:
                        all_tables.append(tbl)
                if hasattr(page, "flush_cache"):
                    page.flush_cache()
    except Exception:
        return {
            "ok": False,
            "confidence": "low",
            "warnings": [],
            "error": "無法讀取此 PDF（可能已加密或檔案損毀）。",
            "template": {},
        }
    finally:
        gc.collect()

    full_text = "\n".join(text_parts)
    if not all_tables and len(full_text.strip()) < 20:
        return {
            "ok": False,
            "confidence": "low",
            "warnings": [],
            "error": (
                "這份 PDF 看起來是掃描圖片（沒有可讀取的文字或表格）。\n"
                "💡 請改點 **「📋 AI Prompt」**（免費 AI 轉 JSON）：複製提示詞並把這份檔案丟給任意免費 AI 轉成 JSON，再點 **「📥 貼課表 JSON」** 貼回就行！"
            ),
            "template": {},
        }

    return parse_timetable_tables(all_tables, full_text=full_text, strict_periods=True)


def build_elective_option_entries(options_list: list[dict[str, str]]) -> list[dict[str, str]]:
    """
    Build unique SelectOption-ready entries for an elective group.
    When multiple classes of the same subject exist in one block (e.g. two CHEM classes),
    assigns unique option_id ('CHEM#1', 'CHEM#2') while keeping clean subject metadata.
    """
    counts: dict[str, int] = {}
    for opt in options_list:
        subj = str(opt.get("subject") or "").strip().upper()
        if subj:
            counts[subj] = counts.get(subj, 0) + 1

    used_ids: set[str] = set()
    seen_idx: dict[str, int] = {}
    entries: list[dict[str, str]] = []
    for opt in options_list:
        subj = str(opt.get("subject") or "").strip().upper()
        if not subj:
            continue
        teacher = str(opt.get("teacher") or "").strip()
        room = str(opt.get("room") or "").strip()
        if counts[subj] == 1:
            option_id = subj[:100]
            label = subj[:100]
        else:
            seen_idx[subj] = seen_idx.get(subj, 0) + 1
            suffix = f"#{seen_idx[subj]}"
            option_id = f"{subj[: max(1, 100 - len(suffix))]}{suffix}"
            tag = room or teacher or f"組別{seen_idx[subj]}"
            label = f"{subj} ({tag})"[:100]
        # Truncation or a literal name like CHEM#1 may collide with an existing ID.
        if option_id in used_ids:
            suffix = f"#{len(entries) + 1}"
            while f"{subj[:100 - len(suffix)]}{suffix}" in used_ids:
                suffix = f"#{int(suffix[1:]) + 1}"
            option_id = f"{subj[:100 - len(suffix)]}{suffix}"
        used_ids.add(option_id)
        entries.append(
            {
                "option_id": option_id,
                "label": label,
                "subject": subj,
                "teacher": teacher,
                "room": room,
            }
        )
    return entries


def match_elective_choices(
    elective_groups: dict[str, list[dict[str, str]]],
    existing_user: Mapping[str, Any] | None,
    *, unconfirmed: set[str] | None = None,
) -> dict[str, str]:
    """Preserve a student's chosen elective options across class template version updates."""
    if not elective_groups:
        return {}
    prior_raw: dict[str, str] = {}
    prior_norm: dict[str, str] = {}
    prior_tokens: list[str] = []
    if existing_user:
        raw_sel = ((existing_user.get("raw_class_template") or {}).get("selected_electives")) or {}
        if isinstance(raw_sel, dict):
            for pk, pv in raw_sel.items():
                if str(pk).strip() and str(pv).strip():
                    v_up = str(pv).strip().upper()
                    prior_raw[str(pk).strip()] = v_up
                    prior_norm[_normalize_group_key(str(pk))] = v_up
        prior_tokens = [
            t.strip().upper()
            for t in str(existing_user.get("electives_summary") or "").split("/")
            if t.strip()
        ]
    prior_groups = {
        _normalize_group_key(group): opts
        for group, opts in (((existing_user or {}).get("raw_class_template") or {}).get("elective_groups") or {}).items()
    }
    chosen: dict[str, str] = {}
    for g_idx, (g_name, opts) in enumerate(elective_groups.items()):
        entries = build_elective_option_entries(opts)
        if not entries:
            continue
        valid_ids = {e["option_id"].upper(): e["option_id"] for e in entries}
        subj_map: dict[str, str] = {}
        for e in entries:
            subj_map.setdefault(e["subject"].upper(), e["option_id"])
        picked = ""
        cand = prior_raw.get(g_name) or prior_norm.get(_normalize_group_key(g_name), "")
        if cand:
            old_entries = build_elective_option_entries(prior_groups.get(_normalize_group_key(g_name), []))
            old = next((e for e in old_entries if e["option_id"].upper() == cand), None)
            if old:
                # Duplicate subjects get positional IDs. Match the actual class before its old index.
                same_subject = [e for e in entries if e["subject"] == old["subject"]]
                for keys in (("teacher", "room"), ("teacher",), ("room",)):
                    if not any(old[k] for k in keys):
                        continue
                    matches = [e for e in same_subject if all(e[k] == old[k] for k in keys)]
                    if len(matches) == 1:
                        picked = matches[0]["option_id"]
                        break
                if not picked and len(same_subject) == 1:
                    picked = same_subject[0]["option_id"]
                if not picked:
                    cand_entry = next((e for e in entries if e["option_id"].upper() == cand), None)
                    if cand_entry is not None and cand_entry["subject"] == old["subject"]:
                        picked = cand_entry["option_id"]
                    elif same_subject:
                        picked = same_subject[0]["option_id"]
            else:
                picked = valid_ids.get(cand) or subj_map.get(cand.split("#", 1)[0], "")
        # A summary or a default is useful for preview, but is not consent.
        if unconfirmed is not None and (not picked or
                ((existing_user or {}).get("raw_class_template") or {}).get("electives_pending")):
            unconfirmed.add(g_name)
        if not picked and g_idx < len(prior_tokens):
            tok = prior_tokens[g_idx]
            picked = valid_ids.get(tok) or subj_map.get(tok, "")
        chosen[g_name] = picked or entries[0]["option_id"]
    return chosen


def elective_slot_defaults(
    slot: dict[str, Any], option_id: str, option: dict[str, str],
) -> tuple[str, str, bool]:
    """Return inherited teacher, room and whether a slot-specific room applies."""
    subject = option.get("subject") or option_id.split("#", 1)[0]
    overrides = {str(k).upper(): str(v).upper() for k, v in (slot.get("room_override") or {}).items()}
    special = overrides.get(option_id.upper()) or overrides.get(subject.upper())
    return (
        option.get("teacher") or str(slot.get("teacher") or ""),
        special or option.get("room") or str(slot.get("room") or ""),
        bool(special),
    )


def resolve_template_with_electives(
    template: dict[str, Any],
    selected_electives: dict[str, str],
) -> dict[str, Any]:
    """
    Resolve a ClassTimetableTemplate + student's chosen electives into a personal
    cycle_days dictionary. Supports multi-class same-subject blocks ('CHEM#2') and
    preserves single-period special room overrides!
    """
    elective_groups: dict[str, list[dict[str, str]]] = template.get("elective_groups") or {}
    norm_group_lookup: dict[str, dict[str, dict[str, str]]] = {}
    for g_name, options in elective_groups.items():
        g_key = _normalize_group_key(g_name)
        g_map: dict[str, dict[str, str]] = {}
        for entry in build_elective_option_entries(options):
            g_map[entry["option_id"].upper()] = entry
            if entry["subject"] not in g_map:
                g_map[entry["subject"]] = entry
        norm_group_lookup[g_key] = g_map

    norm_selected: dict[str, str] = {
        _normalize_group_key(k): str(v).strip().upper()
        for k, v in (selected_electives or {}).items()
        if str(v).strip()
    }

    source_grid: dict[str, list[dict[str, Any]]] = template.get("grid") or template.get("cycle_days") or {}
    resolved_days: dict[str, list[dict[str, Any]]] = {}
    auto_tips: dict[str, str] = deepcopy(template.get("day_tips") or {})

    for day_key, items in source_grid.items():
        day_lessons: list[dict[str, Any]] = []
        special_notes: list[str] = []

        for item in sorted(items, key=lambda x: int(x["period"])):
            p = int(item["period"])
            raw_subj = str(item["subject"]).strip()
            norm_subj_key = _normalize_group_key(raw_subj)
            teacher = str(item.get("teacher") or "")
            room = str(item.get("room") or "")
            note = str(item.get("note") or "")
            if norm_subj_key in norm_selected:
                chosen_tok = norm_selected[norm_subj_key]
                opt_meta = (norm_group_lookup.get(norm_subj_key) or {}).get(chosen_tok, {})
                subj = opt_meta.get("subject") or chosen_tok.split("#", 1)[0]
                teacher, room, special = elective_slot_defaults(item, chosen_tok, opt_meta)
                personal = (template.get("personal_lesson_edits") or {}).get(f"{day_key}:{p}")
                if isinstance(personal, dict) and personal.get("option") == chosen_tok:
                    if personal.get("inherit") != "teacher":
                        teacher = personal["teacher"]
                    if personal.get("inherit") != "room":
                        room = personal["room"]
                        special = False
                if special:
                    note = f"特例課室 {room}"
                    special_notes.append(f"第 {p} 節 **{subj}** 改於 **`{room}`** 上課（非平時課室）")
                elif note == "選修組別" or note.startswith(("含特例課室覆蓋(", "特例課室 ")):
                    note = ""
            else:
                subj = raw_subj.upper() if len(raw_subj) <= 10 else raw_subj
                overrides = {str(k).upper(): str(v).upper() for k, v in (item.get("room_override") or {}).items()}
                ov_room = overrides.get(subj.upper())
                if ov_room:
                    room = ov_room
                    note = f"特例課室 {room}"
                    special_notes.append(f"第 {p} 節 **{subj}** 改於 **`{room}`** 上課（非平時課室）")

            day_lessons.append(
                {
                    "period": p,
                    "time": str(item.get("time") or ""),
                    "subject": subj,
                    "teacher": teacher,
                    "room": room,
                    "note": note,
                }
            )

        day_lessons.sort(key=lambda x: x["period"])
        resolved_days[str(day_key)] = day_lessons

        if str(day_key) not in auto_tips:
            built_tip = build_auto_day_reminders(day_lessons, special_notes=special_notes)
            if built_tip:
                auto_tips[str(day_key)] = built_tip

    chosen_list: list[str] = []
    for g in elective_groups.keys():
        g_key = _normalize_group_key(g)
        if g_key in norm_selected:
            tok = norm_selected[g_key]
            meta = (norm_group_lookup.get(g_key) or {}).get(tok, {})
            chosen_list.append(meta.get("subject") or tok.split("#", 1)[0])
    electives_summary = " / ".join(chosen_list) if chosen_list else str(template.get("electives_summary", ""))

    return {
        "class_name": template.get("class_name", ""),
        "homeroom": template.get("homeroom", ""),
        "cycle_length": int(template.get("cycle_length") or max((int(k) for k in resolved_days.keys()), default=6)),
        "electives_summary": electives_summary,
        "bell_schedule": template.get("bell_schedule") or get_default_bell_schedule("hk_7p"),
        "subjects": merge_subject_metadata(template.get("subjects")),
        "cycle_days": resolved_days,
        "day_tips": auto_tips,
    }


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


_EXACT_WEEKDAY_KEY_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"^(?:mon(?:day)?|[週周]一|星期一|[禮礼]拜一)$", re.I), 1),
    (re.compile(r"^(?:tue(?:s|sday)?|[週周]二|星期二|[禮礼]拜二)$", re.I), 2),
    (re.compile(r"^(?:wed(?:nesday)?|[週周]三|星期三|[禮礼]拜三)$", re.I), 3),
    (re.compile(r"^(?:thu(?:r|rs|rsday)?|[週周]四|星期四|[禮礼]拜四)$", re.I), 4),
    (re.compile(r"^(?:fri(?:day)?|[週周]五|星期五|[禮礼]拜五)$", re.I), 5),
]


def _extract_exact_weekday_key(raw: str) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    for pat, wd_num in _EXACT_WEEKDAY_KEY_PATTERNS:
        if pat.fullmatch(s):
            return wd_num
    return None


def _parse_timetable_day_key(raw_key: str) -> int | None:
    """
    Parse AI-emitted JSON timetable day keys into slot 1..14:
      - Numeric / Cycle: '1', 'Day 1', 'D3', '第1日', 'Day IV', 'Day A'
      - Odd/Even Week A/B: 'Week A Mon', 'A1', '單週週一', 'Week B (Wed)', 'B3' -> 1..10
      - Fixed Weekday (Primary / Mon-Fri): 'Mon', 'Monday', '週一', '周一', '星期五' -> 1..5
    Returns raw integer for numeric inputs (so caller can report out-of-range nicely).
    """
    s = re.sub(r"\s+", " ", str(raw_key or "")).strip()
    if not s:
        return None

    m_num = re.fullmatch(r"(?:day\s*|cycle\s*day\s*|d\s*)?(\d{1,4})", s, re.I)
    if m_num:
        return int(m_num.group(1))

    m_oe = re.fullmatch(
        r"(?:(?:week|wk)\s*([AB])|[週周]\s*([AB])|([AB])[週周]?|([單单])[週周]?|([雙双])[週周]?|(odd|even)(?:\s*week)?)\s*[-_/:：\s（(]?\s*(.+?)\s*[）)]?",
        s,
        re.I,
    )
    if m_oe:
        wk_tok = (
            m_oe.group(1)
            or m_oe.group(2)
            or m_oe.group(3)
            or m_oe.group(4)
            or m_oe.group(5)
            or m_oe.group(6)
            or ""
        ).upper()
        rest = m_oe.group(7).strip()
        wd_val: int | None = None
        if re.fullmatch(r"[1-5]", rest):
            wd_val = int(rest)
        else:
            if re.fullmatch(r"[一二三四五]", rest):
                rest = f"週{rest}"
            wd_val = _extract_exact_weekday_key(rest)
        if wd_val is not None:
            is_week_b = wk_tok in ("B", "雙", "双", "EVEN")
            return (5 if is_week_b else 0) + wd_val

    # Do not fall through on malformed Week A/B keys like 'Week B Day 1' -> 1
    if re.search(r"\b(?:week|wk)\s*[ab]\b|\b(?:odd|even)\b|[單雙单双][週周]|[ab][週周]", s, re.I):
        return None

    # Strict fullmatch for Chinese, Roman, and Letter cycle-day JSON keys (no partial search matches like 'Day 1-3' or 'Sports Day 2')
    m_zh_full = DAY_ZH_HEADER_RE.fullmatch(s)
    if m_zh_full:
        tok = m_zh_full.group(1) or m_zh_full.group(2) or ""
        if tok.isdigit():
            d_num = int(tok)
            if 1 <= d_num <= 14:
                return d_num
        elif tok in ZH_DAY_MAP:
            return ZH_DAY_MAP[tok]
    m_rom_full = DAY_ROMAN_HEADER_RE.fullmatch(s)
    if m_rom_full:
        return ROMAN_DAY_MAP.get(m_rom_full.group(1).upper())
    m_alp_full = DAY_ALPHA_HEADER_RE.fullmatch(s)
    if m_alp_full:
        return ord(m_alp_full.group(1).upper()) - ord("A") + 1

    return _extract_exact_weekday_key(s)


def _parse_json_int_field(val: Any) -> int | None:
    """Strictly parse integer period/cycle fields, rejecting bools and floats."""
    if isinstance(val, bool) or isinstance(val, float):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        m_p = re.fullmatch(r"(?:p|period|第)?\s*(\d{1,4})\s*[節节]?", s, re.I)
        if m_p:
            return int(m_p.group(1))
    return None


def _import_bell_schedule(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Rebuild validated periods, preserving optional labels and valid custom splits."""
    regular = raw.get("regular") if isinstance(raw.get("regular"), dict) else {}
    compressed = raw.get("compressed") if isinstance(raw.get("compressed"), dict) else {}
    built = build_bell_schedule_from_periods(regular.get("periods") or {}, compressed.get("periods"))
    if not built["regular"]:
        return None
    for name, block in (("regular", regular), ("compressed", compressed)):
        target = built[name]
        if not target:
            continue
        dismissal = block.get("dismissal_hm")
        if (isinstance(dismissal, list) and len(dismissal) == 2 and all(type(n) is int for n in dismissal)
                and 0 <= dismissal[0] <= 23 and 0 <= dismissal[1] <= 59):
            target["dismissal_hm"] = dismissal
        for key in ("morning_label", "afternoon_label", "summary_note"):
            if key in target and isinstance(block.get(key), str) and block[key].strip():
                target[key] = block[key]
    split = _parse_json_int_field(regular.get("afternoon_start_period"))
    if split is not None and 1 <= split <= 17:
        built["regular"]["afternoon_start_period"] = split

    groups = compressed.get("sections")
    if built["compressed"] and isinstance(groups, list):
        sections = []
        covered: set[int] = set()
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("periods"), list):
                continue
            periods = []
            for item in group["periods"]:
                number = _parse_json_int_field(item)
                if number is not None and 1 <= number <= 16 and number not in covered:
                    covered.add(number)
                    periods.append(number)
            if periods:
                label = group.get("label")
                sections.append({"label": label if isinstance(label, str) and label.strip() else "⏱️", "periods": periods})
        if sections:
            built["compressed"]["sections"] = sections
    return built


def _import_electives(data: dict[str, Any]) -> tuple[dict[str, list[dict[str, str]]], dict[str, str]]:
    """Use the same group identities as the resolver before saving any options."""
    raw_groups = data.get("elective_groups")
    if raw_groups is None:
        return {}, {}
    if not isinstance(raw_groups, dict):
        raise ValueError("`elective_groups` 必須為物件。")
    groups: dict[str, list[dict[str, str]]] = {}
    labels: dict[str, str] = {}
    for raw_name, options in raw_groups.items():
        name = raw_name.strip()
        key = _normalize_group_key(name)
        if not key or not isinstance(options, list) or not options:
            raise ValueError("選修組別必須有名稱及至少一個有效選項。")
        if key in labels:
            raise ValueError(f"選修組別重複：`{labels[key]}` 和 `{name}` 對應到同一組。")
        labels[key] = name
        groups[name] = []
        for option in options:
            subject = option.get("subject") if isinstance(option, dict) else None
            if not isinstance(subject, str) or not subject.strip():
                raise ValueError(f"選修組別 `{name}` 的選項缺少有效的 `subject`。")
            groups[name].append({
                "subject": subject.strip().upper(),
                "teacher": str(option.get("teacher") or "").strip(),
                "room": str(option.get("room") or "").strip(),
            })

    selected: dict[str, str] = {}
    saved = data.get("selected_electives")
    if isinstance(saved, dict):
        for alias, value in saved.items():
            group = labels.get(_normalize_group_key(alias))
            if group is None:
                continue
            if group in selected:
                raise ValueError(f"選修組別 `{group}` 有重複的選擇。")
            pick = value.strip().upper() if isinstance(value, str) else ""
            if pick not in {e["option_id"] for e in build_elective_option_entries(groups[group])}:
                raise ValueError(f"選修組別 `{group}` 的選擇無效，請檢查 `selected_electives`。")
            selected[group] = pick
    return groups, selected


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

    normalized_grid: dict[str, list[dict[str, Any]]] = {}
    warnings: list[str] = []
    seen_day_keys: dict[str, str] = {}
    for k, lessons in raw_days.items():
        day_num = _parse_timetable_day_key(str(k))
        if day_num is None or not isinstance(lessons, list):
            return {
                "ok": False,
                "error": f"循環日 `{k}` 的格式不正確，鍵名需為數字、`Day 1`、`週一` / `Mon` 或 `Week A Mon` 且值為陣列。",
                "template": {},
            }
        if not (1 <= day_num <= 14):
            return {"ok": False, "error": f"循環日 `{k}` 超出範圍（需介於 1 到 14）。", "template": {}}
        dk = str(day_num)
        if dk in seen_day_keys:
            return {
                "ok": False,
                "error": f"循環日鍵名重複：`{seen_day_keys[dk]}` 與 `{k}` 均對應到 Day {day_num}。",
                "template": {},
            }
        seen_day_keys[dk] = str(k)
        day_by_period: dict[int, dict[str, Any]] = {}
        for idx, item in enumerate(lessons):
            if not isinstance(item, dict) or not isinstance(item.get("subject"), str) or not item["subject"].strip():
                return {"ok": False, "error": f"Day {day_num} 第 {idx + 1} 項缺少有效的 `subject` 字串欄位。", "template": {}}
            raw_period = item.get("period")
            if raw_period is None or (isinstance(raw_period, str) and not raw_period.strip()):
                period = max(day_by_period.keys(), default=0) + 1
            else:
                parsed_p = _parse_json_int_field(raw_period)
                if parsed_p is None:
                    return {"ok": False, "error": f"Day {day_num} 存在無效的節次編號 `period`（`{raw_period}`）。", "template": {}}
                period = parsed_p
            if not (1 <= period <= 16):
                return {"ok": False, "error": f"Day {day_num} 的節次編號 `{period}` 超出合理範圍（需介於 1 到 16）。", "template": {}}
            if period in day_by_period:
                conflict = f"Day {day_num} 第 {period} 節重複，請檢查課堂編號。"
                if strict_periods or "grid" in data:
                    return {"ok": False, "error": conflict, "duplicate_period": (day_num, period), "template": {}}
                warnings.append(conflict)
            overrides: dict[str, str] = {}
            raw_overrides = item.get("room_override")
            if raw_overrides is not None:
                if not isinstance(raw_overrides, dict):
                    return {"ok": False, "error": "`room_override` 必須為物件。", "template": {}}
                for subject, room in raw_overrides.items():
                    key = subject.strip().upper()
                    if not key or key in overrides:
                        return {"ok": False, "error": f"Day {day_num} 第 {period} 節的特例課室科目空白或重複。", "template": {}}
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

    total_lessons = sum(len(items) for items in normalized_grid.values())
    if total_lessons == 0:
        return {"ok": False, "error": "課表 JSON 未包含任何有效課堂（總節數為 0）。", "template": {}}

    try:
        normalized_groups, selected = _import_electives(data)
    except ValueError as err:
        return {"ok": False, "error": str(err), "template": {}}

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
        try:
            norm_reg_bell = _normalize_periods_dict(reg_raw, strict=strict_periods)
            if cmp_raw is not None:
                _normalize_periods_dict(cmp_raw, strict=strict_periods)
        except ValueError as bell_err:
            return {"ok": False, "error": str(bell_err), "template": {}}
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
            try:
                if isinstance(raw_bs.get("regular"), dict) and isinstance(raw_bs["regular"].get("periods"), dict):
                    _normalize_periods_dict(raw_bs["regular"]["periods"], strict=True)
                if isinstance(raw_bs.get("compressed"), dict) and isinstance(raw_bs["compressed"].get("periods"), dict):
                    _normalize_periods_dict(raw_bs["compressed"]["periods"], strict=True)
            except ValueError as bell_err:
                return {"ok": False, "error": str(bell_err), "template": {}}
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
        bell, bell_from_source = _infer_grid_bell(inferred_reg, conflicting_inf, max_p, preset_key)
        if inferred_reg and not bell_from_source:
            warnings.append("JSON 課表僅包含部分節次時間（未涵蓋末節），已保留預設放學時間。")

    student = data.get("student") if isinstance(data.get("student"), dict) else {}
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
