"""Read PDF tables, match page headers, stitch period rows and assemble a class template."""

from __future__ import annotations

import gc
import io
import re
from copy import deepcopy
from typing import Any

from hk_holidays import DEFAULT_SUBJECTS
from timetable_bells import (
    BREAK_BANNER_RE, NON_LESSON_RE, _FULLWIDTH_TRANS, _infer_grid_bell, _parse_period_range_and_time,
    _split_time_range_minutes, normalize_day_afternoons, normalize_time_range, parse_period_and_time,
)
from timetable_cells import _parse_elective_legend_table, _parse_lesson_cell
from timetable_electives import _normalize_group_key
from timetable_keys import (
    DAY_ALPHA_HEADER_RE, DAY_HEADER_RE, DAY_ROMAN_HEADER_RE, DAY_ZH_HEADER_RE,
    WEEKDAY_HEADER_PATTERNS, _extract_header_day_num, _extract_header_weekday_num,
)


MAX_PDF_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_PDF_PAGES = 3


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


_Table = list[list[str | None]]
_GridTable = tuple[_Table, dict[int, int], int]
_StitchedRow = tuple[int, str, dict[int, str]]


class _TableError(ValueError):
    """A malformed table that can be reported directly to the importer."""


def _find_header(table: _Table) -> tuple[dict[int, int], int]:
    for row_index, row in enumerate(table[:4]):
        above = table[row_index - 1] if row_index > 0 else None
        days = _detect_row_day_map(row, above_row=above)
        if len(days) >= 3:
            return days, row_index
    return {}, 0


def _identify_tables(tables: list[_Table]) -> tuple[list[_GridTable], set[int], dict[str, list[dict[str, str]]]]:
    groups: dict[str, list[dict[str, str]]] = {}
    grids: list[_GridTable] = []
    header_days: set[int] = set()
    for table in tables:
        if not table:
            continue
        days, header = _find_header(table) if len(table) >= 2 else ({}, 0)
        candidate = table
        if not days and len(table) >= 2:
            transposed = _maybe_transpose_day_rows_table(table)
            if transposed is not None:
                days, header = _find_header(transposed)
                if days:
                    candidate = transposed
        if not days and header_days and len(table) >= 2:
            first_day = max(header_days) + 1
            days, header = _continuation_header(table, first_day)
            if not days:
                transposed = _maybe_transpose_day_rows_table(table, min_days=1)
                if transposed is not None:
                    days, header = _continuation_header(transposed, first_day)
                    if days:
                        candidate = transposed
        if days:
            if len(set(days.values())) != len(days):
                raise _TableError("PDF 課表有重複的日期欄，請核對循環日或單雙週標題後再匯入。")
            grids.append((candidate, days, header))
            header_days.update(days.values())
            continue
        for group, options in _parse_elective_legend_table(table).items():
            bucket = groups.setdefault(group, [])
            for option in options:
                if option not in bucket:
                    bucket.append(option)
    return grids, header_days, groups


def _period_hints(table: _Table, day_col_map: dict[int, int], hdr_idx: int) -> tuple[bool, int]:
    first_day_col = min(day_col_map)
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
    return table_has_explicit_periods, typical_dur


_TIME_STRIP_RE = re.compile(
    r"(?:上午|下午)?\s*\d{1,2}[:.]\d{2}\s*(?:a\.?m\.?|p\.?m\.?)?"
    r"(?:\s*(?:[-~至到]|to)?\s*(?:上午|下午)?\s*\d{1,2}[:.]\d{2}\s*(?:a\.?m\.?|p\.?m\.?)?)?",
    re.I,
)
_ZERO_PERIOD_MARKER_RE = re.compile(
    r"^(?:(?:P|Period|第)\s*(?:0|零)\s*[節节]?|0\s*[節节]?)(?!\s*[-/]\s*\d)(?:\b|[\s:：]|$)",
    re.I,
)


def _is_uniform_banner_cells(cell_map: dict[int, str]) -> bool:
    if not cell_map:
        return True
    normalized = {re.sub(r"\s+", " ", txt).strip().lower() for txt in cell_map.values() if txt.strip()}
    return len(normalized) <= 1


