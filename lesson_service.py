"""Save one lesson and its template and reminders in the same transaction."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal

from db import TimetableDB, atomic
from hk_holidays import matches_auto_tip
from models import Lesson, UserProfile
from profile_guard import editor_context
from timetable_parser import _normalize_group_key, build_elective_option_entries, elective_slot_defaults


def _normalize_subject_code(raw: str) -> str:
    txt = (raw or "").strip()
    if re.fullmatch(r"[A-Za-z0-9._/-]{1,12}", txt):
        return txt.upper()
    return txt


def _lesson_source(
    user: Mapping[str, Any] | None, day_num: int, period_num: int, lesson: Mapping[str, Any],
) -> tuple[Any, ...]:
    # Two sections can share the same displayed room and teacher for one day.
    # Bind this editor to its own section, leaving unrelated lessons editable.
    raw = (user or {}).get("raw_class_template") or {}
    rows = (raw.get("grid") or {}).get(str(day_num)) or []
    slot: Mapping[str, Any] = next((it for it in rows if int(it.get("period", -1)) == period_num), {})
    group = _normalize_group_key(str(slot.get("subject") or ""))
    selected = raw.get("selected_electives") or {}
    choice = next((v for k, v in selected.items() if _normalize_group_key(k) == group), None)
    return editor_context(user), lesson, slot, choice


def _elective_update(
    raw_tpl: dict[str, Any], slot: dict[str, Any], key: str, new_entry: Lesson,
) -> dict[str, Any] | None:
    """Keep the group placeholder when only editing the chosen elective's teacher or room."""
    group = _normalize_group_key(str(slot.get("subject") or ""))
    groups = raw_tpl.get("elective_groups") or {}
    options = next((v for k, v in groups.items() if _normalize_group_key(k) == group), None)
    if options is None:
        return None
    selected = raw_tpl.get("selected_electives") or {}
    matched_sel = next((str(v) for k, v in selected.items() if _normalize_group_key(k) == group), "")
    matched_entry = next(
        (e for e in build_elective_option_entries(options) if e["option_id"].upper() == matched_sel.upper()),
        None,
    )
    subject = matched_entry["subject"] if matched_entry is not None else matched_sel.split("#", 1)[0]
    if not subject.strip() or str(new_entry.get("subject") or "").strip().upper() != subject.strip().upper():
        return None

    tpl_copy = dict(raw_tpl)
    edits = dict(raw_tpl.get("personal_lesson_edits") or {})
    teacher, room, special = elective_slot_defaults(slot, matched_sel, matched_entry or {})
    # Keep the displayed row in sync immediately when the user restores
    # the inherited special room, even before the next class publication.
    if special and new_entry.get("room") == room:
        new_entry["note"] = f"特例課室 {room}"
    # Keep both values for older readers. Only the marked field follows
    # the class, so an explicitly cleared value can remain empty.
    actual = {field: new_entry.get(field) or "" for field in ("teacher", "room")}
    same_teacher = actual["teacher"] == teacher
    same_room = actual["room"] == room
    if same_teacher and same_room:
        edits.pop(key, None)
    else:
        edits[key] = {"option": matched_sel, **actual}
        if same_teacher or same_room:
            edits[key]["inherit"] = "teacher" if same_teacher else "room"
    if edits:
        tpl_copy["personal_lesson_edits"] = edits
    else:
        tpl_copy.pop("personal_lesson_edits", None)
    return tpl_copy


