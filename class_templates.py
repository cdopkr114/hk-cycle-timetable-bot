"""Class templates and private overrides shared by imports and publications."""
from __future__ import annotations

from domain_errors import ErrorCode, InputError

import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from hk_holidays import get_default_bell_schedule, merge_subject_metadata
from timetable_parser import _normalize_group_key, build_elective_option_entries, elective_slot_defaults

_TEMPLATE_FIELDS = (
    "class_name", "homeroom", "cycle_length", "bell_schedule", "bell_from_source",
    "subjects", "elective_groups", "grid", "source_track",
)


def _migrate_personal_lesson_edits(
    existing: Mapping[str, Any] | None,
    tpl: dict[str, Any],
    selected: dict[str, str],
) -> dict[str, dict[str, str]]:
    """Preserve personal elective room/teacher overrides within the same class/group, remapping reordered option IDs."""
    if not existing:
        return {}
    old_tpl = existing.get("raw_class_template") or {}
    old_edits = old_tpl.get("personal_lesson_edits")
    if not isinstance(old_edits, dict) or not old_edits:
        return {}
    elective_groups = tpl.get("elective_groups") or {}
    if not elective_groups or not selected:
        return {}
    norm_selected = {_normalize_group_key(k): str(v).strip().upper() for k, v in selected.items() if str(v).strip()}

    # Build option entry lists per normalized group so we match the exact identity rules of match_elective_choices
    old_group_entries: dict[str, list[dict[str, str]]] = {
        _normalize_group_key(str(gk_raw)): build_elective_option_entries(opts)
        for gk_raw, opts in (old_tpl.get("elective_groups") or {}).items()
    }
    new_group_entries: dict[str, list[dict[str, str]]] = {
        _normalize_group_key(str(gk_raw)): build_elective_option_entries(opts)
        for gk_raw, opts in elective_groups.items()
    }

    def _resolve_mapped_option_id(gk: str, old_opt_upper: str) -> str:
        old_entries = old_group_entries.get(gk) or []
        new_entries = new_group_entries.get(gk) or []
        old_ent = next((e for e in old_entries if e["option_id"].upper() == old_opt_upper), None)
        if old_ent is None or old_entries == new_entries:
            return old_opt_upper
        old_same_subject = [e for e in old_entries if e["subject"] == old_ent["subject"]]
        same_subject = [e for e in new_entries if e["subject"] == old_ent["subject"]]
        for keys in (("teacher", "room"), ("teacher",), ("room",)):
            if not any(old_ent[k] for k in keys):
                continue
            matches = [e for e in same_subject if all(e[k] == old_ent[k] for k in keys)]
            if len(matches) == 1:
                return matches[0]["option_id"].upper()
        if len(same_subject) == 1 and len(old_same_subject) == 1:
            return same_subject[0]["option_id"].upper()
        same_id = next((e for e in same_subject if e["option_id"].upper() == old_opt_upper), None)
        return same_id["option_id"].upper() if same_id is not None and len(old_same_subject) == 1 else ""

    old_slot_group: dict[str, str] = {}
    old_grid = old_tpl.get("grid") or {}
    old_group_keys = set(old_group_entries.keys())
    for dk, items in old_grid.items():
        for item in items or []:
            gk = _normalize_group_key(str(item.get("subject") or ""))
            if gk in old_group_keys:
                old_slot_group[f"{dk}:{int(item.get('period', -1))}"] = gk

    grid = tpl.get("grid") or tpl.get("cycle_days") or {}
    slot_to_info: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for dk, items in grid.items():
        for item in items or []:
            gk = _normalize_group_key(str(item.get("subject") or ""))
            if gk in norm_selected:
                slot_to_info[f"{dk}:{int(item.get('period', -1))}"] = (gk, norm_selected[gk], item)

    kept: dict[str, dict[str, str]] = {}
    for slot_key, edit in old_edits.items():
        if not isinstance(edit, dict):
            continue
        sk = str(slot_key)
        target_info = slot_to_info.get(sk)
        if not target_info:
            continue
        target_gk, expected_opt, slot = target_info
        prev_gk = old_slot_group.get(sk)
        if prev_gk is not None and prev_gk != target_gk:
            continue
        old_opt = str(edit.get("option") or "").strip().upper()
        mapped_opt = _resolve_mapped_option_id(target_gk, old_opt)
        if mapped_opt == expected_opt:
            kept[sk] = {
                "option": expected_opt,
                "teacher": str(edit.get("teacher") or ""),
                "room": str(edit.get("room") or ""),
            }
            inherit = edit.get("inherit")
            if inherit in ("teacher", "room"):
                options = new_group_entries.get(target_gk, [])
                option = next((e for e in options if e["option_id"].upper() == expected_opt), {})
                teacher, room, _ = elective_slot_defaults(slot, expected_opt, option)
                kept[sk]["inherit"] = inherit
                kept[sk][inherit] = teacher if inherit == "teacher" else room
    return kept


