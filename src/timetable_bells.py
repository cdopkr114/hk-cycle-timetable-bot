"""Parse period numbers, normalize bell schedules and preserve explicit overrides."""

from __future__ import annotations

import re
from collections.abc import Container, Sequence
from typing import Any

from cycle_labels import ZH_DAY_MAP
from hk_holidays import get_default_bell_schedule
from models import Lesson
from timetable_keys import _parse_json_int_field


BREAK_BANNER_RE = re.compile(
    r"\b(?:break|recess|lunch|morning\s*assembly)\b|小息|午膳|午飯|午饭|早會|早会",
    re.I,
)
NON_LESSON_RE = re.compile(
    r"\b(?:break|recess|lunch|morning\s*assembly|assembly|form\s*period|"
    r"class\s*(?:teacher\s*)?period|homeroom|roll\s*call|morning\s*reading)\b|"
    r"小息|小休|午膳|午飯|午饭|午休|早會|早会|班主任(?:[課课節节]|時段|时段|時間|时间)?|早讀|早读",
    re.I,
)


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
            if strict:
                raise ValueError(f"鐘點節次編號 `{str(k)[:20]}` 無效。")
            continue
        p_num = int(m_p.group(1))
        if not (1 <= p_num <= 16):
            if strict:
                raise ValueError(f"鐘點節次編號 `{k}` 超出範圍（需介於 1 到 16）。")
            continue
        parts = _split_time_range_minutes(str(v or ""))
        if parts is None:
            if strict:
                raise ValueError(f"鐘點設定中第 {p_num} 節的時間無效，請填寫例如 08:30-09:15。")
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


def normalize_day_afternoons(
    lessons: Sequence[Lesson | dict[str, Any]], shared: Container[str] = (),
) -> None:
    """Resolve ambiguous 12-hour ranges on a fresh day's rows, keeping explicit bells intact."""
    if not any(
        str(row["period"]) not in shared
        and re.match(r"\s*0?[1-6][:.]", str(row.get("time") or "").translate(_FULLWIDTH_TRANS))
        for row in lessons
    ):
        return
    raw = {str(row["period"]): str(row.get("time") or "") for row in lessons}
    parsed = _normalize_periods_dict(raw)
    promoted = {
        new[0]: new[1]
        for old, new in zip(parsed, _infer_afternoon_rollover(parsed), strict=True)
        if old[1] != new[1] and str(new[0]) not in shared
        and not re.search(r"上午|a\.?m\.?", raw[str(new[0])], re.I)
    }
    for row in lessons:
        if row["period"] in promoted:
            row["time"] = promoted[row["period"]]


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
        zh_first = _ZH_PERIOD_MAP.get(m_zh_p.group(1))
        zh_last = _ZH_PERIOD_MAP.get(m_zh_p.group(2) or m_zh_p.group(1))
        if zh_first is None or zh_last is None or zh_last < zh_first:
            return None, None, tm, True
        return zh_first, zh_last, tm, False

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
    """
    Extract (period_number, normalized_time_range) from messy period/time cells such as:
    - '1' / 'P1' / '第1節' / '第一節' / 'P3-4'
    - '1\\n08:30-09:15'
    - '108:30-09:15' (glued period 1 + 08:30)
    - '1\\n08:3009:15'
    """
    p1, _, tm, _ = _parse_period_range_and_time(cell_text)
    return p1, tm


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
    grid: dict[str, list[dict[str, Any]]],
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

    # Even though these times cannot be shared, a preset must be compatible
    # with each day's actual lessons. Use the same rule for PDF and JSON.
    constraints = [(k, start, end) for k, _, start, end, *_ in known]
    for lessons in grid.values():
        for item in lessons:
            if str(item["period"]) in day_specific:
                local_span = _split_time_range_minutes(str(item.get("time") or ""))
                if local_span:
                    constraints.append((int(item["period"]), local_span[0], local_span[1]))

    bell = get_default_bell_schedule(preset_key)
    regular = bell["regular"]
    # The renderer prefers global times. An incompatible preset would both
    # mask an imported time and make the backup fail strict re-import.
    for p, span, start, end, *_ in _normalize_periods_dict(regular["periods"]):
        if str(p) in local or str(p) in shared:
            continue
        if all(end <= ks if p < k else start >= ke for k, ks, ke in constraints):
            shared[str(p)] = span
    regular["periods"] = shared
    return bell, False


def _import_bell_schedule(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Rebuild validated periods, preserving optional labels and valid custom splits."""
    regular = raw["regular"] if isinstance(raw.get("regular"), dict) else {}
    compressed = raw["compressed"] if isinstance(raw.get("compressed"), dict) else {}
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
