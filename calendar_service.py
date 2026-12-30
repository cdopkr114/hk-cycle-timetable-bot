"""Calendar binding, private date edits and snapshot publication without Discord."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

from db import TimetableDB, atomic
from models import School
from profile_guard import current_profile, editor_context, timetable_revision


def bind_local_calendar(
    db: TimetableDB, user_id: str, revision: bytes, *,
    name: str, mode: Literal["offline", "odd_even", "weekly"],
    use_hk_holidays: bool, holidays: list[dict[str, str]],
    exams: list[dict[str, str]] | None = None,
    cycle_length: int, anchor_date: str | None = None,
    anchor_day: int | None = None, anchor_week: str | None = None,
) -> None:
    """Replace a personal calendar only if its source profile is still current."""
    with current_profile(db, user_id, revision):
        prefix = "oddeven" if mode == "odd_even" else mode
        school_key = f"{prefix}-{secrets.token_hex(6)}"
        config: dict[str, Any] = {}
        if mode != "offline":
            config["calendar_mode"] = mode
        config["cycle_length"] = cycle_length
        if mode == "offline":
            config.update(anchor_date=anchor_date, anchor_day=anchor_day)
        elif mode == "odd_even":
            config.update(anchor_date=anchor_date, anchor_week=anchor_week)
        config.update(
            use_hk_holidays=use_hk_holidays,
            school_weekdays=[0, 1, 2, 3, 4],
            holidays=holidays,
            exams=exams or [],
            compressed=[],
        )
        db.upsert_school(
            school_key=school_key, name=name, short_name=name[:18],
            calendar_mode=mode, cycle_length=cycle_length, offline_config=config,
        )
        db.leave_managed_class(user_id)
        db.upsert_user(user_id, school_key=school_key, clear_calibration=True)


def bind_website_calendar(
    db: TimetableDB, user_id: str, revision: bytes, info: dict[str, Any],
    custom_name: str, clock: Callable[[], datetime],
) -> None:
    """Commit a completed probe after checking the original profile in the same transaction."""
    with current_profile(db, user_id, revision):
        _save_website_calendar(db, user_id, info, custom_name, clock)


def _save_website_calendar(
    db: TimetableDB, user_id: str, info: dict[str, Any], custom_name: str,
    clock: Callable[[], datetime],
) -> None:
    target_key = info["school_key"]
    existing_sch = db.get_school(target_key)
    # Never let a user binding overwrite or re-mode a shared/directory school with changed feed URLs
    failed_urls = set(info.get("failed_probe_urls") or [])
    empty_urls = set(info.get("empty_probe_urls") or [])
    if existing_sch is not None:
        ex_cyc = (existing_sch.get("cycle_ics_url") or "").strip()
        ex_ev = (existing_sch.get("events_ics_url") or "").strip()
        ex_mode_chk = existing_sch.get("calendar_mode") or "ics"
        new_cyc = (info.get("cycle_ics_url") or "").strip()
        new_ev = (info.get("events_ics_url") or "").strip()
        prev_ev_failed_chk = bool(
            ex_ev
            and new_cyc == ex_cyc
            and (ex_ev in failed_urls or (not new_ev and info.get("events_probe_failed")))
        )
        effective_cyc = new_cyc or ex_cyc
        effective_ev = ex_ev if prev_ev_failed_chk else (new_ev or ex_ev)
        cycle_conflict = bool(ex_cyc and new_cyc and ex_cyc != new_cyc)
        is_shared = db.is_school_shared_or_directory(target_key, exclude_user_id=user_id)
        shared_feed_change = is_shared and (
            (effective_cyc, effective_ev) != (ex_cyc, ex_ev)
            or (bool(new_cyc) and ex_mode_chk not in ("ics", "hybrid"))
        )
        if cycle_conflict or shared_feed_change:
            pair_digest = hashlib.sha256(
                json.dumps([new_cyc, new_ev], ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:12]
            target_key = "usr-" + pair_digest
            existing_sch = db.get_school(target_key)
            if existing_sch is not None and (
                (existing_sch.get("cycle_ics_url") or "").strip() != new_cyc
                or (existing_sch.get("events_ics_url") or "").strip() != new_ev
            ):
                target_key = f"usr-{secrets.token_hex(6)}"
                existing_sch = None

    next_ext_events: Any
    last_err = "partial_rrule_unsupported" if info.get("has_incomplete_rrule") else ""
    if existing_sch is not None:
        display_name = existing_sch.get("name") or custom_name or info["name_hint"]
        short_name = existing_sch.get("short_name") or custom_name or display_name[:18]
        off_cfg_to_save = dict(existing_sch.get("offline_config") or {})
        cal_page_url = existing_sch.get("calendar_page_url") or info["calendar_page_url"]
        ex_cyc_cur = (existing_sch.get("cycle_ics_url") or "").strip()
        ex_ev_cur = (existing_sch.get("events_ics_url") or "").strip()
        cyc_url = info["cycle_ics_url"] or ex_cyc_cur
        prev_ev_failed = bool(
            ex_ev_cur
            and cyc_url == ex_cyc_cur
            and (ex_ev_cur in failed_urls or (not info["events_ics_url"] and info.get("events_probe_failed")))
        )
        prev_ev_confirmed_empty = bool(
            ex_ev_cur and cyc_url == ex_cyc_cur and ex_ev_cur in empty_urls
        )
        ev_url = (
            ex_ev_cur
            if (prev_ev_failed or prev_ev_confirmed_empty)
            else (info["events_ics_url"] or ex_ev_cur)
        )
        saved_cycle_len = max(int(info["cycle_length"] or 0), int(existing_sch.get("cycle_length") or 0)) or 6
        ex_mode = existing_sch.get("calendar_mode") or "ics"
        if ex_mode == "hybrid":
            saved_mode = "hybrid"
        elif not info["cycle_ics_url"] and ex_mode in ("offline", "odd_even", "weekly"):
            saved_mode = ex_mode
        else:
            saved_mode = "ics" if cyc_url else ex_mode
        # Prefer isolated external events cache when retaining an existing events_ics_url
        new_evs = list(info["event_ranges"] or [])
        inline_evs = list(
            info["inline_event_ranges"] if "inline_event_ranges" in info else new_evs
        )
        if prev_ev_confirmed_empty:
            merged_events = inline_evs
            next_ext_events = []
        elif prev_ev_failed or (
            ex_ev_cur and not info["events_ics_url"] and cyc_url == ex_cyc_cur
        ):
            cached_ext = existing_sch.get("cache_external_events")
            existing_evs = list(cached_ext) if cached_ext is not None else []
            seen_ev_keys = {(e.get("start"), e.get("end"), e.get("summary")) for e in existing_evs}
            base_cycle_evs = inline_evs if prev_ev_failed else new_evs
            merged_events = existing_evs + [
                e for e in base_cycle_evs if (e.get("start"), e.get("end"), e.get("summary")) not in seen_ev_keys
            ]
            next_ext_events = cached_ext
            if prev_ev_failed or info.get("events_probe_failed") or cached_ext is None:
                last_err = "events_feed_unavailable"
        else:
            merged_events = new_evs
            next_ext_events = (
                list(info["external_events"])
                if "external_events" in info
                else (None if ev_url else [])
            )
    else:
        display_name = custom_name or info["name_hint"]
        short_name = custom_name or display_name[:18]
        off_cfg_to_save = {"user_submitted_ics": True}
        cal_page_url = info["calendar_page_url"]
        cyc_url = info["cycle_ics_url"]
        ev_url = info["events_ics_url"]
        saved_cycle_len = info["cycle_length"]
        saved_mode = "ics"
        merged_events = info["event_ranges"]
        next_ext_events = (
            list(info["external_events"])
            if "external_events" in info
            else (None if ev_url else [])
        )
    school = db.upsert_school(
        school_key=target_key,
        name=display_name,
        short_name=short_name,
        calendar_mode=saved_mode,
        calendar_page_url=cal_page_url,
        cycle_ics_url=cyc_url,
        events_ics_url=ev_url,
        cycle_length=saved_cycle_len,
        offline_config=off_cfg_to_save,
    )
    db.update_school_cache(
        target_key,
        cycle_days=info["cycle_days"] or (existing_sch.get("cache_cycle_days") if existing_sch else {}) or {},
        event_ranges=merged_events,
        synced_at_ts=clock().timestamp(),
        synced_at_local=clock().strftime("%Y-%m-%d %H:%M HKT"),
        last_error=last_err,
        external_events=next_ext_events,
    )
    db.leave_managed_class(user_id)
    db.upsert_user(user_id, school_key=school["school_key"], clear_calibration=True)


@atomic
def save_calendar_ranges(
    db: TimetableDB, user_id: str, source: tuple[Any, ...],
    holidays_list: list[dict[str, str]], exams_list: list[dict[str, str]], compressed_list: list[dict[str, str]],
) -> bool:
    """Keep edits private and reject stale edits before forking or updating any school."""
    user = db.get_user(user_id)
    school_key = user.get("school_key") if user else None
    school = db.get_school(school_key) if school_key else None
    if not school or source != (editor_context(user), school.get("offline_config") or {}):
        return False
    off_cfg = dict(school.get("offline_config") or {})
    # Remove one mirrored occurrence per old editable range. A special event
    # can have the same tag or even the same title as an editable range.
    mirrors = Counter(
        (row.get("start"), row.get("end"), row.get("label"), tag)
        for key, tag in (("holidays", "holiday"), ("exams", "exam"), ("compressed", "compressed"))
        for row in off_cfg.get(key) or [] if isinstance(row, dict)
    )
    off_cfg["holidays"] = holidays_list
    off_cfg["exams"] = exams_list
    off_cfg["compressed"] = compressed_list

    has_live_ev_ics = bool((school.get("events_ics_url") or "").strip())
    raw_cached_ev = list(school.get("cache_events") or [])
    # Subsequent saves edit only offline_config. The remaining cache now
    # consists of independent events, even if a new manual range matches one.
    if off_cfg.get("_separate_calendar_events"):
        mirrors.clear()
    if not has_live_ev_ics and raw_cached_ev:
        off_cfg["_separate_calendar_events"] = True
    next_cached_ev = []
    for event in raw_cached_ev:
        tags = event.get("tags") or []
        if not has_live_ev_ics and len(tags) == 1:
            identity = (event.get("start"), event.get("end"), event.get("summary"), tags[0])
            if mirrors[identity]:
                mirrors[identity] -= 1
                continue
        next_cached_ev.append(event)

    # Copy-on-write isolation: never mutate a shared HK directory school, snapshot, demo, or another user's school in place!
    if db.is_school_shared_or_directory(school["school_key"], exclude_user_id=user_id):
        if off_cfg.get("directory_source") in ("ics_events", "web_calendar", "ics_events_only", "web_calendar_only"):
            off_cfg["cycle_length_placeholder"] = True
        off_cfg.pop("directory_source", None)
        off_cfg.pop("directory_site", None)
        off_cfg.setdefault("_calendar_origin", school["school_key"])
        target_key = f"fork-{secrets.token_hex(6)}"
        db.upsert_school(
            school_key=target_key,
            name=school["name"],
            short_name=school["short_name"],
            calendar_mode=school["calendar_mode"],
            calendar_page_url=school.get("calendar_page_url", ""),
            cycle_ics_url=school.get("cycle_ics_url", ""),
            events_ics_url=school.get("events_ics_url", ""),
            cycle_length=int(school["cycle_length"]),
            offline_config=off_cfg,
        )
        if school.get("cache_cycle_days") or next_cached_ev or has_live_ev_ics:
            db.update_school_cache(
                target_key,
                cycle_days=school.get("cache_cycle_days") or {},
                event_ranges=next_cached_ev,
                synced_at_ts=float(school.get("synced_at_ts") or 0.0) if has_live_ev_ics else 0.0,
                synced_at_local=(school.get("synced_at_local", "") if has_live_ev_ics else ""),
                last_error="",
            )
        else:
            db.update_school_cache(
                target_key,
                cycle_days={},
                event_ranges=[],
                synced_at_ts=0.0,
                synced_at_local="",
                last_error="",
            )
        if user and user.get("managed_class_id"):
            template = {**user["raw_class_template"], "personal_calendar": True}
            db.upsert_user(user_id, school_key=target_key, raw_class_template=template, clear_calibration=False)
        else:
            db.upsert_user(user_id, school_key=target_key, clear_calibration=False)
    else:
        db.upsert_school(
            school_key=school["school_key"],
            name=school["name"],
            short_name=school["short_name"],
            calendar_mode=school["calendar_mode"],
            calendar_page_url=school.get("calendar_page_url", ""),
            cycle_ics_url=school.get("cycle_ics_url", ""),
            events_ics_url=school.get("events_ics_url", ""),
            cycle_length=int(school["cycle_length"]),
            offline_config=off_cfg,
        )
        if not has_live_ev_ics and len(next_cached_ev) != len(raw_cached_ev):
            db.update_school_cache(
                school["school_key"],
                cycle_days=school.get("cache_cycle_days") or {},
                event_ranges=next_cached_ev,
                synced_at_ts=0.0,
                synced_at_local="",
                last_error="",
            )
    return True


SnapshotAdoption = tuple[dict[str, Any], dict[str, Any]]


def select_library_calendar(
    db: TimetableDB, user_id: str, revision: bytes, key: str, *, directory: bool,
) -> tuple[School | None, SnapshotAdoption | None, bytes]:
    """Return the post-selection revision while the same transaction is still held."""
    with current_profile(db, user_id, revision):
        bound = db.bind_existing_school(user_id, key) if directory else None
        adopted = None if directory else db.adopt_calendar_snapshot(user_id, key)
        return bound, adopted, timetable_revision(db.get_user(user_id))


def adopt_snapshot(
    db: TimetableDB, user_id: str, revision: bytes, snapshot_id: str,
) -> SnapshotAdoption | None:
    with current_profile(db, user_id, revision):
        return db.adopt_calendar_snapshot(user_id, snapshot_id)


def publish_snapshot(
    db: TimetableDB, user_id: str, revision: bytes, draft: dict[str, Any],
) -> SnapshotAdoption:
    """Publish and adopt together so an unsuccessful adoption cannot leave a new snapshot."""
    with current_profile(db, user_id, revision):
        snap = db.create_calendar_snapshot(
            school_name=draft["school_name"],
            academic_year=draft["academic_year"],
            calendar_payload=draft["calendar_payload"],
            calendar_mode=draft["calendar_mode"],
            cycle_length=int(draft["cycle_length"]),
            source_url=draft.get("source_url", ""),
            source_sha256=draft.get("source_sha256", ""),
            creator_user_id=user_id,
            initial_adopt_count=0,
        )
        adopted = db.adopt_calendar_snapshot(user_id, snap["snapshot_id"])
        if adopted is None:
            raise RuntimeError("New calendar snapshot could not be applied")
        return adopted
