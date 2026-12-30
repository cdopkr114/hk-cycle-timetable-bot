"""Transactional profile updates for personal timetables, independent of Discord."""

from __future__ import annotations

import json
import secrets
from typing import Any

from models import UserProfile

from class_sync_service import _migrate_personal_lesson_edits
from db import TimetableDB, atomic
from hk_holidays import get_default_bell_schedule, matches_auto_tip
from profile_guard import StaleProfileError, current_profile, editor_context, timetable_revision
from schedule_engine import DEFAULT_CONFIG_PATH
from timetable_bells import normalize_time_range
from timetable_parser import (
    build_elective_option_entries,
    match_elective_choices,
    resolve_template_with_electives,
)


def load_example_template() -> dict[str, Any]:
    raw = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    school = raw.get("school") or {}
    student = raw.get("student") or {}
    return {
        "school": school,
        "class_name": student.get("class_name", "4A"),
        "homeroom": student.get("homeroom", "R301"),
        "electives_summary": student.get("electives_summary", ""),
        "cycle_length": len(raw.get("cycle_days") or {}) or 6,
        "bell_schedule": raw.get("bell_schedule") or get_default_bell_schedule("hk_7p"),
        "subjects": raw.get("subjects") or {},
        "elective_groups": raw.get("elective_groups") or {},
        "grid": raw.get("grid") or raw.get("cycle_days") or {},
        "day_tips": {},
        "source_track": "demo",
    }


def _user_has_timetable(user: UserProfile | None) -> bool:
    return bool(
        user
        and (
            any((user.get("cycle_days") or {}).values())
            or any(((user.get("raw_class_template") or {}).get("grid") or {}).values())
        )
    )


def can_try_demo(user: UserProfile | None) -> bool:
    return not user or not (
        user.get("school_key") or user.get("managed_class_id") or user.get("calibration")
        or _user_has_timetable(user)
    )


@atomic
def apply_demo_profile(
    db: TimetableDB, user_id: str, *, language: str | None = None, expected_revision: bytes | None = None,
) -> dict[str, Any]:
    """Only load a trial into an unconfigured profile, even after a delayed click."""
    user = db.get_user(user_id)
    if not can_try_demo(user) or (expected_revision is not None and timetable_revision(user) != expected_revision):
        raise StaleProfileError
    if user and user.get("language"):
        language = None
    demo = load_example_template()
    school_key = "demo-example-school"
    # Keep the shared demo school anchored stably instead of shifting it on every trial click
    if db.get_school(school_key) is None:
        db.upsert_school(
            school_key=school_key,
            name=demo["school"].get("name", "Example Secondary School"),
            short_name=demo["school"].get("short_name", "ESS"),
            calendar_mode="offline",
            cycle_length=demo["cycle_length"],
            offline_config={
                "cycle_length": demo["cycle_length"],
                "anchor_date": "2026-09-01",
                "anchor_day": 1,
                "use_hk_holidays": True,
                "school_weekdays": [0, 1, 2, 3, 4],
                "holidays": [],
                "exams": [],
                "compressed": [],
            },
        )
    resolved = resolve_template_with_electives(
        demo,
        (
            demo_sel := {
                g: entries[0]["option_id"]
                for g, opts in (demo.get("elective_groups") or {}).items()
                if (entries := build_elective_option_entries(opts))
            }
        ),
    )
    return db.upsert_user(
        user_id,
        school_key=school_key,
        class_name=resolved["class_name"],
        homeroom=resolved["homeroom"],
        electives_summary=resolved["electives_summary"],
        bell_schedule=resolved["bell_schedule"],
        subjects=resolved["subjects"],
        cycle_days=resolved["cycle_days"],
        raw_class_template={**demo, "selected_electives": demo_sel},
        day_tips=resolved["day_tips"],
        clear_calibration=True,
        language=language,
    )


