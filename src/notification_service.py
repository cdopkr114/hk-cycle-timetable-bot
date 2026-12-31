"""Optimistic updates and delivery decisions for timetable reminders."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from db import TimetableDB
from models import SchedulePayload, UserProfile
from profile_guard import StaleProfileError, calendar_revision, timetable_revision

DM_TIME_PRESETS = ["20:00", "20:30", "21:00", "21:30", "22:00", "22:30"]


@dataclass(slots=True)
class ReminderSettings:
    """One displayed revision. Consume it only after the transaction commits."""

    enabled: bool
    time: str
    revision: bytes
    used: bool = False

    @classmethod
    def from_user(cls, user: UserProfile | None) -> ReminderSettings:
        return cls(
            bool(user and user.get("dm_push_enabled")),
            (user.get("dm_push_time") if user else None) or "21:00",
            timetable_revision(user),
        )

    def matches(self, user: UserProfile | None) -> bool:
        return bool(
            user and not self.used
            and user["dm_push_enabled"] == self.enabled
            and user["dm_push_time"] == self.time
            and timetable_revision(user) == self.revision
        )

    def save(
        self, db: TimetableDB, user_id: str, clock: Callable[[], datetime], *,
        enabled: bool, chosen: str | None = None,
    ) -> tuple[UserProfile, bool]:
        """Apply the displayed action and its delivery marker in one transaction."""
        with db.transaction():
            user = db.get_user(user_id)
            if not self.matches(user):
                raise StaleProfileError
            updated = db.update_user_dm_push(user_id, enabled=enabled, push_time=chosen)
            if updated is None:
                raise StaleProfileError
            skip_tonight = False
            if enabled:
                now = clock()
                today = now.date().isoformat()
                slot = updated["dm_push_time"]
                skip_tonight = now.strftime("%H:%M") > slot or (
                    slot == self.time and updated["dm_last_pushed_date"] >= today
                )
                if skip_tonight:
                    db.mark_dm_pushed(user_id, max(today, updated["dm_last_pushed_date"]))
                elif chosen is not None and slot != self.time:
                    db.mark_dm_pushed(user_id, "")
        self.used = True
        return updated, skip_tonight


@dataclass(frozen=True, slots=True)
class DeliverySlot:
    time: str
    target_date: str

    def still_due(self, profile: UserProfile | None) -> bool:
        return bool(
            profile and profile.get("dm_push_enabled") and profile.get("dm_push_time") == self.time
            and (profile.get("dm_last_pushed_date") or "") < self.target_date
        )

    def class_advanced(self, before: UserProfile, after: UserProfile | None) -> bool:
        return (
            after is not None
            and self.still_due(after)
            and after.get("managed_class_id") == before.get("managed_class_id")
            and int(after.get("synced_class_version") or 0) > int(before.get("synced_class_version") or 0)
        )


def delivery_decision(
    payload: SchedulePayload, profile: UserProfile,
) -> Literal["retry", "skip", "send"]:
    record: Mapping[str, Any] = payload
    info = record.get("info") or {}
    if payload.get("has_live_ics") and info.get("live_ok") is False and not info.get("cycle_day"):
        # A failed refresh without a usable day may recover during the catch-up window.
        return "retry"
    if (
        payload.get("kind") != "single"
        or payload.get("not_found")
        or not info.get("cycle_day")
        # A missing key can be a partial import. Only an explicit empty day
        # (or a completely empty profile) is a known gap.
        or not any((profile.get("cycle_days") or {}).values())
        or (profile.get("cycle_days") or {}).get(str(info.get("cycle_day"))) == []
    ):
        return "skip"
    return "send"


def record_unsent_dm(
    db: TimetableDB, profile: UserProfile, target_date: str, *, disable: bool,
    expected_calendar: bytes | None = None,
) -> bool:
    """Do not apply a stale skip or delivery failure to a newly edited profile."""
    uid = profile["discord_user_id"]
    with db.transaction():
        if db.get_user(uid) != profile:
            return False
        if expected_calendar is not None and calendar_revision(db, profile["school_key"]) != expected_calendar:
            return False
        if disable:
            db.update_user_dm_push(uid, enabled=False, delivery_failed=True)
        else:
            db.mark_dm_pushed(uid, target_date)
        return True
