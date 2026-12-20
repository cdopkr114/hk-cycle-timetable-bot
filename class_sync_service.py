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
from copy import deepcopy
from typing import Any

from db import TimetableDB
from hk_holidays import (
    build_auto_day_reminders,
    get_default_bell_schedule,
    merge_subject_metadata,
)
from ssrf_guard import SSRFBlockedError, validate_public_https_url
from timetable_parser import (
    _normalize_group_key,
    build_elective_option_entries,
    parse_ai_json_timetable,
    resolve_template_with_electives,
)

CLASS_PACK_SCHEMA_VERSION = "b2c2b_class_pack_v1"
_MAX_CLASS_PACK_BYTES = 512 * 1024


def _matches_any_auto_tip(tip_text: str, lessons: list[dict[str, Any]]) -> bool:
    clean = (tip_text or "").strip()
    if not clean:
        return False
    return clean in {
        build_auto_day_reminders(lessons, lang=cand_l)
        for cand_l in ("zh-Hant", "zh-Hans", "en")
    }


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
        tpl = deepcopy(raw_tpl)
        tpl.pop("selected_electives", None)
        tpl.pop("electives_summary", None)
        tpl["day_tips"] = {}
        # If template has no elective splits, reflect manager's latest visual edits from cycle_days
        if not tpl.get("elective_groups") and any((user.get("cycle_days") or {}).values()):
            tpl["grid"] = deepcopy(user["cycle_days"])
        elif "grid" not in tpl and isinstance(tpl.get("cycle_days"), dict):
            tpl["grid"] = deepcopy(tpl.pop("cycle_days"))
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
        "grid": deepcopy(cycle_days),
        "day_tips": {},
        "source_track": "managed_class",
    }