def _shared_grid(grid: Any) -> Any:
    """Only timetable fields can cross a sharing boundary, including legacy codes."""
    if not isinstance(grid, dict):
        return {}
    fields = ("period", "time", "subject", "teacher", "room", "room_override")
    return {
        day: [{key: deepcopy(item[key]) for key in fields if key in item}
              for item in lessons if isinstance(item, dict)]
        for day, lessons in grid.items() if isinstance(lessons, list)
    }


def shared_template(raw: dict[str, Any]) -> dict[str, Any]:
    # Older backups could contain both the class grid and a resolved personal
    # profile. Only the editable class fields belong in a public share.
    result = {key: deepcopy(raw[key]) for key in _TEMPLATE_FIELDS if key != "grid" and key in raw}
    result["grid"] = _shared_grid(raw.get("grid") or raw.get("cycle_days"))
    result["day_tips"] = {}
    return result


def strip_personal_template_fields(user: Mapping[str, Any]) -> dict[str, Any]:
    """
    Extract a clean, shareable B-side class template from a manager's user record.
    Never exposes personal selected electives, electives_summary, or personal day_tips.
    """
    raw_tpl = user.get("raw_class_template")
    if isinstance(raw_tpl, dict) and (
        any((raw_tpl.get("grid") or {}).values())
        or any((raw_tpl.get("cycle_days") or {}).values())
    ):
        tpl = shared_template(raw_tpl)
        # If template has no elective splits, reflect manager's latest visual edits from cycle_days
        if not tpl.get("elective_groups") and any((user.get("cycle_days") or {}).values()):
            tpl["grid"] = _shared_grid(user["cycle_days"])
            grid_day_nums = [int(k) for k in tpl["grid"].keys() if str(k).isdigit()]
            if grid_day_nums:
                tpl["cycle_length"] = max(int(tpl.get("cycle_length") or 0), max(grid_day_nums))
        if user.get("class_name"):
            tpl["class_name"] = str(user["class_name"]).strip()
        if user.get("homeroom"):
            tpl["homeroom"] = str(user["homeroom"]).strip()
        if user.get("bell_schedule"):
            tpl["bell_schedule"] = deepcopy(user["bell_schedule"])
            tpl["bell_from_source"] = True
        if user.get("subjects"):
            tpl["subjects"] = merge_subject_metadata(user["subjects"])
        return tpl

    cycle_days = user.get("cycle_days") or {}
    if not any(cycle_days.values()):
        raise InputError(ErrorCode.NO_LESSONS, "尚未匯入任何班別課表，無法發布班別同步範本。")
    day_nums = [int(k) for k in cycle_days.keys() if str(k).isdigit()]
    return {
        "class_name": str(user.get("class_name") or "").strip(),
        "homeroom": str(user.get("homeroom") or "").strip(),
        "cycle_length": max(day_nums, default=6),
        "bell_schedule": deepcopy(user.get("bell_schedule") or get_default_bell_schedule("hk_7p")),
        "bell_from_source": bool(user.get("bell_schedule")),
        "subjects": merge_subject_metadata(user.get("subjects")),
        "elective_groups": {},
        "grid": _shared_grid(cycle_days),
        "day_tips": {},
        "source_track": "managed_class",
    }
