#!/usr/bin/env python3
"""
class_sync_service.py
Decoupled pure-Python B2C2B campus timetable synchronization service.
Contains ZERO Discord imports so any delivery adapter (Discord Bot, Web Portal,
REST API, CLI) can share the same class management, elective-preserving sync,
class-wide typhoon calibration broadcast, aggregate metrics, and portable pack format.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Mapping
from copy import deepcopy
from datetime import date
from typing import Any

from calendar_rules import calibration_cycle_length, format_date_spans
from db import TimetableDB, atomic
from hk_holidays import (
    DEFAULT_SUBJECTS,
    matches_auto_tip,
    get_default_bell_schedule,
    merge_subject_metadata,
)
from json_import import load_import_json
from profile_guard import STALE_FORM, timetable_revision
from ssrf_guard import SSRFBlockedError, validate_public_https_url
from timetable_parser import (
    _normalize_group_key,
    build_elective_option_entries,
    elective_slot_defaults,
    match_elective_choices,
    parse_ai_json_timetable,
    resolve_template_with_electives,
)

CLASS_PACK_SCHEMA_VERSION = "b2c2b_class_pack_v1"
_MAX_CLASS_PACK_BYTES = 512 * 1024
_TEMPLATE_FIELDS = (
    "class_name", "homeroom", "cycle_length", "bell_schedule", "bell_from_source",
    "subjects", "elective_groups", "grid", "source_track",
)


def _minimal_custom_subjects(subjects: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only subject metadata that adds to or customizes DEFAULT_SUBJECTS (prevents pack size bloat)."""
    if not isinstance(subjects, dict):
        return {}
    custom: dict[str, Any] = {}
    for k, v in subjects.items():
        if not isinstance(v, dict):
            continue
        default = DEFAULT_SUBJECTS.get(str(k).upper())
        if default is None or v.get("name") != default.get("name") or v.get("emoji") != default.get("emoji"):
            custom[str(k)] = deepcopy(v)
    return custom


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


def _serialize_class_pack_bounded(pack: dict[str, Any]) -> str:
    """Serialize portable class pack JSON (pretty when small, compact if needed, strictly <= 512 KB)."""
    pretty = json.dumps(pack, ensure_ascii=False, indent=2)
    if len(pretty.encode("utf-8")) <= _MAX_CLASS_PACK_BYTES:
        return pretty
    compact = json.dumps(pack, ensure_ascii=False, separators=(",", ":"))
    if len(compact.encode("utf-8")) > _MAX_CLASS_PACK_BYTES:
        raise ValueError("班別部署包超過 512 KB 上限，請先精簡備註或欄位後再匯出。")
    return compact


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


def strip_personal_template_fields(user: dict[str, Any]) -> dict[str, Any]:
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
        raise ValueError("尚未匯入任何班別課表，無法發布班別同步範本。")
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


def _calendar_changed(db: TimetableDB, previous: str | None, current: str | None) -> bool:
    """Editing a shared school's holidays forks the row but keeps its identity."""
    def origin(key: str | None) -> str:
        if key and key.startswith("fork-"):
            config = (db.get_school(key) or {}).get("offline_config") or {}
            return config.get("_calendar_origin") or key
        return key or ""

    return previous != current and origin(previous) != origin(current)


def _bind_member(db: TimetableDB, uid: str, cls: dict[str, Any], **kwargs: Any) -> None:
    if not db.bind_user_to_managed_class(uid, cls["class_id"], int(cls["version"]), **kwargs):
        raise RuntimeError("Class or user disappeared during synchronization")


