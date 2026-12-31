"""Static contracts for decoded storage records and schedule results.

These are ordinary dictionaries at runtime. Optional keys indicate absent data,
whereas a required nullable key is always emitted by the corresponding builder.
"""

from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict


class Lesson(TypedDict):
    period: int
    subject: str
    time: NotRequired[str]
    teacher: NotRequired[str]
    room: NotRequired[str]
    note: NotRequired[str]
    room_override: NotRequired[dict[str, str]]


class CalendarEvent(TypedDict):
    start: str
    end: str
    summary: str
    tags: NotRequired[list[str]]


class School(TypedDict):
    school_key: str
    name: str
    short_name: str
    calendar_mode: str
    calendar_page_url: str
    cycle_ics_url: str
    events_ics_url: str
    cycle_length: int
    offline_config: dict[str, Any]
    cache_cycle_days: dict[str, int]
    cache_events: list[CalendarEvent]
    cache_external_events: list[CalendarEvent] | None
    synced_at_ts: float
    synced_at_local: str
    last_error: str
    cache_ttl_seconds: int
    updated_at: str


class UserProfile(TypedDict):
    discord_user_id: str
    school_key: str | None
    class_name: str
    homeroom: str
    electives_summary: str
    bell_schedule: dict[str, Any]
    subjects: dict[str, Any]
    cycle_days: dict[str, list[Lesson]]
    raw_class_template: dict[str, Any]
    day_tips: dict[str, str]
    calibration: dict[str, Any] | None
    dm_push_enabled: bool
    dm_delivery_paused: bool
    dm_push_time: str
    dm_last_pushed_date: str
    language: str
    managed_class_id: str
    synced_class_version: int
    calibration_source: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class MemberChange:
    """A missing timetable means an update limited to version and calibration."""

    user_id: str
    previous_school: str | None
    calibration: dict[str, Any] | None
    source: str
    preserved: bool
    timetable: dict[str, Any] | None


class DayInfo(TypedDict):
    date: str
    weekday: str
    is_weekend: bool
    cycle_day: int | None
    cycle_label: str
    events: list[str]
    is_holiday: bool
    is_compressed: bool
    compressed_times_set: bool
    compressed_end_pending: bool
    explicitly_empty: bool
    is_exam: bool
    lessons: list[Lesson]
    tip: str
    synced_at_local: str
    live_ok: bool
    calibration_applied: bool
    calendar_mode: str
    language: str


class ClassSync(TypedDict):
    class_id: str
    class_name: str
    version: int
    last_change_note: str
    updated_at: str
    calibration_from_class: bool


class UnconfiguredSchedule(TypedDict):
    kind: Literal["unconfigured"]
    language: str


class _ScheduleBase(TypedDict):
    mode: str
    language: str
    calibration_active: NotRequired[bool]
    calendar_mode: NotRequired[str]
    has_live_ics: NotRequired[bool]
    class_sync: NotRequired[ClassSync]


class ScheduleError(_ScheduleBase):
    kind: Literal["error"]
    message: str
    synced_at_local: str


class WeekSchedule(_ScheduleBase):
    kind: Literal["week"]
    start_date: str
    end_date: str
    today_iso: str
    days: list[DayInfo]
    synced_at_local: str
    sync_banner: dict[str, Any] | None


class CycleSchedule(_ScheduleBase):
    kind: Literal["cycle"]
    cycle_day: int
    cycle_label: str
    lessons: list[Lesson]
    tip: str
    synced_at_local: str
    sync_banner: dict[str, Any] | None


class SingleSchedule(_ScheduleBase):
    kind: Literal["single"]
    heading_prefix: str
    relative_label: str
    info: DayInfo
    live_status: dict[str, Any] | None
    intervening_events: list[dict[str, Any]]
    sync_banner: dict[str, Any] | None
    delta_days: NotRequired[int]
    not_found: NotRequired[bool]


ConfiguredSchedule = ScheduleError | WeekSchedule | CycleSchedule | SingleSchedule
SchedulePayload = ConfiguredSchedule | UnconfiguredSchedule
