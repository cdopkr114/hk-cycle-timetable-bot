"""Interpret PDF lesson cells and elective legends."""

from __future__ import annotations

import re
from typing import Any

from timetable_bells import BREAK_BANNER_RE
from timetable_electives import _canonical_group_label, _normalize_group_key


KNOWN_TEACHER_SKIP = frozenset({"ROOM", "RM", "VENUE", "TEACHER", "DAY", "PERIOD", "TIME", "ELECTIVE", "CLASS", "BREAK", "LUNCH"})
_ROOM_ATOM = (
    r"(?:[A-Z]{0,3}\d{3,4}[A-Z]?|[A-Z]{1,3}-\d{2,4}[A-Z]?|[GR]\d{2}[A-Z]?|"
    r"[A-Z]\.?LAB|LAB\d*|COMP\d*|MMLC\d*|PLGR|GYM|HALL|ART|MUS|LIB)"
)
COMMON_ROOM_RE = re.compile(rf"^{_ROOM_ATOM}(?:/{_ROOM_ATOM})*$", re.I)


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
            rooms: list[str] = []
            teachers: list[str] = []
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