@atomic
def sync_member_to_class(
    db: TimetableDB,
    user_id: str | int,
    cls: dict[str, Any],
    *,
    force_apply_calibration: bool = False,
    bump_join_count: bool = False,
    calibration_only: bool = False,
    only_if_outdated: bool = False,
    preview_changes: bool = False,
    default_language: str | None = None,
) -> dict[str, Any] | None:
    """
    Sync a single student profile to the latest managed class version while preserving:
    - personal elective selections
    - custom non-auto day reminders
    - interface language & nightly DM push settings
    - explicit personal calibration overrides (unless force_apply_calibration=True or school/class changed)
    """
    uid = str(user_id)
    existing = db.get_user(uid)
    # A queued refresh may run after a newer publication, a class switch or deletion.
    # Only the explicit join/import paths may create a profile or change membership.
    current = db.get_managed_class(cls["class_id"])
    if current is None or (
        not bump_join_count and (not existing or existing.get("managed_class_id") != current["class_id"])
    ):
        return None
    cls = current
    if (
        only_if_outdated
        and not bump_join_count
        and existing is not None
        and int(existing.get("synced_class_version") or 0) >= int(cls["version"])
    ):
        return {
            "user": existing,
            "selected_electives": {},
            "needs_picker": False,
            "preserved_personal_cal": False,
            "skipped": True,
        }

    target_school = str(cls.get("school_key") or "").strip()
    existing_school = str((existing or {}).get("school_key") or "").strip()
    school_changed = existing is not None and _calendar_changed(db, existing_school, target_school)
    class_changed = existing is not None and str(existing.get("managed_class_id") or "").upper() != str(cls["class_id"]).upper()

    # Smart calibration inheritance (reset stale personal override on school/class switch; respect explicit personal_cleared)
    cls_cal = cls.get("class_calibration")
    preserved_personal_cal = False
    cal_kwargs: dict[str, Any] = {}
    existing_cal = (existing or {}).get("calibration")
    existing_src = str((existing or {}).get("calibration_source") or "personal")
    if (
        not force_apply_calibration
        and not school_changed
        and not class_changed
        and existing is not None
        and existing_src == "personal_cleared"
        and cls_cal is not None
    ):
        preserved_personal_cal = True
        cal_kwargs = {"calibration": None, "clear_calibration": True, "calibration_source": "personal_cleared"}
        next_cal_source = "personal_cleared"
    elif (
        force_apply_calibration
        or existing is None
        or school_changed
        or class_changed
        or existing_src == "class"
        or existing_cal is None
    ):
        if cls_cal is not None:
            cal_kwargs = {"calibration": deepcopy(cls_cal), "clear_calibration": False, "calibration_source": "class"}
            next_cal_source = "class"
        else:
            cal_kwargs = {"calibration": None, "clear_calibration": True, "calibration_source": "personal"}
            next_cal_source = "personal"
    else:
        preserved_personal_cal = True
        next_cal_source = existing_src
        cal_kwargs = {"calibration_source": existing_src}

    selected: dict[str, str] = {}
    if (calibration_only and existing and not school_changed
            and existing["synced_class_version"] == cls["version"] - 1):
        if not preserved_personal_cal:
            db.update_user_calibration(uid, cls_cal, source=next_cal_source)
    else:
        tpl = shared_template(cls.get("template") or {})
        raw_grid = tpl.get("grid") if isinstance(tpl.get("grid"), dict) else tpl.get("cycle_days")
        if not isinstance(raw_grid, dict) or not any(
            isinstance(item, dict) and str(item.get("subject") or "").strip()
            for lessons in raw_grid.values()
            if isinstance(lessons, list)
            for item in lessons
        ):
            raise ValueError("託管班別課表範本已損毀或為空，已中止同步以保護成員現有課表。")
        elective_groups = tpl.get("elective_groups") or {}
        unconfirmed: set[str] = set()
        selected = match_elective_choices(elective_groups, existing, unconfirmed=unconfirmed)
        personal_edits = (
            _migrate_personal_lesson_edits(existing, tpl, selected)
            if (not school_changed and not class_changed)
            else {}
        )
        if personal_edits:
            tpl["personal_lesson_edits"] = personal_edits
        resolved = resolve_template_with_electives(tpl, selected)
        if preview_changes and existing:
            def slots(days: dict[str, Any]) -> dict[tuple[int, int], tuple[str, ...]]:
                return {(int(day), int(item["period"])): tuple(str(item.get(k) or "")
                        for k in ("subject", "teacher", "room"))
                        for day, lessons in days.items() for item in lessons}
            before = slots(existing.get("cycle_days") or {})
            after = slots(resolved["cycle_days"])
            changed = [f"Day {d} P{p}" for d, p in sorted(before.keys() | after.keys())
                       if before.get((d, p)) != after.get((d, p))]
            if changed:
                return {"conflicts": changed, "version": cls["version"]}
        stored_tpl = {**tpl, "selected_electives": selected} if elective_groups else tpl
        if unconfirmed or (selected and school_changed):
            stored_tpl["electives_pending"] = True
        # Class ID and version can be identical after leaving and rejoining.
        # Keep the membership marker private and stable across regular syncs.
        previous_tpl = (existing or {}).get("raw_class_template") or {}
        nonce = None if class_changed else previous_tpl.get("import_nonce")
        stored_tpl["import_nonce"] = nonce or secrets.token_urlsafe(12)
        merged_tips = dict(resolved["day_tips"])
        if existing:
            old_days = existing.get("cycle_days") or {}
            for dk, old_tip in (existing.get("day_tips") or {}).items():
                tip_clean = str(old_tip or "").strip()
                if tip_clean and not matches_auto_tip(tip_clean, old_days.get(str(dk)) or []):
                    merged_tips[str(dk)] = tip_clean
        upsert_extra: dict[str, Any] = {}
        if existing is None and default_language:
            upsert_extra["language"] = default_language
        db.upsert_user(
            uid,
            school_key=target_school,
            class_name=resolved["class_name"],
            homeroom=resolved["homeroom"],
            electives_summary=resolved["electives_summary"],
            bell_schedule=resolved["bell_schedule"],
            subjects=resolved["subjects"],
            cycle_days=resolved["cycle_days"],
            raw_class_template=stored_tpl,
            day_tips=merged_tips,
            **cal_kwargs,
            **upsert_extra,
        )
    _bind_member(db, uid, cls, bump_join_count=bump_join_count, calibration_source=next_cal_source)
    refreshed = db.get_user(uid)
    return {
        "user": refreshed,
        "selected_electives": selected,
        "needs_elective_picker": bool(selected),
        "preserved_personal_cal": preserved_personal_cal,
    }


@atomic
def sync_all_class_members(
    db: TimetableDB,
    class_id: str,
    *,
    force_apply_calibration: bool = False,
    exclude_user_id: str | int | None = None,
    calibration_only: bool = False,
) -> dict[str, int]:
    """Propagate the latest version of *class_id* to every synced member (optionally excluding the manager)."""
    cls = db.get_managed_class(class_id)
    if cls is None:
        return {"synced": 0, "preserved_personal_cal": 0}
    excl = str(exclude_user_id) if exclude_user_id is not None else ""
    member_ids = db.get_managed_class_member_ids(class_id)
    synced = 0
    preserved = 0
    for mid in member_ids:
        if excl and str(mid) == excl:
            continue
        res = sync_member_to_class(
            db,
            mid,
            cls,
            force_apply_calibration=force_apply_calibration,
            calibration_only=calibration_only,
        )
        if res is None:
            continue
        synced += 1
        if res["preserved_personal_cal"]:
            preserved += 1
    return {"synced": synced, "preserved_personal_cal": preserved}


@atomic
def publish_current_draft(
    db: TimetableDB, user_id: str, class_id: str | None, revision: bytes, note: str,
    *, expected_version: int | None = None,
) -> dict[str, Any]:
    """A stale create request must never become an update of an existing class."""
    if revision != timetable_revision(db.get_user(user_id)):
        raise ValueError(STALE_FORM)
    if class_id and expected_version is not None:
        current = db.get_managed_class(class_id)
        if not current or current["version"] != expected_version or current["manager_user_id"] != user_id:
            raise ValueError(STALE_FORM)
        manager = db.get_user(user_id) or {}
        if ((manager.get("school_key") or "") == (current.get("school_key") or "")
                and (not note or note == current.get("last_change_note"))
                and strip_personal_template_fields(manager) == shared_template(current["template"])):
            return {"unchanged": True, "class": current}
    if not class_id and (
        db.list_managed_classes_by_manager(user_id) or (db.get_user(user_id) or {}).get("managed_class_id")
    ):
        raise ValueError(STALE_FORM)
    return publish_class_from_manager(db, user_id, class_id=class_id, change_note=note)