def _match_member_electives(
    elective_groups: dict[str, list[dict[str, str]]],
    existing_user: dict[str, Any] | None,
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
            picked = valid_ids.get(cand) or subj_map.get(cand.split("#", 1)[0], "")
        if not picked and g_idx < len(prior_tokens):
            tok = prior_tokens[g_idx]
            picked = valid_ids.get(tok) or subj_map.get(tok, "")
        chosen[g_name] = picked or entries[0]["option_id"]
    return chosen


def sync_member_to_class(
    db: TimetableDB,
    user_id: str | int,
    cls: dict[str, Any],
    *,
    force_apply_calibration: bool = False,
) -> dict[str, Any]:
    """
    Sync a single student profile to the latest managed class version while preserving:
    - personal elective selections
    - custom non-auto day reminders
    - interface language & nightly DM push settings
    - explicit personal calibration overrides (unless force_apply_calibration=True)
    """
    uid = str(user_id)
    existing = db.get_user(uid)
    tpl = deepcopy(cls.get("template") or {})
    elective_groups: dict[str, list[dict[str, str]]] = tpl.get("elective_groups") or {}
    selected = _match_member_electives(elective_groups, existing)
    resolved = resolve_template_with_electives(tpl, selected)
    stored_tpl = {**tpl, "selected_electives": selected} if elective_groups else tpl

    # Preserve student's own custom reminders while allowing auto-tips to refresh
    merged_tips = dict(resolved["day_tips"])
    if existing:
        old_days = existing.get("cycle_days") or {}
        for dk, old_tip in (existing.get("day_tips") or {}).items():
            dk_s = str(dk)
            tip_clean = str(old_tip or "").strip()
            if not tip_clean:
                continue
            if not _matches_any_auto_tip(tip_clean, old_days.get(dk_s) or []):
                merged_tips[dk_s] = tip_clean

    # Smart calibration inheritance
    cls_cal = cls.get("class_calibration")
    preserved_personal_cal = False
    cal_kwargs: dict[str, Any] = {}
    existing_cal = (existing or {}).get("calibration")
    existing_src = str((existing or {}).get("calibration_source") or "personal")
    if force_apply_calibration or existing is None or existing_src == "class" or existing_cal is None:
        if cls_cal is not None:
            cal_kwargs = {"calibration": deepcopy(cls_cal), "clear_calibration": False}
            next_cal_source = "class"
        else:
            cal_kwargs = {"calibration": None, "clear_calibration": True}
            next_cal_source = "personal"
    else:
        preserved_personal_cal = True
        next_cal_source = existing_src

    target_school = cls.get("school_key")
    updated_user = db.upsert_user(
        uid,
        school_key=target_school if target_school else None,
        class_name=resolved["class_name"],
        homeroom=resolved["homeroom"],
        electives_summary=resolved["electives_summary"],
        bell_schedule=resolved["bell_schedule"],
        subjects=resolved["subjects"],
        cycle_days=resolved["cycle_days"],
        raw_class_template=stored_tpl,
        day_tips=merged_tips,
        **cal_kwargs,
    )
    db.bind_user_to_managed_class(
        uid,
        cls["class_id"],
        int(cls["version"]),
        bump_join_count=False,
        calibration_source=next_cal_source,
    )
    refreshed = db.get_user(uid) or updated_user
    return {
        "user": refreshed,
        "selected_electives": selected,
        "needs_elective_picker": bool(selected),
        "preserved_personal_cal": preserved_personal_cal,
    }


def sync_all_class_members(
    db: TimetableDB,
    class_id: str,
    *,
    force_apply_calibration: bool = False,
) -> dict[str, int]:
    """Propagate the latest version of *class_id* to every synced member."""
    cls = db.get_managed_class(class_id)
    if cls is None:
        return {"synced": 0, "preserved_personal_cal": 0}
    member_ids = db.get_managed_class_member_ids(class_id)
    synced = 0
    preserved = 0
    for mid in member_ids:
        res = sync_member_to_class(
            db,
            mid,
            cls,
            force_apply_calibration=force_apply_calibration,
        )
        synced += 1
        if res["preserved_personal_cal"]:
            preserved += 1
    return {"synced": synced, "preserved_personal_cal": preserved}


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
        db.bind_user_to_managed_class(
            uid,
            cls["class_id"],
            int(cls["version"]),
            bump_join_count=True,
            calibration_source=("class" if manager.get("calibration") else "personal"),
        )
        return {
            "created": True,
            "class": cls,
            "synced_members": 1,
            "preserved_personal_cal": 0,
        }

    existing_cls = db.get_managed_class(class_id)
    if existing_cls is None:
        raise ValueError("找不到指定的託管班別。")
    if str(existing_cls["manager_user_id"]) != uid:
        raise PermissionError("只有班別管理者可以發布班別更新。")

    updated = db.update_managed_class(
        class_id,
        uid,
        school_key=school_key,
        school_name=school_name,
        class_name=template.get("class_name", ""),
        homeroom=template.get("homeroom", ""),
        template=template,
        last_change_note=clean_note or f"班別課表已更新至 v{int(existing_cls['version']) + 1}",
        bump_version=True,
    )
    if updated is None:
        raise PermissionError("只有班別管理者可以發布班別更新。")
    # Ensure manager stays attached as a member so counts remain accurate
    db.bind_user_to_managed_class(
        uid,
        class_id,
        int(updated["version"]),
        bump_join_count=False,
    )
    sync_stats = sync_all_class_members(db, class_id)
    return {
        "created": False,
        "class": updated,
        "synced_members": sync_stats["synced"],
        "preserved_personal_cal": sync_stats["preserved_personal_cal"],
    }


def publish_class_calibration(
    db: TimetableDB,
    manager_user_id: str | int,
    class_id: str,
    calibration: dict[str, Any] | None,
    *,
    change_note: str = "",
) -> dict[str, Any]:
    """Broadcast a class-wide typhoon/rainstorm calibration (or reset) to all members."""
    uid = str(manager_user_id)
    existing_cls = db.get_managed_class(class_id)
    if existing_cls is None:
        raise ValueError("找不到指定的託管班別。")
    if str(existing_cls["manager_user_id"]) != uid:
        raise PermissionError("只有班別管理者可以發布全班校準。")

    note = str(change_note or "").strip()[:160]
    if not note:
        if calibration is None:
            note = "全班已恢復跟隨學校原校曆"
        elif calibration.get("anchor_week"):
            note = f"全班統一校準：{calibration.get('anchor_date')} 起為 Week {calibration.get('anchor_week')}"
        elif calibration.get("anchor_day"):
            note = f"全班統一校準：{calibration.get('anchor_date')} 起為 Day {calibration.get('anchor_day')}"
        else:
            susp = list(calibration.get("suspended_dates") or [])
            span = f"{susp[0]}..{susp[-1]}" if len(susp) > 1 else (susp[0] if susp else "")
            note = f"全班特別停課標記：{span}" if span else "全班停課標記已更新"

    updated = db.update_managed_class(
        class_id,
        uid,
        class_calibration=deepcopy(calibration) if calibration is not None else None,
        last_change_note=note,
        bump_version=True,
    )
    if updated is None:
        raise PermissionError("只有班別管理者可以發布全班校準。")

    # Manager's own calibration always follows the broadcast; members with explicit personal overrides stay protected
    db.update_user_calibration(uid, calibration, source=("class" if calibration is not None else "personal"))
    sync_stats = sync_all_class_members(db, class_id)
    return {
        "class": updated,
        "synced_members": sync_stats["synced"],
        "preserved_personal_cal": sync_stats["preserved_personal_cal"],
    }


def join_managed_class(
    db: TimetableDB,
    user_id: str | int,
    raw_join_code: str,
) -> dict[str, Any] | None:
    """Join a B2C2B managed class using its CLS-XXXXXX join code."""
    uid = str(user_id)
    cls = db.get_managed_class_by_join_code(raw_join_code)
    if cls is None:
        return None
    existing = db.get_user(uid)
    already_in = bool(existing and existing.get("managed_class_id") == cls["class_id"])
    sync_res = sync_member_to_class(db, uid, cls)
    if not already_in:
        db.bind_user_to_managed_class(
            uid,
            cls["class_id"],
            int(cls["version"]),
            bump_join_count=True,
        )
    refreshed_cls = db.get_managed_class(cls["class_id"]) or cls
    return {
        "class": refreshed_cls,
        "user": sync_res["user"],
        "needs_elective_picker": sync_res["needs_elective_picker"],
        "template": cls.get("template") or {},
        "already_member": already_in,
    }


def leave_managed_class_keep_personal(db: TimetableDB, user_id: str | int) -> bool:
    """Detach a student from their managed class while keeping their full personal timetable."""
    return db.leave_managed_class(user_id)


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

    school = db.get_school(cls["school_key"]) if cls.get("school_key") else None
    school_payload: dict[str, Any] = {}
    if school is not None:
        off_cfg = deepcopy(school.get("offline_config") or {})
        off_cfg.pop("user_submitted_ics", None)
        school_payload = {
            "name": school.get("name") or "",
            "short_name": school.get("short_name") or "",
            "calendar_mode": school.get("calendar_mode") or "offline",
            "cycle_length": int(school.get("cycle_length") or 6),
            "calendar_page_url": school.get("calendar_page_url") or "",
            "cycle_ics_url": school.get("cycle_ics_url") or "",
            "events_ics_url": school.get("events_ics_url") or "",
            "offline_config": off_cfg,
        }

    tpl = deepcopy(cls.get("template") or {})
    tpl.pop("selected_electives", None)
    tpl.pop("electives_summary", None)
    tpl["day_tips"] = {}

    pack = {
        "schema_version": CLASS_PACK_SCHEMA_VERSION,
        "school": school_payload,
        "template": tpl,
        "class_calibration": deepcopy(cls.get("class_calibration")),
    }
    return json.dumps(pack, ensure_ascii=False, indent=2)


def _sanitize_pack_url(raw_url: Any) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    return validate_public_https_url(u, resolve_dns=False)


def import_class_pack_json(
    db: TimetableDB,
    manager_user_id: str | int,
    raw_json_text: str,
) -> dict[str, Any]:
    """
    Validate and import a portable b2c2b_class_pack_v1 JSON bundle, creating a dedicated
    school row (with SSRF-validated public HTTPS URLs) and a ready-to-share CLS-XXXXXX class.
    """
    uid = str(manager_user_id)
    cleaned = (raw_json_text or "").strip().lstrip("\ufeff")
    if not cleaned:
        raise ValueError("班別部署包 JSON 是空的。")
    if len(cleaned.encode("utf-8")) > _MAX_CLASS_PACK_BYTES:
        raise ValueError("班別部署包超過 512 KB 上限。")

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as err:
        raise ValueError(f"JSON 格式有誤（第 {err.lineno} 行第 {err.colno} 字）：{err.msg}") from err

    if not isinstance(data, dict):
        raise ValueError("班別部署包最外層必須是 JSON 物件。")
    if data.get("schema_version") != CLASS_PACK_SCHEMA_VERSION:
        raise ValueError(f"不支援的部署包格式版本（需要 `{CLASS_PACK_SCHEMA_VERSION}`）。")

    raw_tpl = data.get("template")
    if not isinstance(raw_tpl, dict):
        raise ValueError("班別部署包缺少有效的 `template` 欄位。")
    parsed_tpl = parse_ai_json_timetable(json.dumps(raw_tpl, ensure_ascii=False))
    if not parsed_tpl["ok"]:
        raise ValueError(f"課表範本驗證失敗：{parsed_tpl['error']}")
    template = parsed_tpl["template"]
    template["day_tips"] = {}

    raw_sch = data.get("school")
    school_key: str | None = None
    school_name = ""
    if isinstance(raw_sch, dict) and (raw_sch.get("name") or raw_sch.get("short_name")):
        school_name = str(raw_sch.get("name") or raw_sch.get("short_name") or "").strip()[:80]
        short_name = str(raw_sch.get("short_name") or school_name[:18]).strip()[:30]
        cal_mode = str(raw_sch.get("calendar_mode") or "offline").strip().lower()
        if cal_mode not in ("ics", "offline", "weekly", "odd_even", "hybrid"):
            cal_mode = "offline"
        c_len = raw_sch.get("cycle_length")
        try:
            cycle_len = int(c_len) if not isinstance(c_len, bool) and c_len is not None else int(template.get("cycle_length") or 6)
        except (TypeError, ValueError):
            cycle_len = int(template.get("cycle_length") or 6)
        cycle_len = max(1, min(14, cycle_len))

        try:
            page_url = _sanitize_pack_url(raw_sch.get("calendar_page_url"))
            cycle_url = _sanitize_pack_url(raw_sch.get("cycle_ics_url"))
            events_url = _sanitize_pack_url(raw_sch.get("events_ics_url"))
        except SSRFBlockedError as err:
            raise ValueError(f"部署包內的校曆網址未通過安全檢查：{err}") from err

        off_cfg = raw_sch.get("offline_config") if isinstance(raw_sch.get("offline_config"), dict) else {}
        off_cfg = deepcopy(off_cfg)
        off_cfg.pop("directory_source", None)

        import secrets

        slug = re.sub(r"[^a-z0-9]+", "-", (short_name or "pack").lower()).strip("-")[:18] or "school"
        school_key = f"pack-{slug}-{secrets.token_hex(3)}"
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

    cls_cal = data.get("class_calibration")
    if cls_cal is not None and not isinstance(cls_cal, dict):
        cls_cal = None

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
    sync_member_to_class(db, uid, cls, force_apply_calibration=True)
    db.bind_user_to_managed_class(
        uid,
        cls["class_id"],
        int(cls["version"]),
        bump_join_count=True,
    )
    return {
        "class": db.get_managed_class(cls["class_id"]) or cls,
        "school_key": school_key,
    }
