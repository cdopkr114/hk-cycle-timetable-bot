"""Day labels shared between PDF headers and structured timetable imports."""

from __future__ import annotations

import re
from typing import Any

from cycle_labels import ROMAN_DAY_MAP, ROMAN_PATTERN, ZH_DAY_MAP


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