@atomic
def publish_current_calibration(
    db: TimetableDB, user_id: str, class_id: str, version: int | None, calibration: dict[str, Any] | None,
) -> dict[str, Any]:
    """Use the same transaction for the version check and class-wide update."""
    current = db.get_managed_class(class_id)
    if not current or current["version"] != version:
        raise ValueError(STALE_FORM)
    return publish_class_calibration(db, user_id, class_id, calibration)


@atomic
def publish_class_from_manager(
    db: TimetableDB,
    manager_user_id: str | int,
    *,
    class_id: str | None = None,
    change_note: str = "",
) -> dict[str, Any]:
    """
    Create a new managed class (v1) or publish a new version (vN+1) from the manager's
    current school & timetable, immediately syncing all joined classmates.
    """
    uid = str(manager_user_id)
    manager = db.get_user(uid)
    if manager is None:
        raise ValueError("尚未建立個人課表，請先透過 `/setup` 綁定校曆與課表。")
    template = strip_personal_template_fields(manager)
    school_key = manager.get("school_key") or None
    school = db.get_school(school_key) if school_key else None
    school_name = (school or {}).get("name") or (school or {}).get("short_name") or ""
    clean_note = str(change_note or "").strip()[:160]

    if not class_id:
        existing_list = db.list_managed_classes_by_manager(uid)
        if existing_list:
            class_id = existing_list[0]["class_id"]

    if not class_id:
        cls = db.create_managed_class(
            uid,
            school_key=school_key,
            school_name=school_name,
            class_name=template.get("class_name", ""),
            homeroom=template.get("homeroom", ""),
            template=template,
            class_calibration=manager.get("calibration"),
            last_change_note=clean_note or "初始班別課表已發布",
        )
        _bind_member(
            db, uid, cls,
            bump_join_count=True,
            calibration_source=("class" if manager.get("calibration") else "personal"),
        )
        return {
            "created": True,
            "class": db.get_managed_class(cls["class_id"]),
            "synced_members": 1,
            "preserved_personal_cal": 0,
        }

    existing_cls = db.get_managed_class(class_id)
    if existing_cls is None:
        raise ValueError("找不到指定的託管班別。")
    if str(existing_cls["manager_user_id"]) != uid:
        raise PermissionError("只有班別管理者可以發布班別更新。")

    school_changed = _calendar_changed(db, existing_cls.get("school_key"), school_key)
    upd_kwargs: dict[str, Any] = {
        "school_key": school_key,
        "school_name": school_name,
        "class_name": template.get("class_name", ""),
        "homeroom": template.get("homeroom", ""),
        "template": template,
        "last_change_note": clean_note or f"班別課表已更新至 v{int(existing_cls['version']) + 1}",
        "bump_version": True,
    }
    if school_changed:
        # Reset/replace old school's class calibration so it cannot bleed onto the new school
        upd_kwargs["class_calibration"] = deepcopy(manager.get("calibration"))

    updated = db.update_managed_class(class_id, uid, **upd_kwargs)
    if updated is None:
        raise PermissionError("只有班別管理者可以發布班別更新。")
    # Ensure manager stays attached as a member so counts remain accurate
    _bind_member(
        db, uid, updated,
        bump_join_count=False,
        calibration_source=("class" if updated.get("class_calibration") is not None and school_changed else None),
    )
    sync_stats = sync_all_class_members(db, class_id, exclude_user_id=uid)
    return {
        "created": False,
        "class": updated,
        "synced_members": sync_stats["synced"] + 1,
        "synced_students": sync_stats["synced"],
        "preserved_personal_cal": sync_stats["preserved_personal_cal"],
    }