def _is_zero_period_banner(meta_text: str, cell_map: dict[int, str], next_p: int) -> bool:
    norm_meta = (meta_text or "").translate(_FULLWIDTH_TRANS).strip()
    no_time = _TIME_STRIP_RE.sub(" ", norm_meta).strip().rstrip(":：").strip()
    if not _ZERO_PERIOD_MARKER_RE.match(no_time):
        return False
    if NON_LESSON_RE.search(norm_meta):
        return True
    if not cell_map or all(NON_LESSON_RE.search(c) for c in cell_map.values()):
        return True
    return next_p == 1 and _is_uniform_banner_cells(cell_map)


def _has_explicit_period_ahead(rows: list[list[str | None]], first_day_col: int, target_p: int) -> bool:
    for future_row in rows:
        if not future_row or not any(str(c or "").strip() for c in future_row):
            continue
        future_meta = "\n".join(str(c).strip() for c in future_row[:first_day_col] if c)
        fp, _, _, f_bad = _parse_period_range_and_time(future_meta)
        if not f_bad and fp == target_p:
            return True
    return False


def _stitch_rows(
    main_grid_tables: list[_GridTable], strict_periods: bool, warnings: list[str],
) -> tuple[list[_StitchedRow], dict[str, str], set[str]]:
    # Number vertical continuations after the same days, but restart at P1
    # for horizontal splits. A page boundary always ends a split cell.
    stitched_rows: list[_StitchedRow] = []
    regular_periods: dict[str, str] = {}
    conflicting_bell_periods: set[str] = set()
    last_period: dict[int, int] = {}
    for table, day_col_map, hdr_idx in main_grid_tables:
        first_day_col = min(day_col_map)
        next_p = max(last_period.get(d, 0) for d in day_col_map.values()) + 1
        last_raw_meta = ""
        can_stitch = False
        table_has_explicit_periods, typical_dur = _period_hints(table, day_col_map, hdr_idx)
        for row_idx, row in enumerate(table[hdr_idx + 1:], start=hdr_idx + 1):
            if not row or not any(str(c or "").strip() for c in row):
                continue
            if row == table[hdr_idx]:
                can_stitch = False
                continue
            meta_text = "\n".join(str(c).strip() for c in row[:first_day_col] if c)
            p_num, p_end, p_time, bad_explicit_p = _parse_period_range_and_time(meta_text)
            cell_map = {
                day: str(row[col]).strip() for col, day in day_col_map.items()
                if col < len(row) and row[col] and str(row[col]).strip()
            }
            if bad_explicit_p:
                if _is_zero_period_banner(meta_text, cell_map, next_p):
                    can_stitch = False
                    continue
                if strict_periods:
                    raise _TableError(f"PDF 課表出現無效節次編號（`{meta_text[:30]}`），僅支援 1–16 節。")
                warnings.append(f"已略過無效節次編號行（`{meta_text[:30]}`），請核對課表。")
                can_stitch = False
                continue
            if p_num is None and NON_LESSON_RE.search(meta_text):
                can_stitch = False
                continue
            if p_num is None and cell_map and all(NON_LESSON_RE.search(c) for c in cell_map.values()):
                can_stitch = False
                continue

            if p_num is None and (p_time or first_day_col == 0):
                # Skip unlabelled recess/lunch/homeroom banner rows without disturbing genuine lessons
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
                elif (
                    table_has_explicit_periods
                    and _is_uniform_banner_cells(cell_map)
                    and _has_explicit_period_ahead(table[row_idx + 1:], first_day_col, next_p)
                ):
                    can_stitch = False
                    continue
                # The same time range may reappear on a repeated or overlapping page.
                p_num = next((int(p) for p, t in regular_periods.items() if p_time and t == p_time), next_p)
                p_end = p_num
                if p_num > 16:
                    raise _TableError("PDF 課表自動辨識超過 16 節，請核對分頁或節次標題。")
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
    return stitched_rows, regular_periods, conflicting_bell_periods


