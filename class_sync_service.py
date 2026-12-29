"""Publish, calibrate and manage classes. Member and pack APIs remain re-exported."""
from __future__ import annotations

from domain_errors import AccessError, ErrorCode, InputError

import secrets
from copy import deepcopy
from typing import Any

from calendar_rules import calibration_cycle_length, format_date_spans
from class_members import _bind_member, _calendar_changed, sync_all_class_members, sync_member_to_class
from class_pack import CLASS_PACK_SCHEMA_VERSION, _validate_class_calibration, export_class_pack_json, import_class_pack_json
from class_templates import _migrate_personal_lesson_edits, shared_template, strip_personal_template_fields
from db import TimetableDB, atomic
from profile_guard import STALE_FORM, timetable_revision


@atomic
def publish_current_draft(
    db: TimetableDB, user_id: str, class_id: str | None, revision: bytes, note: str,
    *, expected_version: int | None = None,
) -> dict[str, Any]:
    """A stale create request must never become an update of an existing class."""
    manager = db.get_user(user_id)
    if revision != timetable_revision(manager):
        raise InputError(ErrorCode.STALE, STALE_FORM)
    if class_id and expected_version is not None:
        current = db.get_managed_class(class_id)
        if not current or current["version"] != expected_version or current["manager_user_id"] != user_id:
            raise InputError(ErrorCode.STALE, STALE_FORM)
        if not manager:
            raise InputError(ErrorCode.STALE, STALE_FORM)
        if ((manager.get("school_key") or "") == (current.get("school_key") or "")
                and (not note or note == current.get("last_change_note"))
                and strip_personal_template_fields(manager) == shared_template(current["template"])):
            return {"unchanged": True, "class": current}
    if not class_id and (
        db.list_managed_classes_by_manager(user_id) or (manager and manager["managed_class_id"])
    ):
        raise InputError(ErrorCode.STALE, STALE_FORM)
    return publish_class_from_manager(db, user_id, class_id=class_id, change_note=note)


@atomic
def publish_current_calibration(
    db: TimetableDB, user_id: str, class_id: str, version: int | None, calibration: dict[str, Any] | None,
) -> dict[str, Any]:
    """Use the same transaction for the version check and class-wide update."""
    current = db.get_managed_class(class_id)
    if not current or current["version"] != version:
        raise InputError(ErrorCode.STALE, STALE_FORM)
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
        raise InputError(ErrorCode.NO_PROFILE, "尚未建立個人課表，請先透過 `/setup` 綁定校曆與課表。")
    template = strip_personal_template_fields(manager)
    school_key = manager.get("school_key") or None
    school = db.get_school(school_key) if school_key else None
    school_name = (school["name"] or school["short_name"] or "") if school else ""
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
        raise InputError(ErrorCode.NO_CLASS, "找不到指定的託管班別。")
    if str(existing_cls["manager_user_id"]) != uid:
        raise AccessError(ErrorCode.PUBLISH_DENIED, "只有班別管理者可以發布班別更新。")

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
        raise AccessError(ErrorCode.PUBLISH_DENIED, "只有班別管理者可以發布班別更新。")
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
        raise InputError(ErrorCode.NO_CLASS, "找不到指定的託管班別。")
    if str(existing_cls["manager_user_id"]) != uid:
        raise AccessError(ErrorCode.CALIBRATE_DENIED, "只有班別管理者可以發布全班校準。")

    cls_school = db.get_school(existing_cls["school_key"]) if existing_cls.get("school_key") else None
    cls_mode = cls_school["calendar_mode"] if cls_school else "offline"
    cls_off = cls_school["offline_config"] if cls_school else {}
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
        raise AccessError(ErrorCode.CALIBRATE_DENIED, "只有班別管理者可以發布全班校準。")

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
        raise InputError(ErrorCode.JOIN_CONFLICT, "你目前已管理自己的託管班別，請先在 `/class` 解散現有班別後再加入其他班別。")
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
        "school_name": (school["name"] if school else "") or cls.get("school_name") or "",
        "calendar_mode": school["calendar_mode"] if school else "offline",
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