@atomic
def publish_class_calibration(
    db: TimetableDB,
    manager_user_id: str | int,
    class_id: str,
    calibration: dict[str, Any] | None,
    *,
    change_note: str = "",
) -> dict[str, Any]:
    """Broadcast a class-wide typhoon/rainstorm calibration (or reset) to all members without overwriting manager's unpushed edits."""
    uid = str(manager_user_id)
    existing_cls = db.get_managed_class(class_id)
    if existing_cls is None:
        raise ValueError("找不到指定的託管班別。")
    if str(existing_cls["manager_user_id"]) != uid:
        raise PermissionError("只有班別管理者可以發布全班校準。")

    cls_school = db.get_school(existing_cls["school_key"]) if existing_cls.get("school_key") else None
    cls_mode = (cls_school or {}).get("calendar_mode", "offline")
    cls_off = (cls_school or {}).get("offline_config") or {}
    cls_tpl = existing_cls.get("template") or {}
    cls_len = calibration_cycle_length(cls_school, cls_tpl.get("grid") or {}, cls_tpl)
    validated_cal = _validate_class_calibration(
        calibration,
        default_length=cls_len,
        calendar_mode=cls_mode,
        has_anchor_week=bool(cls_off.get("anchor_week")),
    )
    stored_cal: dict[str, Any] | None = None
    if calibration is not None and validated_cal is not None:
        stored_cal = {"cycle_length": validated_cal["cycle_length"]}
        if "anchor_date" in calibration or validated_cal.get("anchor_date"):
            stored_cal["anchor_date"] = validated_cal["anchor_date"]
        if "anchor_day" in calibration or validated_cal.get("anchor_day") is not None:
            stored_cal["anchor_day"] = validated_cal["anchor_day"]
        if validated_cal.get("anchor_week"):
            stored_cal["anchor_week"] = validated_cal["anchor_week"]
        if "suspended_dates" in calibration or validated_cal.get("suspended_dates"):
            stored_cal["suspended_dates"] = list(validated_cal["suspended_dates"])
        if "note" in calibration or validated_cal.get("note"):
            stored_cal["note"] = validated_cal["note"]

    note = str(change_note or "").strip()[:160]
    if not note:
        if validated_cal is None:
            note = "已清除班別校準，個人設定仍然有效"
        elif validated_cal.get("anchor_week"):
            note = f"全班統一校準：{validated_cal.get('anchor_date')} 起為 Week {validated_cal.get('anchor_week')}"
        elif validated_cal.get("anchor_day"):
            note = f"全班統一校準：{validated_cal.get('anchor_date')} 起為 Day {validated_cal.get('anchor_day')}"
        else:
            susp = list(validated_cal.get("suspended_dates") or [])
            span = format_date_spans(susp)
            note = f"全班特別停課標記：{span}" if span else "全班停課標記已更新"
        if validated_cal and validated_cal.get("anchor_day") and validated_cal.get("suspended_dates"):
            dates = validated_cal["suspended_dates"]
            span = format_date_spans(dates)
            note += " · 停課 " + (span if len(span) < 90 else str(len(dates)) + " 天")

    updated = db.update_managed_class(
        class_id,
        uid,
        class_calibration=deepcopy(stored_cal) if stored_cal is not None else None,
        last_change_note=note,
        bump_version=True,
    )
    if updated is None:
        raise PermissionError("只有班別管理者可以發布全班校準。")

    # Apply to manager whenever manager is still on the same logical school (including same-origin fork-*)
    manager = db.get_user(uid)
    manager_applied = bool(manager and not _calendar_changed(db, manager.get("school_key"), updated.get("school_key")))
    if manager_applied:
        db.update_user_calibration(uid, stored_cal, source="class" if stored_cal is not None else "personal")
    _bind_member(db, uid, updated)
    sync_stats = sync_all_class_members(db, class_id, exclude_user_id=uid, calibration_only=True)
    return {
        "class": updated,
        "synced_members": sync_stats["synced"] + (1 if manager_applied else 0),
        "synced_students": sync_stats["synced"],
        "preserved_personal_cal": sync_stats["preserved_personal_cal"],
    }


@atomic
def join_managed_class(
    db: TimetableDB,
    user_id: str | int,
    raw_join_code: str,
    *,
    expected_class: tuple[str, int] | None = None,
    default_language: str | None = None,
) -> dict[str, Any] | None:
    """Join a B2C2B managed class using its CLS-XXXXXX join code."""
    uid = str(user_id)
    cls = db.get_managed_class_by_join_code(raw_join_code)
    if cls is None or (expected_class and (cls["class_id"], cls["version"]) != expected_class):
        return None
    own_classes = db.list_managed_classes_by_manager(uid)
    if own_classes and all(str(c["class_id"]).upper() != str(cls["class_id"]).upper() for c in own_classes):
        raise ValueError("你目前已管理自己的託管班別，請先在 `/class` 解散現有班別後再加入其他班別。")
    existing = db.get_user(uid)
    already_in = bool(existing and str(existing.get("managed_class_id") or "").upper() == str(cls["class_id"]).upper())
    if own_classes and already_in:
        # A manager submitting their own code must not overwrite unpublished edits.
        return {"class": cls, "user": existing, "needs_elective_picker": False,
                "template": shared_template(cls.get("template") or {}), "already_member": True}
    sync_res = sync_member_to_class(
        db,
        uid,
        cls,
        bump_join_count=True,
        default_language=default_language,
    )
    if sync_res is None:
        return None
    refreshed_cls = db.get_managed_class(cls["class_id"]) or cls
    return {
        "class": refreshed_cls,
        "user": sync_res["user"],
        "needs_elective_picker": sync_res["needs_elective_picker"],
        "template": shared_template(cls.get("template") or {}),
        "already_member": already_in,
    }


def leave_managed_class_keep_personal(
    db: TimetableDB, user_id: str | int, *, expected_class_id: str | None = None
) -> bool:
    """Detach a non-manager student from their managed class while keeping their full personal timetable."""
    return db.leave_managed_class(user_id, expected_class_id=expected_class_id)


def get_class_deployment_metrics(db: TimetableDB, class_id: str) -> dict[str, Any] | None:
    """Return aggregate, zero-PII deployment metrics for a managed class."""
    cls = db.get_managed_class(class_id)
    if cls is None:
        return None
    active_members = db.count_managed_class_members(class_id)
    school = db.get_school(cls["school_key"]) if cls.get("school_key") else None
    return {
        "class_id": cls["class_id"],
        "join_code": cls["join_code"],
        "version": int(cls["version"]),
        "school_key": cls.get("school_key") or "",
        "school_name": (school or {}).get("name") or cls.get("school_name") or "",
        "calendar_mode": (school or {}).get("calendar_mode", "offline"),
        "class_name": cls.get("class_name") or "",
        "homeroom": cls.get("homeroom") or "",
        "active_members": active_members,
        "avoided_duplicate_setups": max(0, active_members - 1),
        "total_joins": int(cls.get("join_count") or 0),
        "sync_push_count": int(cls.get("sync_push_count") or 0),
        "query_count": int(cls.get("query_count") or 0),
        "has_class_calibration": cls.get("class_calibration") is not None,
        "class_calibration": deepcopy(cls.get("class_calibration")),
        "last_change_note": cls.get("last_change_note") or "",
        "updated_at": cls.get("updated_at") or "",
    }