def _lesson_grid(
    stitched_rows: list[_StitchedRow], elective_groups: dict[str, list[dict[str, str]]],
    homeroom: str, strict_periods: bool, warnings: list[str],
) -> tuple[dict[str, list[dict[str, Any]]], bool]:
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
                    raise _TableError(message + "請核對是否混入其他班別的課表。")
                if not conflict:
                    warnings.append(message + "重複節次只保留第一筆，請核對。")
                conflict = True

    grid: dict[str, list[dict[str, Any]]] = {
        dk: [bucket[p] for p in sorted(bucket.keys())]
        for dk, bucket in grid_by_day_period.items()
        if bucket
    }
    for lessons in grid.values():
        normalize_day_afternoons(lessons)
    return grid, conflict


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

    try:
        main_grid_tables, header_days, elective_groups = _identify_tables(tables)
        if not main_grid_tables or len(header_days) < 3:
            raise _TableError(
                "未能從 PDF 表格辨識出標準的 `Day 1–N` 或 `週一至週五` 課表欄（可能是掃描圖片 PDF、eClass 特殊排版或自製格式）。\n"
                "💡 建議改點 **「📋 AI Prompt」**（免費 AI 轉 JSON）：複製提示詞丟給任意免費 AI，10 秒轉成 JSON 後點 **「📥 貼課表 JSON」** 就能 100% 匯入！"
            )
        stitched_rows, regular_periods, conflicting_bell_periods = _stitch_rows(
            main_grid_tables, strict_periods, warnings,
        )
        grid, conflict = _lesson_grid(stitched_rows, elective_groups, homeroom, strict_periods, warnings)
    except _TableError as err:
        return {"ok": False, "confidence": "low", "warnings": warnings, "error": str(err), "template": {}}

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
    bell, bell_from_source = _infer_grid_bell(regular_periods, conflicting_bell_periods, max_period, preset_key, grid)
    if (regular_periods or conflicting_bell_periods) and not bell_from_source:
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


def _extract_ruled_table(table: Any) -> _Table:
    """Expand a lesson across the period rows covered by its physical PDF cell."""
    rows: _Table = table.extract()
    days, header = _find_header(rows)
    axis = 1  # PDF y coordinates are period boundaries when days are columns.
    if not days:
        rotated = _maybe_transpose_day_rows_table(rows)
        if rotated is None:
            return rows
        days, header = _find_header(rotated)
        if not days:
            return rows
        rows, axis = rotated, 0

    # pdfplumber returns None for the continuation of a rectangle, but also
    # for missing borders. Only trust an actual span within a single day.
    cells = [row.cells for row in table.rows]
    if axis == 0:
        cells = [list(col) for col in zip(*cells)]
    starts = [min(cell[axis] for cell in row if cell) for row in cells]
    ends = starts[1:] + [table.bbox[axis + 2]]
    day_axis = 1 - axis
    day_edges = sorted({cell[day_axis] for row in cells for cell in row if cell})
    day_edges.append(table.bbox[day_axis + 2])
    active: dict[int, tuple[float, str]] = {}
    for i in range(header + 1, len(rows)):
        meta = " ".join(x for x in rows[i][:min(days)] if x)
        number, time = parse_period_and_time(meta)
        if (number is None and not time) or NON_LESSON_RE.search(meta):
            # Teacher/room subrows without a period are stitched separately.
            continue
        for col in days:
            box = cells[i][col]
            if box is None:
                until, lesson = active.get(col, (0.0, ""))
                if lesson and until >= ends[i] and rows[i][col] is None:
                    rows[i][col] = lesson
                continue
            active.pop(col, None)
            text = (rows[i][col] or "").strip()
            if (text and box[axis + 2] > ends[i] and box[day_axis + 2] <= day_edges[col + 1]
                    and not NON_LESSON_RE.search(text)):
                active[col] = (box[axis + 2], text)
    return rows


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
                tables = [_extract_ruled_table(table) for table in page.find_tables()]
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