def _sync_raw_template_lesson(
    user: Mapping[str, Any],
    day_key: str,
    period_num: int,
    new_entry: Lesson | None,
    *,
    is_manager: bool = False,
) -> dict[str, Any] | None:
    """Keep raw_class_template['grid'] in sync with manual edits (including elective slots replaced by a manager or cleared)."""
    # is_manager remains accepted for older callers. Both roles use the same slot rules.
    raw_tpl = user.get("raw_class_template")
    if not isinstance(raw_tpl, dict) or not isinstance(raw_tpl.get("grid"), dict):
        return None
    grid_copy = {str(k): v for k, v in raw_tpl["grid"].items()}
    day_rows = list(grid_copy.get(day_key, []))
    idx = next((i for i, it in enumerate(day_rows) if int(it.get("period", -1)) == period_num), None)
    if idx is not None and new_entry is not None:
        elective = _elective_update(raw_tpl, day_rows[idx], f"{day_key}:{period_num}", new_entry)
        if elective is not None:
            return elective
    tpl_copy = dict(raw_tpl)
    if raw_tpl.get("personal_lesson_edits"):
        edits = dict(raw_tpl["personal_lesson_edits"])
        edits.pop(f"{day_key}:{period_num}", None)
        tpl_copy["personal_lesson_edits"] = edits
    if new_entry is None:
        if idx is None:
            return None
        day_rows.pop(idx)
        if day_rows:
            grid_copy[day_key] = day_rows
        else:
            grid_copy.pop(day_key, None)
    else:
        entry_copy = dict(new_entry)
        if idx is not None:
            day_rows[idx] = entry_copy
        else:
            day_rows.append(entry_copy)
        day_rows.sort(key=lambda x: int(x.get("period", 0)))
        grid_copy[day_key] = day_rows
    if new_entry is not None:
        tpl_copy["cycle_length"] = max(int(tpl_copy.get("cycle_length") or 0), int(day_key),
                                       max((int(k) for k in grid_copy if k.isdecimal()), default=1))
    tpl_copy["grid"] = grid_copy
    return tpl_copy


def _make_lesson(
    user: UserProfile, period: int, current: Mapping[str, Any], subject: str, teacher: str, room: str,
) -> Lesson:
    bells = ((user.get("bell_schedule") or {}).get("regular") or {}).get("periods") or {}
    code = _normalize_subject_code(subject)
    note = str(current.get("note") or "")
    if note.startswith(("特例課室 ", "特例课室 ")) and (
        code != str(current.get("subject") or "") or room != str(current.get("room") or "")
    ):
        note = ""
    return {
        "period": period,
        "time": str(bells.get(str(period)) or current.get("time") or ""),
        "subject": code,
        "teacher": teacher,
        "room": room,
        "note": note,
    }


@atomic
def save_lesson(
    db: TimetableDB, user_id: str, *, day_num: int, period_num: int,
    subject: str, teacher: str, room: str, source: tuple[Any, ...], add_only: bool,
) -> Lesson | Literal["missing", "stale", "occupied", "unchanged", "empty", "deleted"]:
    """Return the saved row or a reason there is no row to display.

    An add form reserves no period. An edit form is bound to the displayed
    lesson and elective section, but independent changes on the day are fine.
    """
    user = db.get_user(user_id)
    if user is None:
        return "missing"
    day_key = str(day_num)
    days = dict(user.get("cycle_days") or {})
    previous = days.get(day_key, [])
    idx = next((i for i, it in enumerate(previous) if int(it.get("period", -1)) == period_num), None)
    current: Mapping[str, Any] = {}
    if idx is not None:
        current = previous[idx]
    if add_only:
        if source != editor_context(user):
            return "stale"
        if idx is not None:
            return "occupied"
    elif source != _lesson_source(user, day_num, period_num, current):
        return "stale"

    # Confirming a preview must not turn inherited values into personal overrides.
    if idx is not None and (subject, teacher, room) == tuple(
        str(current.get(field) or "") for field in ("subject", "teacher", "room")
    ):
        return "unchanged"

    rows = list(previous)
    if not subject:
        if idx is None:
            return "empty"
        rows.pop(idx)
        entry = None
    else:
        entry = _make_lesson(user, period_num, current, subject, teacher, room)
        if idx is None:
            rows.append(entry)
        else:
            rows[idx] = entry
        rows.sort(key=lambda row: int(row["period"]))
    if rows:
        days[day_key] = rows
    else:
        days.pop(day_key, None)

    tips = user.get("day_tips") or {}
    updated_tips = None
    if matches_auto_tip(str(tips.get(day_key) or ""), previous):
        updated_tips = dict(tips)
        updated_tips.pop(day_key, None)
    template = _sync_raw_template_lesson(user, day_key, period_num, entry)
    db.upsert_user(user_id, cycle_days=days, day_tips=updated_tips, raw_class_template=template)
    return entry if entry is not None else "deleted"