@atomic
def export_class_pack_json(
    db: TimetableDB,
    class_id: str,
    manager_user_id: str | int,
) -> str:
    """Export a zero-PII, portable b2c2b_class_pack_v1 JSON bundle for self-hosted/school reuse."""
    uid = str(manager_user_id)
    cls = db.get_managed_class(class_id)
    if cls is None:
        raise ValueError("找不到指定的託管班別。")
    if str(cls["manager_user_id"]) != uid:
        raise PermissionError("只有班別管理者可以匯出班別部署包。")

    tpl = shared_template(cls.get("template") or {})
    tpl["subjects"] = _minimal_custom_subjects(tpl.get("subjects"))

    school_key = str(cls.get("school_key") or "").strip()
    school = db.get_school(school_key) if school_key else None
    if school_key and school is None:
        raise ValueError("班別綁定的學校校曆已不存在，請重新連結校曆後再匯出部署包。")
    school_payload: dict[str, Any] = {}
    if school is not None:
        off_cfg = _validate_offline_config(school.get("offline_config") or {})
        s_mode = school.get("calendar_mode") or "offline"
        eff_cycle_len = calibration_cycle_length(school, tpl.get("grid") or {}, tpl)
        if "cycle_length" in off_cfg:
            off_cfg["cycle_length"] = eff_cycle_len
        school_payload = {
            "name": school.get("name") or "",
            "short_name": school.get("short_name") or "",
            "calendar_mode": s_mode,
            "cycle_length": eff_cycle_len,
            "calendar_page_url": school.get("calendar_page_url") or "",
            "cycle_ics_url": school.get("cycle_ics_url") or "",
            "events_ics_url": school.get("events_ics_url") or "",
            "offline_config": off_cfg,
        }
        # Preserve cached snapshot / static school calendar data across export/import
        if s_mode == "snapshot" or (
            not school.get("cycle_ics_url") and (
                school.get("cache_cycle_days") or (school.get("cache_events") and not school.get("events_ics_url"))
            )
        ):
            # Apply the same structural and size limits in both directions.
            # A truncated pack could silently omit an exam or a suspension.
            dates, ranges = _validate_snapshot_cache(
                {"cycle_days": school["cache_cycle_days"], "event_ranges": school["cache_events"]},
                calendar_mode=s_mode,
                cycle_length=eff_cycle_len,
            )
            school_payload["snapshot_cache"] = {"cycle_days": dates, "event_ranges": ranges}

    pack = {
        "schema_version": CLASS_PACK_SCHEMA_VERSION,
        "school": school_payload,
        "template": tpl,
        "class_calibration": deepcopy(cls.get("class_calibration")),
    }
    return _serialize_class_pack_bounded(pack)


def _parse_iso_date_strict(raw_val: Any, field_name: str) -> str:
    if not isinstance(raw_val, str):
        raise ValueError(f"`{field_name}` 必須是 YYYY-MM-DD 字串。")
    s = raw_val.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise ValueError(f"`{field_name}` 日期格式必須為 YYYY-MM-DD。")
    try:
        date.fromisoformat(s)
    except ValueError as err:
        raise ValueError(f"`{field_name}` 包含無效日期：{s}") from err
    return s


def _validate_class_calibration(
    raw_cal: Any,
    *,
    default_length: int = 6,
    calendar_mode: str | None = None,
    has_anchor_week: bool = False,
) -> dict[str, Any] | None:
    if raw_cal is None:
        return None
    if not isinstance(raw_cal, dict):
        raise ValueError("`class_calibration` 必須是 JSON 物件或 null。")
    out: dict[str, Any] = {}
    raw_ad = raw_cal.get("anchor_date", "")
    if raw_ad in (None, ""):
        out["anchor_date"] = ""
    else:
        out["anchor_date"] = _parse_iso_date_strict(raw_ad, "class_calibration.anchor_date")

    raw_day = raw_cal.get("anchor_day")
    if raw_day is None:
        out["anchor_day"] = None
    elif isinstance(raw_day, bool) or not isinstance(raw_day, int) or not (1 <= raw_day <= 14):
        raise ValueError("`class_calibration.anchor_day` 必須是 1 到 14 的整數或 null。")
    else:
        out["anchor_day"] = raw_day

    raw_week = raw_cal.get("anchor_week")
    if raw_week is not None and raw_week != "":
        if not isinstance(raw_week, str) or raw_week.strip().upper() not in ("A", "B"):
            raise ValueError("`class_calibration.anchor_week` 只接受 'A' 或 'B'。")
        out["anchor_week"] = raw_week.strip().upper()

    raw_clen = raw_cal.get("cycle_length", default_length)
    if isinstance(raw_clen, bool) or not isinstance(raw_clen, int) or not (1 <= raw_clen <= 14):
        raise ValueError("`class_calibration.cycle_length` 必須是 1 到 14 的整數。")
    out["cycle_length"] = raw_clen

    raw_susp = raw_cal.get("suspended_dates", [])
    if not isinstance(raw_susp, list):
        raise ValueError("`class_calibration.suspended_dates` 必須是日期陣列。")
    dedup_susp = sorted({_parse_iso_date_strict(d, "suspended_dates[]") for d in raw_susp})
    if len(dedup_susp) > 366:
        raise ValueError("`class_calibration.suspended_dates` 不可超過 366 天。")
    out["suspended_dates"] = dedup_susp
    if raw_day and raw_day > raw_clen:
        raise ValueError("`class_calibration.anchor_day` 不可大於循環天數。")
    if bool(out["anchor_date"]) != bool(raw_day or out.get("anchor_week")):
        raise ValueError("`class_calibration` 必須同時提供基準日與循環日或單雙周。")
    if out["anchor_date"] in out["suspended_dates"]:
        raise ValueError("`class_calibration.anchor_date` 不可同時為停課日。")

    if calendar_mode == "weekly":
        if out["anchor_date"] or raw_day is not None or out.get("anchor_week"):
            raise ValueError("`class_calibration` 在固定星期制模式僅支援停課日期，不可設循環基準日。")
    elif calendar_mode in ("ics", "hybrid", "offline", "snapshot") and not has_anchor_week:
        if out.get("anchor_week"):
            raise ValueError("`class_calibration.anchor_week` 僅適用於單雙周校曆模式。")
    elif calendar_mode == "odd_even" or has_anchor_week:
        if raw_day is not None and not (1 <= raw_day <= 10):
            raise ValueError("`class_calibration.anchor_day` 在單雙周模式下必須為 1 到 10。")
        if raw_day is not None and out.get("anchor_week"):
            expected_wk = "A" if raw_day <= 5 else "B"
            if expected_wk != out["anchor_week"]:
                raise ValueError("`class_calibration.anchor_day` 與 `anchor_week` 單雙周不一致。")

    raw_note = raw_cal.get("note", "")
    if raw_note is not None and not isinstance(raw_note, str):
        raise ValueError("`class_calibration.note` 必須是字串。")
    out["note"] = (raw_note or "").strip()[:120]
    return out