@atomic
def apply_template_to_user(
    db: TimetableDB,
    user_id: str,
    template: dict[str, Any],
    *,
    school_key: str | None = None,
    default_language: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """
    Save an imported template to user profile.
    If template contains elective_groups, pre-selects first options cleanly and
    returns (user_record, needs_elective_picker=True).
    """
    existing = db.get_user(user_id)
    if existing and existing.get("managed_class_id"):
        # A fresh personal import replaces a subscription. Managers keep their
        # membership so they can preview their draft and publish it separately.
        db.leave_managed_class(user_id)
    existing_school = existing.get("school_key") if existing else None
    target_school = school_key if school_key is not None else existing_school
    if target_school == "demo-example-school":
        # An empty key explicitly detaches the trial calendar. None would retain it.
        target_school = existing_school if existing_school != "demo-example-school" else ""
    school_changed = (target_school or None) != existing_school
    elective_groups: dict[str, list[dict[str, str]]] = template.get("elective_groups") or {}

    if elective_groups:
        unconfirmed: set[str] = set()
        default_sel = match_elective_choices(elective_groups, None if school_changed else existing,
                                             unconfirmed=unconfirmed)
        for group, value in (template.get("selected_electives") or {}).items():
            if group in elective_groups and value in {
                e["option_id"] for e in build_elective_option_entries(elective_groups[group])
            }:
                default_sel[group] = value
                unconfirmed.discard(group)
        resolved = resolve_template_with_electives(template, default_sel)
        stored_template = {**template, "selected_electives": default_sel, "import_nonce": secrets.token_hex(6)}
        if unconfirmed:
            stored_template["electives_pending"] = True
        needs_picker = bool(default_sel)
    else:
        resolved = resolve_template_with_electives(template, {})
        stored_template = {**template, "import_nonce": secrets.token_hex(6)}
        needs_picker = False

    merged_tips = dict(resolved["day_tips"])
    if existing and not school_changed:
        explicit_tpl_tips = {
            str(k): str(v).strip()
            for k, v in (template.get("day_tips") or {}).items()
            if str(v or "").strip()
        }
        old_days = existing.get("cycle_days") or {}
        for dk, old_tip in (existing.get("day_tips") or {}).items():
            dk_s = str(dk)
            tip_clean = str(old_tip or "").strip()
            if not tip_clean or dk_s in explicit_tpl_tips:
                continue
            if not matches_auto_tip(tip_clean, old_days.get(dk_s) or []):
                merged_tips[dk_s] = tip_clean

    existing_bell = (existing.get("bell_schedule") if existing else None) or {}
    new_bell = resolved["bell_schedule"]
    # An inferred preset from a previous import must not mask per-day clocks.
    # A deliberately edited school bell still takes precedence over a partial grid.
    previous_template = existing["raw_class_template"] if existing else {}
    replace_preset = not previous_template.get("bell_from_source") and any(
        normalize_time_range(str(item.get("time") or ""))
        for lessons in resolved["cycle_days"].values() for item in lessons
    )
    if template.get("bell_from_source") or not existing_bell or school_changed or replace_preset:
        keep_bell = dict(new_bell)
        if (
            not school_changed and not template.get("clear_compressed")
            and not (keep_bell.get("compressed") or {}).get("periods")
            and (existing_bell.get("compressed") or {}).get("periods")
        ):
            keep_bell["compressed"] = existing_bell["compressed"]
    else:
        keep_bell = existing_bell

    user_rec = db.upsert_user(
        user_id,
        school_key=target_school,
        class_name=resolved["class_name"],
        homeroom=resolved["homeroom"],
        electives_summary=resolved["electives_summary"],
        bell_schedule=keep_bell,
        subjects=resolved["subjects"],
        cycle_days=resolved["cycle_days"],
        raw_class_template=stored_template,
        day_tips=merged_tips,
        clear_calibration=school_changed,
        language=(default_language if (existing is None and default_language) else None),
    )
    return user_rec, needs_picker


def elective_revision(user: UserProfile | None) -> tuple[Any, ...]:
    # Language, reminders and notification settings may safely change while the picker is open.
    return tuple((user.get(k) if user else None) for k in (
        "school_key", "managed_class_id", "synced_class_version", "raw_class_template", "cycle_days"
    ))


@atomic
def save_electives(
    db: TimetableDB, user_id: str, template: dict[str, Any], selected: dict[str, str],
    expected_revision: tuple[Any, ...],
) -> dict[str, Any] | None:
    """Return None if the user deleted or replaced the source timetable."""
    existing = db.get_user(user_id)
    if existing is None or elective_revision(existing) != expected_revision:
        return None
    # Preserve import_nonce and still-valid personal_lesson_edits from the verified stored template
    existing_tpl = (existing or {}).get("raw_class_template") or {}
    base_tpl = dict(template)
    if existing_tpl.get("import_nonce") and "import_nonce" not in base_tpl:
        base_tpl["import_nonce"] = existing_tpl["import_nonce"]
    filtered_edits = _migrate_personal_lesson_edits(existing, base_tpl, selected)
    if filtered_edits:
        base_tpl["personal_lesson_edits"] = filtered_edits
    else:
        base_tpl.pop("personal_lesson_edits", None)
    # A reminder cleared since import must not come back from the old grid.
    resolved = resolve_template_with_electives({**base_tpl, "day_tips": {}}, selected)
    keep_bell = (existing or {}).get("bell_schedule") or resolved["bell_schedule"]
    merged_tips = dict(resolved["day_tips"])
    if existing:
        old_days = existing.get("cycle_days") or {}
        for dk, old_tip in (existing.get("day_tips") or {}).items():
            tip_clean = str(old_tip or "").strip()
            if not tip_clean:
                continue
            if not matches_auto_tip(tip_clean, old_days.get(str(dk)) or []):
                merged_tips[str(dk)] = tip_clean
    stored_tpl = {**base_tpl, "selected_electives": dict(selected)}
    stored_tpl.pop("electives_pending", None)
    db.upsert_user(
        user_id,
        class_name=resolved["class_name"],
        homeroom=resolved["homeroom"],
        electives_summary=resolved["electives_summary"],
        bell_schedule=keep_bell,
        subjects=resolved["subjects"],
        cycle_days=resolved["cycle_days"],
        raw_class_template=stored_tpl,
        day_tips=merged_tips,
    )
    return resolved


def calibration_revision(user: UserProfile | None) -> tuple[Any, ...]:
    return editor_context(user), user.get("calibration") if user else None


@atomic
def save_calibration(
    db: TimetableDB, user_id: str, expected_revision: tuple[Any, ...], calibration: dict[str, Any],
) -> UserProfile | None:
    user = db.get_user(user_id)
    if user is None or calibration_revision(user) != expected_revision:
        return None
    return db.update_user_calibration(user_id, calibration)


def reset_calibration(db: TimetableDB, user_id: str, revision: bytes) -> None:
    with current_profile(db, user_id, revision):
        user = db.get_user(user_id)
        source = "personal_cleared" if (user and user.get("managed_class_id")) else "personal"
        db.update_user_calibration(user_id, None, source=source)


@atomic
def delete_current_profile(db: TimetableDB, user_id: str, revision: bytes) -> dict[str, int] | None:
    if db.deletion_revision(user_id) != revision:
        return None
    return db.delete_user_data(user_id, delete_created_share_codes=True)
