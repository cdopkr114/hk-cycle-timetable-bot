"""Row conversion and shared SQL helpers for the timetable stores."""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    import threading
    import weakref
    from contextlib import AbstractContextManager
    from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from i18n import normalize_lang
from models import School, UserProfile

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]


SHARE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PUSH_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$", re.ASCII)


def _local_tz() -> timezone | ZoneInfo:
    name = (os.getenv("TIMEZONE") or "Asia/Hong_Kong").strip()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return timezone(timedelta(hours=8), name="HKT")


def infer_academic_year(ref_date: date | None = None) -> str:
    """Infer Hong Kong academic year string (e.g. '2026-27') from September start."""
    d = ref_date if ref_date is not None else datetime.now(_local_tz()).date()
    start_year = d.year if d.month >= 9 else d.year - 1
    return f"{start_year}-{(start_year + 1) % 100:02d}"


def normalize_academic_year(raw: str | None) -> str:
    """Normalize '2026-2027', '2026–27', '2026/2027', or '2026／27' into canonical '2026-27'."""
    s = (raw or "").strip()
    if not s:
        return ""
    m_long = re.fullmatch(r"(\d{4})\s*[-–—/／]\s*(\d{4})", s)
    if m_long:
        return f"{m_long.group(1)}-{m_long.group(2)[-2:]}"
    m_short = re.fullmatch(r"(\d{4})\s*[-–—/／]\s*(\d{2})", s)
    if m_short:
        return f"{m_short.group(1)}-{m_short.group(2)}"
    return s


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _parse_utc_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _escape_sql_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return copy.copy(default)
    try:
        parsed = json.loads(raw)
        if default is not None and not isinstance(parsed, type(default)):
            return copy.copy(default)
        return parsed
    except Exception:
        return copy.copy(default)


def _decode_calibration(raw: str | None) -> dict[str, Any] | None:
    """Strictly decode a stored calibration JSON dict, dropping malformed non-object payloads."""
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    cleaned = dict(parsed)
    if "suspended_dates" in cleaned:
        raw_susp = cleaned["suspended_dates"]
        if isinstance(raw_susp, list):
            cleaned["suspended_dates"] = [str(x).strip() for x in raw_susp if isinstance(x, str) and str(x).strip()]
        else:
            cleaned["suspended_dates"] = []
    return cleaned


def _template_has_lessons(tpl: Any) -> bool:
    """Return True if *tpl* is a dict containing at least one valid lesson entry."""
    if not isinstance(tpl, dict):
        return False
    grid = tpl.get("grid") if isinstance(tpl.get("grid"), dict) else tpl.get("cycle_days")
    if not isinstance(grid, dict):
        return False
    for lessons in grid.values():
        if not isinstance(lessons, list):
            continue
        for item in lessons:
            if isinstance(item, dict) and str(item.get("subject") or "").strip():
                return True
    return False


_UNSET: Any = object()