def _validate_range_list(raw_list: Any, field_name: str, *, max_items: int = 200) -> list[dict[str, str]]:
    if raw_list is None:
        return []
    if not isinstance(raw_list, list):
        raise ValueError(f"`offline_config.{field_name}` 必須是陣列。")
    if len(raw_list) > max_items:
        raise ValueError(f"`offline_config.{field_name}` 不可超過 {max_items} 筆。")
    cleaned: list[dict[str, str]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            raise ValueError(f"`offline_config.{field_name}[]` 必須是物件。")
        s_iso = _parse_iso_date_strict(item.get("start"), f"{field_name}.start")
        e_iso = _parse_iso_date_strict(item.get("end", s_iso), f"{field_name}.end")
        sd, ed = date.fromisoformat(s_iso), date.fromisoformat(e_iso)
        if ed < sd or (ed - sd).days > 400:
            raise ValueError(f"`offline_config.{field_name}` 日期區間無效（{s_iso}..{e_iso}）。")
        entry: dict[str, str] = {"start": s_iso, "end": e_iso}
        if "summary" in item or "label" in item:
            lbl = item.get("label") if "label" in item else item.get("summary")
            if lbl is not None and not isinstance(lbl, str):
                raise ValueError(f"`offline_config.{field_name}` 標題必須是字串。")
            entry["label"] = (lbl or "").strip()[:100]
        cleaned.append(entry)
    return cleaned


def _validate_offline_config(raw_off: Any) -> dict[str, Any]:
    if raw_off is None:
        return {}
    if not isinstance(raw_off, dict):
        raise ValueError("`school.offline_config` 必須是 JSON 物件。")
    out: dict[str, Any] = {}
    if "calendar_mode" in raw_off:
        cm = str(raw_off.get("calendar_mode") or "").strip().lower()
        if cm and cm not in ("offline", "weekly", "odd_even", "ics", "hybrid", "snapshot"):
            raise ValueError("`offline_config.calendar_mode` 無效。")
        if cm:
            out["calendar_mode"] = cm
    if "cycle_length" in raw_off:
        cl = raw_off["cycle_length"]
        if isinstance(cl, bool) or not isinstance(cl, int) or not (1 <= cl <= 14):
            raise ValueError("`offline_config.cycle_length` 必須是 1 到 14 的整數。")
        out["cycle_length"] = cl
    if "anchor_date" in raw_off:
        ad = raw_off["anchor_date"]
        out["anchor_date"] = "" if ad in (None, "") else _parse_iso_date_strict(ad, "offline_config.anchor_date")
    if "anchor_day" in raw_off:
        aday = raw_off["anchor_day"]
        if aday is None:
            out["anchor_day"] = None
        elif isinstance(aday, bool) or not isinstance(aday, int) or not (1 <= aday <= 14):
            raise ValueError("`offline_config.anchor_day` 必須是 1 到 14 的整數或 null。")
        else:
            out["anchor_day"] = aday
    if "anchor_week" in raw_off and raw_off["anchor_week"] not in (None, ""):
        aw = str(raw_off["anchor_week"]).strip().upper()
        if aw not in ("A", "B"):
            raise ValueError("`offline_config.anchor_week` 只接受 'A' 或 'B'。")
        out["anchor_week"] = aw
    if "use_hk_holidays" in raw_off:
        if not isinstance(raw_off["use_hk_holidays"], bool):
            raise ValueError("`offline_config.use_hk_holidays` 必須是布林值。")
        out["use_hk_holidays"] = raw_off["use_hk_holidays"]
    if "school_weekdays" in raw_off:
        wds = raw_off["school_weekdays"]
        if not isinstance(wds, list) or not wds or len(wds) > 7:
            raise ValueError("`offline_config.school_weekdays` 必須是 1 到 7 個星期索引（0–6）的陣列。")
        clean_wds: list[int] = []
        for wd in wds:
            if isinstance(wd, bool) or not isinstance(wd, int) or not (0 <= wd <= 6):
                raise ValueError("`offline_config.school_weekdays` 元素必須是 0 到 6 的整數。")
            if wd not in clean_wds:
                clean_wds.append(wd)
        out["school_weekdays"] = sorted(clean_wds)
    for rk in ("holidays", "exams", "compressed"):
        if rk in raw_off:
            out[rk] = _validate_range_list(raw_off[rk], rk)
    if "school_level" in raw_off and isinstance(raw_off["school_level"], str):
        lvl = raw_off["school_level"].strip().upper()
        if lvl in ("PRIMARY", "SECONDARY", ""):
            out["school_level"] = lvl
    if "term_start" in raw_off and raw_off["term_start"] not in (None, ""):
        out["term_start"] = _parse_iso_date_strict(raw_off["term_start"], "offline_config.term_start")
    if "term_end" in raw_off and raw_off["term_end"] not in (None, ""):
        out["term_end"] = _parse_iso_date_strict(raw_off["term_end"], "offline_config.term_end")
    if out.get("term_start") and out.get("term_end") and out["term_start"] > out["term_end"]:
        raise ValueError("`offline_config.term_start` 不可晚於 `term_end`。")
    if (
        out.get("anchor_day") is not None
        and out.get("cycle_length") is not None
        and out["anchor_day"] > out["cycle_length"]
    ):
        raise ValueError("`offline_config.anchor_day` 不可大於 `cycle_length`。")
    return out


def _validate_snapshot_cache(
    raw_cache: Any,
    *,
    calendar_mode: str = "snapshot",
    cycle_length: int = 14,
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    if not isinstance(raw_cache, dict):
        raise ValueError("`school.snapshot_cache` 必須是 JSON 物件。")
    clean_days: dict[str, int] = {}
    raw_days = raw_cache.get("cycle_days", {})
    if not isinstance(raw_days, dict) or len(raw_days) > 1000:
        raise ValueError("`school.snapshot_cache.cycle_days` 格式無效或超過 1000 筆。")
    max_slot = 5 if calendar_mode == "weekly" else (10 if calendar_mode == "odd_even" else max(1, min(14, int(cycle_length or 14))))
    for k, v in raw_days.items():
        ds = _parse_iso_date_strict(k, "snapshot_cache.cycle_days")
        if ds in clean_days:
            raise ValueError(f"`school.snapshot_cache.cycle_days` 含有重複日期：{ds}。")
        if isinstance(v, bool) or not isinstance(v, int) or not (1 <= v <= max_slot):
            raise ValueError(f"`school.snapshot_cache.cycle_days` 日數必須為 1 到 {max_slot}。")
        if calendar_mode in ("weekly", "odd_even"):
            wd = date.fromisoformat(ds).weekday()
            if wd >= 5 or (v - 1) % 5 != wd:
                raise ValueError(f"`school.snapshot_cache.cycle_days[{ds}]` 的星期槽位 `{v}` 與實際星期不符。")
        clean_days[ds] = v
    clean_events: list[dict[str, Any]] = []
    raw_evs = raw_cache.get("event_ranges", [])
    if not isinstance(raw_evs, list) or len(raw_evs) > 1000:
        raise ValueError("`school.snapshot_cache.event_ranges` 格式無效或超過 1000 筆。")
    for ev in raw_evs:
        if not isinstance(ev, dict):
            raise ValueError("`school.snapshot_cache.event_ranges[]` 必須是物件。")
        s_iso = _parse_iso_date_strict(ev.get("start"), "snapshot_cache.event_ranges.start")
        e_iso = _parse_iso_date_strict(ev.get("end", s_iso), "snapshot_cache.event_ranges.end")
        if date.fromisoformat(e_iso) < date.fromisoformat(s_iso):
            raise ValueError("`school.snapshot_cache.event_ranges` 結束日不可早於開始日。")
        tags = ev.get("tags", [])
        if (not isinstance(tags, list) or len(tags) > 6
                or any(not isinstance(t, str) or len(t) > 24 for t in tags)):
            raise ValueError("`school.snapshot_cache.event_ranges[].tags` 必須是最多 6 個標籤的陣列，每個標籤最多 24 字。")
        clean_events.append({
            "start": s_iso,
            "end": e_iso,
            "summary": str(ev.get("summary") or "")[:160],
            "tags": list(tags),
        })
    return clean_days, clean_events


def _sanitize_pack_url(raw_url: Any, *, allow_http_upgrade: bool = False) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    if allow_http_upgrade and u.lower().startswith("http://"):
        from ics_utils import _upgrade_http_to_https

        u = _upgrade_http_to_https(u)
    return validate_public_https_url(u, resolve_dns=False)


@atomic
def import_class_pack_json(
    db: TimetableDB,
    manager_user_id: str | int,
    raw_json_text: str,
    *,
    default_language: str | None = None,
) -> dict[str, Any]:
    """
    Validate and import a portable b2c2b_class_pack_v1 JSON bundle, creating a dedicated
    school row (with SSRF-validated public HTTPS URLs) and a ready-to-share CLS-XXXXXX class.
    """
    uid = str(manager_user_id)
    if db.list_managed_classes_by_manager(uid):
        raise ValueError("你目前已管理一個託管班別，請先在 `/class` 解散現有班別後再匯入新的部署包。")

    cleaned = (raw_json_text or "").strip().lstrip("\ufeff")
    if not cleaned:
        raise ValueError("班別部署包 JSON 是空的。")
    if len(cleaned.encode("utf-8")) > _MAX_CLASS_PACK_BYTES:
        raise ValueError("班別部署包超過 512 KB 上限。")

    try:
        data = load_import_json(cleaned)
    except json.JSONDecodeError as err:
        raise ValueError(f"JSON 格式有誤（第 {err.lineno} 行第 {err.colno} 字）：{err.msg}") from err

    if not isinstance(data, dict):
        raise ValueError("班別部署包最外層必須是 JSON 物件。")
    if data.get("schema_version") != CLASS_PACK_SCHEMA_VERSION:
        raise ValueError(f"不支援的部署包格式版本（需要 `{CLASS_PACK_SCHEMA_VERSION}`）。")

    raw_tpl = data.get("template")
    if not isinstance(raw_tpl, dict):
        raise ValueError("班別部署包缺少有效的 `template` 欄位。")
    parsed_tpl = parse_ai_json_timetable(json.dumps(raw_tpl, ensure_ascii=False), strict_periods=True)
    if not parsed_tpl["ok"]:
        raise ValueError(f"課表範本驗證失敗：{parsed_tpl['error']}")
    template = shared_template(parsed_tpl["template"])

    raw_sch = data.get("school")
    if raw_sch is not None and not isinstance(raw_sch, dict):
        raise ValueError("`school` 必須是 JSON 物件。")
    school_key: str | None = None
    school_name = ""
    cycle_len = int(template.get("cycle_length") or 6)
    if raw_sch:
        school_name = str(raw_sch.get("name") or raw_sch.get("short_name") or "").strip()[:80]
        short_name = str(raw_sch.get("short_name") or school_name[:18]).strip()[:30]
        cal_mode = str(raw_sch.get("calendar_mode") or "offline").strip().lower()
        if cal_mode not in ("ics", "offline", "weekly", "odd_even", "hybrid", "snapshot"):
            cal_mode = "offline"
        c_len = raw_sch.get("cycle_length")
        tpl_max_day = max(
            (int(k) for k in (template.get("grid") or {}).keys() if str(k).isdigit()),
            default=1,
        )
        try:
            cycle_len = int(c_len) if not isinstance(c_len, bool) and c_len is not None else int(template.get("cycle_length") or 6)
        except (TypeError, ValueError):
            cycle_len = int(template.get("cycle_length") or 6)
        cycle_len = max(1, min(14, max(cycle_len, int(template.get("cycle_length") or 1), tpl_max_day)))

        try:
            page_url = _sanitize_pack_url(raw_sch.get("calendar_page_url"), allow_http_upgrade=True)
            cycle_url = _sanitize_pack_url(raw_sch.get("cycle_ics_url"))
            events_url = _sanitize_pack_url(raw_sch.get("events_ics_url"))
        except SSRFBlockedError as err:
            raise ValueError(f"部署包內的校曆網址未通過安全檢查：{err}") from err

        off_cfg = _validate_offline_config(raw_sch.get("offline_config"))
        if "cycle_length" in off_cfg:
            off_cfg["cycle_length"] = cycle_len
        if cal_mode == "weekly":
            cycle_len = 5
            if "cycle_length" in off_cfg:
                off_cfg["cycle_length"] = 5
        elif cal_mode == "odd_even":
            cycle_len = 10
            if "cycle_length" in off_cfg:
                off_cfg["cycle_length"] = 10
        if off_cfg.get("anchor_day") is not None and off_cfg["anchor_day"] > cycle_len:
            raise ValueError(f"`offline_config.anchor_day`（{off_cfg['anchor_day']}）超出學校循環天數（{cycle_len}）。")
        snap_cache = (
            _validate_snapshot_cache(
                raw_sch.get("snapshot_cache"),
                calendar_mode=cal_mode,
                cycle_length=cycle_len,
            )
            if raw_sch.get("snapshot_cache") is not None
            else None
        )
        if cal_mode == "snapshot" and snap_cache is None:
            cal_mode = "offline"

        cls_cal = _validate_class_calibration(
            data.get("class_calibration"),
            default_length=cycle_len,
            calendar_mode=cal_mode,
            has_anchor_week=bool(off_cfg.get("anchor_week")),
        )
        # Ensure canonical exportable representation fits within the 512 KB round-trip budget before persisting
        export_check_tpl = shared_template(template)
        export_check_tpl["subjects"] = _minimal_custom_subjects(export_check_tpl.get("subjects"))
        export_check_school: dict[str, Any] = {
            "name": school_name,
            "short_name": short_name,
            "calendar_mode": cal_mode,
            "cycle_length": cycle_len,
            "calendar_page_url": page_url,
            "cycle_ics_url": cycle_url,
            "events_ics_url": events_url,
            "offline_config": off_cfg,
        }
        if snap_cache is not None:
            export_check_school["snapshot_cache"] = {"cycle_days": snap_cache[0], "event_ranges": snap_cache[1]}
        canonical_pack_bytes = len(
            json.dumps(
                {
                    "schema_version": CLASS_PACK_SCHEMA_VERSION,
                    "school": export_check_school,
                    "template": export_check_tpl,
                    "class_calibration": cls_cal,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        if canonical_pack_bytes > _MAX_CLASS_PACK_BYTES:
            raise ValueError("班別部署包正規化後超過 512 KB 上限，請精簡備註或欄位後再試。")

        slug = re.sub(r"[^a-z0-9]+", "-", (short_name or "pack").lower()).strip("-")[:18] or "school"
        school_key = ""
        for _ in range(16):
            cand_key = f"pack-{slug}-{secrets.token_hex(6)}"
            if db.get_school(cand_key) is None:
                school_key = cand_key
                break
        if not school_key:
            raise RuntimeError("無法產生唯一部署包學校識別碼，請稍後再試。")
        db.upsert_school(
            school_key=school_key,
            name=school_name,
            short_name=short_name,
            calendar_mode=cal_mode,
            calendar_page_url=page_url,
            cycle_ics_url=cycle_url,
            events_ics_url=events_url,
            cycle_length=cycle_len,
            offline_config=off_cfg,
        )
        if snap_cache is not None:
            c_days, ev_ranges = snap_cache
            db.update_school_cache(
                school_key,
                cycle_days=c_days,
                event_ranges=ev_ranges,
                synced_at_ts=0.0,
                synced_at_local="pack-import",
                last_error="",
            )
    else:
        cls_cal = _validate_class_calibration(data.get("class_calibration"), default_length=cycle_len)
        export_check_tpl = shared_template(template)
        export_check_tpl["subjects"] = _minimal_custom_subjects(export_check_tpl.get("subjects"))
        canonical_pack_bytes = len(
            json.dumps(
                {
                    "schema_version": CLASS_PACK_SCHEMA_VERSION,
                    "school": {},
                    "template": export_check_tpl,
                    "class_calibration": cls_cal,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        if canonical_pack_bytes > _MAX_CLASS_PACK_BYTES:
            raise ValueError("班別部署包正規化後超過 512 KB 上限，請精簡備註或欄位後再試。")

    cls = db.create_managed_class(
        uid,
        school_key=school_key,
        school_name=school_name,
        class_name=template.get("class_name", ""),
        homeroom=template.get("homeroom", ""),
        template=template,
        class_calibration=cls_cal,
        last_change_note="由班別部署包匯入建立",
    )
    if sync_member_to_class(
        db,
        uid,
        cls,
        force_apply_calibration=True,
        bump_join_count=True,
        default_language=default_language,
    ) is None:
        raise RuntimeError("Could not bind the class manager")
    return {
        "class": db.get_managed_class(cls["class_id"]) or cls,
        "school_key": school_key,
    }
