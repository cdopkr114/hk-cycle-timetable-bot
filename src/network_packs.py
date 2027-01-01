"""Portable invitation data. Never copy a profile, source URL or membership record verbatim."""
from __future__ import annotations

import hashlib
import secrets
from typing import Any, Mapping

from calendar_rules import calibration_cycle_length
from class_pack import (
    CLASS_PACK_SCHEMA_VERSION, _PreparedPack, _minimal_custom_subjects,
    _prepare_pack, _validate_offline_config, _validate_snapshot_cache,
)
from class_templates import shared_template, strip_personal_template_fields
from db import TimetableDB, atomic
from network_protocol import NetworkError, encode


def fingerprint(data: dict[str, Any]) -> str:
    return hashlib.sha256(encode(data)).hexdigest()


def _calendar(school: Mapping[str, Any], tpl: dict[str, Any]) -> dict[str, Any]:
    # Freeze public feed data at the publisher. A recipient never fetches a
    # calendar URL supplied by an invite, even on a later refresh.
    mode = str(school["calendar_mode"])
    off = _validate_offline_config(school["offline_config"])
    length = calibration_cycle_length(school, tpl.get("grid") or {}, tpl)
    if "cycle_length" in off:
        off["cycle_length"] = length
    days = school["cache_cycle_days"]
    if mode in ("ics", "hybrid"):
        if days:
            mode = "snapshot"
        elif off.get("anchor_date"):
            mode = "odd_even" if off.get("anchor_week") else "offline"
        else:
            raise NetworkError("Refresh the calendar before sharing")
    off["calendar_mode"] = mode
    cache = {"cycle_days": days, "event_ranges": school["cache_events"]}
    days, events = _validate_snapshot_cache(cache, calendar_mode=mode, cycle_length=length)
    return {
        "name": school["name"], "short_name": school["short_name"],
        "calendar_mode": mode, "cycle_length": length, "offline_config": off,
        "snapshot_cache": {"cycle_days": days, "event_ranges": events},
    }


def validate_pack(kind: str, data: Any) -> _PreparedPack:
    if not isinstance(data, dict) or not isinstance(data.get("school"), dict):
        raise NetworkError("Expected a portable school")
    school = data["school"]
    if school and (school.get("calendar_mode") not in ("weekly", "offline", "odd_even", "snapshot")
                   or set(school) - {"name", "short_name", "calendar_mode", "cycle_length",
                                     "offline_config", "snapshot_cache"}):
        raise NetworkError("Calendar must be self-contained")
    if kind != "CLS" and data.get("class_calibration") is not None:
        raise NetworkError("Unexpected calibration")
    try:
        return _prepare_pack(encode(data).decode(), calendar_only=kind == "CAL")
    except (TypeError, KeyError, AttributeError, OverflowError) as err:
        raise NetworkError("Invalid pack") from err


@atomic
def make_pack(db: TimetableDB, uid: str, kind: str) -> tuple[dict[str, Any], str | None]:
    user = db.get_user(uid)
    if not user:
        raise NetworkError("No profile")
    key = user["school_key"]
    cid = None
    calibration = None
    if kind == "CLS":
        classes = db.list_managed_classes_by_manager(uid)
        if len(classes) != 1:
            raise NetworkError("Not the class manager")
        cls = classes[0]
        cid, key = cls["class_id"], cls["school_key"]
        template = shared_template(cls["template"])
        if cls["class_calibration"]:
            calibration = {**cls["class_calibration"], "note": ""}
    elif kind == "HK":
        template = strip_personal_template_fields(user)
    elif kind == "CAL":
        template = {}
    else:
        raise NetworkError("Unknown kind")
    school = db.get_school(key) if key else None
    if key and not school:
        raise NetworkError("Missing calendar")
    if template:
        template["subjects"] = _minimal_custom_subjects(template.get("subjects"))
    data = {
        "schema_version": CLASS_PACK_SCHEMA_VERSION, "template": template,
        "school": _calendar(school, template) if school else {}, "class_calibration": calibration,
    }
    # Rebuild from validated fields, including elective options, before sending.
    parsed = validate_pack(kind, data)
    if template:
        public = shared_template(parsed.template)
        public["subjects"] = _minimal_custom_subjects(public.get("subjects"))
        data["template"] = public
    data["class_calibration"] = parsed.calibration
    if len(encode(data)) > 512 * 1024:
        raise NetworkError("Pack too large")
    return data, cid


def save_school(db: TimetableDB, pack: _PreparedPack, previous: str | None = None) -> str | None:
    if not pack.school:
        return None
    # Create a new row for a changed calendar. Former members keep the exact
    # calendar they left with. Stable lineage preserves personal calibration.
    old = db.get_school(previous) if previous else None
    old_config = old["offline_config"] if old else {}
    digest = fingerprint(pack.school)
    if old and old_config.get("_network_revision") == digest:
        return previous
    key = "fork-" + secrets.token_hex(12)
    values = pack.school.copy()
    cache = values.pop("snapshot_cache", None)
    values["offline_config"] = {
        **values["offline_config"], "_calendar_origin": old_config.get("_calendar_origin") or key,
        "_network_revision": digest,
    }
    db.upsert_school(school_key=key, **values)
    if cache:
        db.update_school_cache(key, cycle_days=cache["cycle_days"], event_ranges=cache["event_ranges"],
                               synced_at_ts=0, synced_at_local="network", last_error="")
    return key
