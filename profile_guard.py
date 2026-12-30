"""Profile versions and atomic checks shared by timetable and class services."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from db import TimetableDB
from domain_errors import ErrorCode, InputError

STALE_FORM = "班別或課表已變更，請重新開啟 `/class` 後再試。"


def editor_context(user: Mapping[str, Any] | None) -> tuple[Any, ...]:
    """Identify the school, class version, and import generation from which a form was opened."""
    raw_tpl = (user or {}).get("raw_class_template") or {}
    return tuple((user or {}).get(key) for key in (
        "school_key", "managed_class_id", "synced_class_version", "class_name", "created_at",
    )) + (raw_tpl.get("import_nonce"),)


class StaleProfileError(InputError):
    """The profile changed while a form or file was pending."""

    def __init__(self, message: str = STALE_FORM) -> None:
        super().__init__(ErrorCode.STALE, message)


def timetable_revision(user: Mapping[str, Any] | None) -> bytes:
    # Avoid keeping another full copy of the timetable for each abandoned form.
    # Notification and language changes do not conflict with timetable edits.
    state = editor_context(user) + tuple((user or {}).get(k) for k in (
        "homeroom", "raw_class_template", "cycle_days", "bell_schedule", "subjects", "calibration", "day_tips",
    ))
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).digest()


def calendar_revision(db: TimetableDB, key: str | None) -> bytes:
    """Track in-place calendar edits even if the user row is unchanged."""
    school = db.get_school(key) if key else None
    if not school:
        return b""
    state = tuple(school.get(k) for k in (
        "school_key", "calendar_mode", "cycle_length", "offline_config",
        "cycle_ics_url", "events_ics_url", "cache_cycle_days", "cache_events",
    ))
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).digest()


@contextmanager
def current_profile(db: TimetableDB, uid: str, revision: bytes) -> Iterator[None]:
    """Compare and write in the same transaction, after all network I/O."""
    with db.transaction():
        if timetable_revision(db.get_user(uid)) != revision:
            raise StaleProfileError(STALE_FORM)
        yield