class StoredRows:
    """Convert storage records and clean up private schools shared across domains."""

    if TYPE_CHECKING:
        # Supplied by SQLiteStore on the composed TimetableDB instance.
        _conn: sqlite3.Connection
        _lock: threading.RLock
        _dm_batch_lock: threading.Lock
        _refresh_locks: weakref.WeakValueDictionary[str, threading.Lock]
        _file_backed: bool
        db_path: Path

        def transaction(self) -> AbstractContextManager[sqlite3.Cursor]:
            raise NotImplementedError

    @staticmethod
    def _row_to_school(row: sqlite3.Row | None) -> School | None:
        if row is None:
            return None
        return {
            "school_key": row["school_key"],
            "name": row["name"],
            "short_name": row["short_name"],
            "calendar_mode": row["calendar_mode"],
            "calendar_page_url": row["calendar_page_url"],
            "cycle_ics_url": row["cycle_ics_url"],
            "events_ics_url": row["events_ics_url"],
            "cycle_length": int(row["cycle_length"]),
            "offline_config": _json_loads(row["offline_config_json"], {}),
            "cache_cycle_days": _json_loads(row["cache_cycle_days_json"], {}),
            "cache_events": _json_loads(row["cache_events_json"], []),
            "cache_external_events": (
                _json_loads(row["cache_external_events_json"], [])
                if ("cache_external_events_json" in row.keys() and row["cache_external_events_json"])
                else None
            ),
            "synced_at_ts": float(row["synced_at_ts"] or 0),
            "synced_at_local": row["synced_at_local"],
            "last_error": row["last_error"],
            "cache_ttl_seconds": int(row["cache_ttl_seconds"] or 21600),
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_user(row: sqlite3.Row | None) -> UserProfile | None:
        if row is None:
            return None
        return {
            "discord_user_id": row["discord_user_id"],
            "school_key": row["school_key"],
            "class_name": row["class_name"],
            "homeroom": row["homeroom"],
            "electives_summary": row["electives_summary"],
            "bell_schedule": _json_loads(row["bell_schedule_json"], {}),
            "subjects": _json_loads(row["subjects_json"], {}),
            "cycle_days": _json_loads(row["cycle_days_json"], {}),
            "raw_class_template": _json_loads(row["raw_class_template_json"], {}),
            "day_tips": _json_loads(row["day_tips_json"], {}),
            "calibration": _decode_calibration(row["calibration_json"]),
            "dm_push_enabled": bool(row["dm_push_enabled"]),
            "dm_delivery_paused": bool(row["dm_delivery_paused"]),
            "dm_push_time": row["dm_push_time"] or "21:00",
            "dm_last_pushed_date": row["dm_last_pushed_date"] or "",
            "language": normalize_lang(row["language"]) if "language" in row.keys() else "zh-Hant",
            "managed_class_id": row["managed_class_id"] if "managed_class_id" in row.keys() else "",
            "synced_class_version": int(row["synced_class_version"] or 0) if "synced_class_version" in row.keys() else 0,
            "calibration_source": (row["calibration_source"] or "personal") if "calibration_source" in row.keys() else "personal",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_managed_class(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "class_id": row["class_id"],
            "join_code": row["join_code"],
            "manager_user_id": row["manager_user_id"],
            "school_key": row["school_key"],
            "school_name": row["school_name"],
            "class_name": row["class_name"],
            "homeroom": row["homeroom"],
            "template": _json_loads(row["template_json"], {}),
            "class_calibration": _decode_calibration(row["class_calibration_json"]),
            "version": int(row["version"] or 1),
            "last_change_note": row["last_change_note"] or "",
            "join_count": int(row["join_count"] or 0),
            "query_count": int(row["query_count"] or 0),
            "sync_push_count": int(row["sync_push_count"] or 0),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_snapshot(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "snapshot_id": row["snapshot_id"],
            "school_name": row["school_name"],
            "school_domain": row["school_domain"],
            "academic_year": row["academic_year"],
            "source_url": row["source_url"],
            "source_sha256": row["source_sha256"],
            "calendar_mode": row["calendar_mode"],
            "cycle_length": int(row["cycle_length"] or 6),
            "calendar_payload": _json_loads(row["calendar_payload_json"], {}),
            "creator_user_id": row["creator_user_id"],
            "adopt_count": int(row["adopt_count"] or 0),
            "created_at": row["created_at"],
        }

    _PRIVATE_SCHOOL_PREFIXES: tuple[str, ...] = (
        "offline-", "weekly-", "oddeven-", "fork-", "pack-", "usr-",
    )

    def _cleanup_orphan_private_school_unlocked(self, cur: sqlite3.Cursor, school_key: str | None) -> int:
        """Delete a private non-directory school row once no user, share code, or managed class references it."""
        skey = (school_key or "").strip()
        if not skey or skey == "demo-example-school" or skey.startswith("snap-"):
            return 0
        s_row = cur.execute(
            "SELECT offline_config_json FROM schools WHERE school_key = ?",
            (skey,),
        ).fetchone()
        if s_row is None:
            return 0
        off_cfg = _json_loads(s_row["offline_config_json"], {})
        if isinstance(off_cfg, dict) and off_cfg.get("directory_source"):
            return 0
        is_private = skey.startswith(self._PRIVATE_SCHOOL_PREFIXES) or bool(
            isinstance(off_cfg, dict) and off_cfg.get("user_submitted_ics")
        )
        if not is_private:
            return 0
        if cur.execute("SELECT 1 FROM users WHERE school_key = ? LIMIT 1", (skey,)).fetchone() is not None:
            return 0
        if cur.execute("SELECT 1 FROM share_codes WHERE school_key = ? LIMIT 1", (skey,)).fetchone() is not None:
            return 0
        if cur.execute("SELECT 1 FROM managed_classes WHERE school_key = ? LIMIT 1", (skey,)).fetchone() is not None:
            return 0
        cur.execute("DELETE FROM schools WHERE school_key = ?", (skey,))
        return cur.rowcount
