"""Plan and persist member changes, retaining the same policy for joins and bulk updates."""
from __future__ import annotations

from domain_errors import ErrorCode, InputError

import secrets
from typing import Any

from class_templates import _migrate_personal_lesson_edits, shared_template
from db import TimetableDB, atomic
from hk_holidays import matches_auto_tip
from models import MemberChange, UserProfile
from profile_guard import calendar_revision
from timetable_parser import match_elective_choices, resolve_template_with_electives

def _calendar_changed(db: TimetableDB, previous: str | None, current: str | None) -> bool:
    """Editing a shared school's holidays forks the row but keeps its identity."""
    def origin(key: str | None) -> str:
        if key and key.startswith("fork-"):
            school = db.get_school(key)
            config = school["offline_config"] if school else {}
            return config.get("_calendar_origin") or key
        return key or ""

    return previous != current and origin(previous) != origin(current)


def _bind_member(db: TimetableDB, uid: str, cls: dict[str, Any], **kwargs: Any) -> None:
    if not db.bind_user_to_managed_class(uid, cls["class_id"], int(cls["version"]), **kwargs):
        raise RuntimeError("Class or user disappeared during synchronization")


class _Publication:
    """Only share unedited resolutions for a single template and transaction."""

    def __init__(self, cls: dict[str, Any]) -> None:
        self.template = shared_template(cls.get("template") or {})
        self.cache: dict[tuple[tuple[str, str], ...], dict[str, Any]] = {}

    def resolve(self, tpl: dict[str, Any], selected: dict[str, str]) -> dict[str, Any]:
        if tpl.get("personal_lesson_edits"):
            return resolve_template_with_electives(tpl, selected)
        key = tuple(sorted(selected.items()))
        if key not in self.cache:
            result = resolve_template_with_electives(tpl, selected)
            if len(self.cache) >= 16:
                return result
            self.cache[key] = result
        return self.cache[key]


