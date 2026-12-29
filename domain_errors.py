"""Stable error identifiers for business rules, separate from localized wording."""
from __future__ import annotations

from enum import StrEnum

from i18n import normalize_lang, tr


class ErrorCode(StrEnum):
    STALE = "stale"
    NO_PROFILE = "no_profile"
    NO_LESSONS = "no_lessons"
    NO_CLASS = "no_class"
    PUBLISH_DENIED = "publish_denied"
    CALIBRATE_DENIED = "calibrate_denied"
    EXPORT_DENIED = "export_denied"
    JOIN_CONFLICT = "join_conflict"
    IMPORT_CONFLICT = "import_conflict"
    EMPTY_PACK = "empty_pack"
    PACK_SIZE = "pack_size"
    JSON_FORMAT = "json_format"
    PACK_ROOT = "pack_root"
    PACK_VERSION = "pack_version"
    MISSING_TEMPLATE = "missing_template"
    BAD_TEMPLATE = "bad_template"
    BAD_URL = "bad_url"
    CALIBRATION = "calibration"
    OFFLINE_CONFIG = "offline_config"
    CACHE_SIZE = "cache_size"
    SNAPSHOT = "snapshot"
    SUSPENDED = "suspended"
    DATE_FORMAT = "date_format"
    DATE_RANGE = "date_range"
    RANGE_LIMIT = "range_limit"
    WEEK = "week"
    SUSPENSION_REQUIRED = "suspension_required"
    SUSPENSION_LIMIT = "suspension_limit"
    ANCHOR_CLOSED = "anchor_closed"
    DAY_FORMAT = "day_format"
    DAY_LIMIT = "day_limit"
    SCHOOL = "school"
    PACK_FIELDS = "pack_fields"


_ENGLISH = {
    ErrorCode.STALE: 'Class or timetable changed. Reopen `/class` and try again.',
    ErrorCode.NO_PROFILE: 'No personal timetable yet. Please finish `/setup` first.',
    ErrorCode.NO_LESSONS: 'No class timetable imported yet — cannot publish a class template.',
    ErrorCode.NO_CLASS: 'Managed class not found.',
    ErrorCode.PUBLISH_DENIED: 'Only the class manager can push timetable updates.',
    ErrorCode.CALIBRATE_DENIED: 'Only the class manager can broadcast class calibration.',
    ErrorCode.EXPORT_DENIED: 'Only the class manager can export the class deployment pack.',
    ErrorCode.JOIN_CONFLICT: 'You already manage a class. Please disband it in `/class` before joining another.',
    ErrorCode.IMPORT_CONFLICT: 'You already manage a class. Please disband it in `/class` before importing a new pack.',
    ErrorCode.EMPTY_PACK: 'Class pack JSON is empty.',
    ErrorCode.PACK_SIZE: 'Class pack exceeds the 512 KB limit.',
    ErrorCode.JSON_FORMAT: 'Invalid JSON format in class pack.',
    ErrorCode.PACK_ROOT: 'Class pack root must be a JSON object.',
    ErrorCode.PACK_VERSION: 'Unsupported class pack schema version (requires `b2c2b_class_pack_v1`).',
    ErrorCode.MISSING_TEMPLATE: 'Class pack is missing a valid `template` object.',
    ErrorCode.BAD_TEMPLATE: 'Timetable template validation failed.',
    ErrorCode.BAD_URL: 'Calendar URL inside class pack failed SSRF security validation.',
    ErrorCode.CALIBRATION: 'Invalid `class_calibration` fields in class pack.',
    ErrorCode.OFFLINE_CONFIG: 'Invalid `offline_config` fields in class pack.',
    ErrorCode.CACHE_SIZE: 'Invalid calendar data or too many entries. Limit 1000 dates and 1000 events per class pack.',
    ErrorCode.SNAPSHOT: 'Invalid `snapshot_cache` fields in class pack.',
    ErrorCode.SUSPENDED: 'Invalid `suspended_dates` entries in class pack.',
    ErrorCode.DATE_FORMAT: 'Invalid date. Use YYYY-MM-DD.',
    ErrorCode.DATE_RANGE: 'Invalid date range (use `YYYY-MM-DD..YYYY-MM-DD`).',
    ErrorCode.RANGE_LIMIT: 'Date range exceeds 180 days — please check the year.',
    ErrorCode.WEEK: 'Please enter `Week A`, `Week B`, `Odd`, or `Even`.',
    ErrorCode.SUSPENSION_REQUIRED: 'Please enter at least one suspended date (YYYY-MM-DD).',
    ErrorCode.SUSPENSION_LIMIT: 'Total suspended dates cannot exceed 366 days.',
    ErrorCode.ANCHOR_CLOSED: 'Effective date {date} cannot also be in suspended dates (use the day classes resume)!',
    ErrorCode.DAY_FORMAT: 'Please enter a number 1–{limit} or `Day X` (e.g. `3` or `Day 3`).',
    ErrorCode.DAY_LIMIT: 'Day must be between 1 and {limit}.',
    ErrorCode.SCHOOL: 'Invalid school or school calendar in class pack.',
    ErrorCode.PACK_FIELDS: 'Invalid calendar fields in class pack.',
}


class InputError(ValueError):
    def __init__(self, code: ErrorCode, message: str, **fields: str | int) -> None:
        super().__init__(message)
        self.code = code
        self.fields = fields


class AccessError(PermissionError):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


def localized_error(error: Exception | str, lang: str) -> str:
    text = str(error)
    if isinstance(error, (InputError, AccessError)):
        fields = error.fields if isinstance(error, InputError) else {}
        return tr(lang, text, _ENGLISH[error.code].format(**fields))
    # Older callers may already have localized the exception before handing it off.
    if normalize_lang(lang) == "en" and any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return "Operation could not be completed. Please double-check your input and try again."
    return tr(lang, text, text)