def _plan_member(
    db: TimetableDB, uid: str, existing: UserProfile | None, cls: dict[str, Any],
    publication: _Publication, force_apply_calibration: bool, calibration_only: bool,
    *, reset_personal: bool = False,
) -> tuple[MemberChange, dict[str, str]]:
    target_school = str(cls.get("school_key") or "").strip()
    existing_school = str(existing["school_key"] or "").strip() if existing else ""
    school_changed = existing is not None and _calendar_changed(db, existing_school, target_school)
    class_changed = existing is not None and str(existing.get("managed_class_id") or "").upper() != str(cls["class_id"]).upper()

    # Smart calibration inheritance (reset stale personal override on school/class switch; respect explicit personal_cleared)
    cls_cal = cls.get("class_calibration")
    preserved_personal_cal = False
    next_cal = existing_cal = existing.get("calibration") if existing else None
    existing_src = existing["calibration_source"] if existing else "personal"
    if (
        not force_apply_calibration
        and not school_changed
        and not class_changed
        and existing is not None
        and existing_src == "personal_cleared"
        and cls_cal is not None
    ):
        preserved_personal_cal = True
        next_cal = None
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
            next_cal = cls_cal
            next_cal_source = "class"
        else:
            next_cal = None
            next_cal_source = "personal"
    else:
        preserved_personal_cal = True
        next_cal_source = existing_src

    selected: dict[str, str] = {}
    if (calibration_only and existing and not school_changed
            and existing["synced_class_version"] == cls["version"] - 1):
        timetable = None
    else:
        tpl = publication.template.copy()
        raw_grid = tpl.get("grid") if isinstance(tpl.get("grid"), dict) else tpl.get("cycle_days")
        if not isinstance(raw_grid, dict) or not any(
            isinstance(item, dict) and str(item.get("subject") or "").strip()
            for lessons in raw_grid.values()
            if isinstance(lessons, list)
            for item in lessons
        ):
            raise InputError(ErrorCode.BAD_TEMPLATE, "託管班別課表範本已損毀或為空，已中止同步以保護成員現有課表。")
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
        resolved = publication.resolve(tpl, selected)
        stored_tpl = {**tpl, "selected_electives": selected} if elective_groups else tpl
        if unconfirmed or (selected and school_changed):
            stored_tpl["electives_pending"] = True
        # Class ID and version can be identical after leaving and rejoining.
        # Keep the membership marker private and stable across regular syncs.
        previous_tpl = existing["raw_class_template"] if existing else {}
        nonce = None if class_changed else previous_tpl.get("import_nonce")
        stored_tpl["import_nonce"] = nonce or secrets.token_urlsafe(12)
        merged_tips = dict(resolved["day_tips"])
        if existing:
            old_days = existing.get("cycle_days") or {}
            for dk, old_tip in (existing.get("day_tips") or {}).items():
                tip_clean = str(old_tip or "").strip()
                if tip_clean and not matches_auto_tip(tip_clean, old_days.get(str(dk)) or []):
                    merged_tips[str(dk)] = tip_clean
        # Automatic and lazy publications should retain deliberate local overrides.
        # The manual reset path previews the class defaults before applying them.
        bell = resolved["bell_schedule"]
        if existing and not (reset_personal or class_changed or school_changed):
            if previous_tpl.get("personal_calendar"):
                target_school = existing_school
                stored_tpl["personal_calendar"] = True
            if previous_tpl.get("personal_bell"):
                bell = existing["bell_schedule"]
                stored_tpl.update(bell_schedule=bell, bell_from_source=True, personal_bell=True)
        timetable = dict(
            school_key=target_school,
            class_name=resolved["class_name"],
            homeroom=resolved["homeroom"],
            electives_summary=resolved["electives_summary"],
            bell_schedule=bell,
            subjects=resolved["subjects"],
            cycle_days=resolved["cycle_days"],
            raw_class_template=stored_tpl,
            day_tips=merged_tips,
        )
    return MemberChange(uid, existing_school or None, next_cal, next_cal_source, preserved_personal_cal, timetable), selected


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
    reset_personal: bool = False,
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

    change, selected = _plan_member(
        db, uid, existing, cls, _Publication(cls), force_apply_calibration, calibration_only,
        reset_personal=preview_changes or reset_personal,
    )
    if change.timetable is not None:
        resolved = change.timetable
        if preview_changes and existing:
            def slots(days: dict[str, Any]) -> dict[tuple[int, int], tuple[str, ...]]:
                return {(int(day), int(item["period"])): tuple(str(item.get(k) or "")
                        for k in ("subject", "teacher", "room"))
                        for day, lessons in days.items() for item in lessons}
            before = slots(existing.get("cycle_days") or {})
            after = slots(resolved["cycle_days"])
            changed = [f"Day {d} P{p}" for d, p in sorted(before.keys() | after.keys())
                       if before.get((d, p)) != after.get((d, p))]
            settings = [key for key in ("school_key", "bell_schedule")
                        if (existing.get(key) or None) != (resolved.get(key) or None)]
            if changed or settings:
                return {"conflicts": changed, "settings": settings, "version": cls["version"],
                        "calendar_revision": calendar_revision(db, existing["school_key"])}
        db.upsert_user(
            uid, **change.timetable, calibration=change.calibration, clear_calibration=change.calibration is None,
            calibration_source=change.source, language=default_language if existing is None else None,
        )
    elif not change.preserved:
        db.update_user_calibration(uid, change.calibration, source=change.source)
    _bind_member(db, uid, cls, bump_join_count=bump_join_count, calibration_source=change.source)
    refreshed = db.get_user(uid)
    return {
        "user": refreshed,
        "selected_electives": selected,
        "needs_elective_picker": bool(selected),
        "preserved_personal_cal": change.preserved,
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
    publication = _Publication(cls)
    page_size = 16
    after = None
    synced = preserved = 0
    while page := db.class_page(cls["class_id"], after, page_size):
        changes = []
        for existing in page:
            uid = existing["discord_user_id"]
            if excl and excl == uid:
                continue
            change, _ = _plan_member(db, uid, existing, cls, publication, force_apply_calibration, calibration_only)
            changes.append(change)
            preserved += int(change.preserved)
        if changes:
            db.apply_member_changes(cls["class_id"], int(cls["version"]), changes)
        synced += len(changes)
        after = page[-1]["discord_user_id"]
        if len(page) < page_size:
            break
    return {"synced": synced, "preserved_personal_cal": preserved}
