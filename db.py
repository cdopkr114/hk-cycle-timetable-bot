#!/usr/bin/env python3
"""
db.py
Two-tier SQLite persistence layer (schools shared cache + per-user isolated profiles
+ 10-second classmate share codes + per-user cooldown limiter).
Zero chat logs, real names, or student IDs are ever stored.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from i18n import normalize_lang

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "timetable.db"
SHARE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PUSH_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$", re.ASCII)
_BACKUP_NAME_RE = re.compile(r"timetable-[0-9]{8}-[0-9]{6}(?:-[0-9]{6}(?:-[0-9]+)?)?\.db")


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


class CooldownManager:
    """Lightweight in-memory per-(user, action) rate limiter with bounded memory."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._expires_at: dict[tuple[str, str], float] = {}
        self._last_prune_ts: float = 0.0

    def check_and_touch(self, user_id: str, action: str, cooldown_seconds: float) -> float:
        """
        Return 0.0 if allowed (and record expiry timestamp), or remaining wait seconds > 0.
        """
        now = time.monotonic()
        key = (str(user_id), action)
        with self._lock:
            exp = self._expires_at.get(key)
            if exp is not None and now < exp:
                return max(0.1, round(exp - now, 1))
            self._expires_at[key] = now + max(0.0, float(cooldown_seconds))
            # Prune expired entries lazily without O(N^2) copy storms on every touch
            n = len(self._expires_at)
            if n > 4096 or (n > 2048 and now - self._last_prune_ts >= 30.0):
                self._expires_at = {k: v for k, v in self._expires_at.items() if v > now}
                if len(self._expires_at) > 4096:
                    keep = sorted(self._expires_at.items(), key=lambda kv: kv[1], reverse=True)[:3072]
                    self._expires_at = dict(keep)
                self._last_prune_ts = now
            return 0.0


_UNSET: Any = object()
_P = ParamSpec("_P")
_T = TypeVar("_T")


def atomic(func: Callable[Concatenate[TimetableDB, _P], _T]) -> Callable[Concatenate[TimetableDB, _P], _T]:
    """Run a synchronous service operation in one database transaction."""
    @wraps(func)
    def wrapped(db: TimetableDB, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        with db.transaction():
            return func(db, *args, **kwargs)

    return wrapped


class TimetableDB:
    """Thread-safe SQLite store with dual-tier school cache and user timetable isolation."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        raw_path = db_path or os.getenv("DB_PATH") or DEFAULT_DB_PATH
        raw_str = str(raw_path).strip() or str(DEFAULT_DB_PATH)
        self._is_special_uri = raw_str == ":memory:" or raw_str.startswith("file:")
        self._lock = threading.RLock()
        self._backup_lock = threading.Lock()
        self._dm_batch_lock = threading.Lock()
        self._refresh_locks: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
        if self._is_special_uri:
            self.db_path = Path(raw_str)
            self._conn = sqlite3.connect(raw_str, check_same_thread=False, uri=raw_str.startswith("file:"))
        else:
            p = Path(raw_str)
            if not p.is_absolute():
                p = BASE_DIR / p
            p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.db_path = p
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            # SQLite resolves URI escapes, query parameters and in-memory modes.
            # A file: URI may still refer to the live file in the rotation directory.
            filename = self._conn.execute("PRAGMA database_list").fetchone()["file"]
            self._file_backed = bool(filename)
            if self._file_backed and self._is_special_uri:
                self.db_path = Path(filename)
            self._init_schema()
        except BaseException:
            self._conn.close()
            raise
        if self._file_backed:
            for p_item in (
                self.db_path,
                Path(f"{self.db_path}-wal"),
                Path(f"{self.db_path}-shm"),
            ):
                try:
                    if not p_item.is_symlink() and p_item.is_file():
                        os.chmod(p_item, 0o600)
                except OSError:
                    pass

    def _init_schema(self) -> None:
        # executescript starts outside a transaction. Begin inside the script
        # so a failure in a later ALTER/INDEX rolls back the entire migration.
        with self._lock, self._conn:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA busy_timeout=5000;")
            cur.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS schools (
                    school_key TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    short_name TEXT NOT NULL DEFAULT '',
                    calendar_mode TEXT NOT NULL DEFAULT 'ics',
                    calendar_page_url TEXT NOT NULL DEFAULT '',
                    cycle_ics_url TEXT NOT NULL DEFAULT '',
                    events_ics_url TEXT NOT NULL DEFAULT '',
                    cycle_length INTEGER NOT NULL DEFAULT 6,
                    offline_config_json TEXT NOT NULL DEFAULT '{}',
                    cache_cycle_days_json TEXT NOT NULL DEFAULT '{}',
                    cache_events_json TEXT NOT NULL DEFAULT '[]',
                    cache_external_events_json TEXT NOT NULL DEFAULT '',
                    synced_at_ts REAL NOT NULL DEFAULT 0,
                    synced_at_local TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    cache_ttl_seconds INTEGER NOT NULL DEFAULT 21600,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS users (
                    discord_user_id TEXT PRIMARY KEY,
                    school_key TEXT REFERENCES schools(school_key) ON DELETE SET NULL,
                    class_name TEXT NOT NULL DEFAULT '',
                    homeroom TEXT NOT NULL DEFAULT '',
                    electives_summary TEXT NOT NULL DEFAULT '',
                    bell_schedule_json TEXT NOT NULL DEFAULT '{}',
                    subjects_json TEXT NOT NULL DEFAULT '{}',
                    cycle_days_json TEXT NOT NULL DEFAULT '{}',
                    raw_class_template_json TEXT NOT NULL DEFAULT '{}',
                    day_tips_json TEXT NOT NULL DEFAULT '{}',
                    calibration_json TEXT NOT NULL DEFAULT '',
                    dm_push_enabled INTEGER NOT NULL DEFAULT 0,
                    dm_push_time TEXT NOT NULL DEFAULT '21:00',
                    dm_last_pushed_date TEXT NOT NULL DEFAULT '',
                    language TEXT NOT NULL DEFAULT 'zh-Hant',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS share_codes (
                    code TEXT PRIMARY KEY,
                    creator_user_id TEXT NOT NULL,
                    school_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    use_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS calendar_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    school_name TEXT NOT NULL,
                    school_domain TEXT NOT NULL DEFAULT '',
                    academic_year TEXT NOT NULL,
                    source_url TEXT NOT NULL DEFAULT '',
                    source_sha256 TEXT NOT NULL DEFAULT '',
                    calendar_mode TEXT NOT NULL DEFAULT 'snapshot',
                    cycle_length INTEGER NOT NULL DEFAULT 6,
                    calendar_payload_json TEXT NOT NULL,
                    creator_user_id TEXT NOT NULL DEFAULT '',
                    adopt_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS managed_classes (
                    class_id TEXT PRIMARY KEY,
                    join_code TEXT NOT NULL UNIQUE,
                    manager_user_id TEXT NOT NULL,
                    school_key TEXT REFERENCES schools(school_key) ON DELETE SET NULL,
                    school_name TEXT NOT NULL DEFAULT '',
                    class_name TEXT NOT NULL DEFAULT '',
                    homeroom TEXT NOT NULL DEFAULT '',
                    template_json TEXT NOT NULL DEFAULT '{}',
                    class_calibration_json TEXT NOT NULL DEFAULT '',
                    version INTEGER NOT NULL DEFAULT 1,
                    last_change_note TEXT NOT NULL DEFAULT '',
                    join_count INTEGER NOT NULL DEFAULT 0,
                    query_count INTEGER NOT NULL DEFAULT 0,
                    sync_push_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS calendar_snapshot_adoptions (
                    snapshot_id TEXT NOT NULL,
                    user_hash TEXT NOT NULL,
                    PRIMARY KEY (snapshot_id, user_hash)
                );

                CREATE INDEX IF NOT EXISTS idx_users_school_key ON users(school_key);
                CREATE INDEX IF NOT EXISTS idx_share_codes_creator ON share_codes(creator_user_id);
                CREATE INDEX IF NOT EXISTS idx_cal_snap_year ON calendar_snapshots(academic_year);
                CREATE INDEX IF NOT EXISTS idx_cal_snap_domain ON calendar_snapshots(school_domain);
                CREATE INDEX IF NOT EXISTS idx_cal_snap_sha ON calendar_snapshots(source_sha256);
                CREATE INDEX IF NOT EXISTS idx_managed_classes_manager ON managed_classes(manager_user_id);
                CREATE INDEX IF NOT EXISTS idx_managed_classes_join_code ON managed_classes(join_code);
                CREATE INDEX IF NOT EXISTS idx_managed_classes_school ON managed_classes(school_key);
                """
            )
            # Backwards-compatible column migration for pre-v2.1 / pre-B2C2B / R4 databases
            school_cols = {
                row["name"]
                for row in cur.execute("PRAGMA table_info(schools)").fetchall()
            }
            if "cache_external_events_json" not in school_cols:
                cur.execute("ALTER TABLE schools ADD COLUMN cache_external_events_json TEXT NOT NULL DEFAULT ''")
            cols = {
                row["name"]
                for row in cur.execute("PRAGMA table_info(users)").fetchall()
            }
            for col_name, col_def in (
                ("class_name", "TEXT NOT NULL DEFAULT ''"),
                ("homeroom", "TEXT NOT NULL DEFAULT ''"),
                ("electives_summary", "TEXT NOT NULL DEFAULT ''"),
                ("bell_schedule_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("subjects_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("cycle_days_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("raw_class_template_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("day_tips_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("calibration_json", "TEXT NOT NULL DEFAULT ''"),
                ("dm_push_enabled", "INTEGER NOT NULL DEFAULT 0"),
                ("dm_push_time", "TEXT NOT NULL DEFAULT '21:00'"),
                ("dm_last_pushed_date", "TEXT NOT NULL DEFAULT ''"),
                ("language", "TEXT NOT NULL DEFAULT 'zh-Hant'"),
                ("managed_class_id", "TEXT NOT NULL DEFAULT ''"),
                ("synced_class_version", "INTEGER NOT NULL DEFAULT 0"),
                ("calibration_source", "TEXT NOT NULL DEFAULT 'personal'"),
                ("created_at", "TEXT NOT NULL DEFAULT ''"),
                ("updated_at", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in cols:
                    cur.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_def}")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_users_managed_class ON users(managed_class_id)")
            # Clean up retired empty legacy table from pre-v2.2 paid AI API era
            if cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_usage_log'").fetchone():
                legacy_cnt = int(cur.execute("SELECT COUNT(*) FROM ai_usage_log").fetchone()[0])
                if legacy_cnt == 0:
                    cur.execute("DROP TABLE ai_usage_log")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Cursor]:
        """Serialize a logical write across threads and nested repository calls.

        Inner writes release only their savepoint. Only the outermost scope can
        commit a publication, so a failed member update also rolls back its version.
        Never await or perform network I/O inside this synchronous scope.
        """
        with self._lock:
            nested = self._conn.in_transaction
            cur = self._conn.cursor()
            try:
                cur.execute("SAVEPOINT hktt_write" if nested else "BEGIN IMMEDIATE")
                try:
                    yield cur
                    if nested:
                        cur.execute("RELEASE hktt_write")
                    else:
                        self._conn.commit()
                except BaseException:
                    if nested and self._conn.in_transaction:
                        cur.execute("ROLLBACK TO hktt_write")
                        cur.execute("RELEASE hktt_write")
                    elif not nested:
                        self._conn.rollback()
                    raise
            finally:
                cur.close()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_school(row: sqlite3.Row | None) -> dict[str, Any] | None:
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
    def _row_to_user(row: sqlite3.Row | None) -> dict[str, Any] | None:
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

    # ---------- School operations ----------

    @contextmanager
    def calendar_refresh(self, school_key: str) -> Iterator[bool]:
        """Coalesce concurrent downloads without holding the SQLite lock during I/O."""
        with self._lock:
            lock = self._refresh_locks.setdefault(school_key, threading.Lock())
        first = lock.acquire(blocking=False)
        if not first:
            lock.acquire()
        try:
            yield first
        finally:
            lock.release()

    def find_directory_school_by_site(self, site_key: str) -> dict[str, Any] | None:
        """Find an existing non-user-submitted directory school matching *site_key* in offline_config.directory_site."""
        sk = (site_key or "").strip()
        if not sk:
            return None
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM schools WHERE {self._DIR_EXCLUDE_SQL} AND offline_config_json LIKE ?",
                (f'%"{sk}"%',),
            ).fetchall()
            for r in rows:
                sch = self._row_to_school(r)
                if sch is None:
                    continue
                off_cfg = sch.get("offline_config") or {}
                if (
                    isinstance(off_cfg, dict)
                    and not off_cfg.get("user_submitted_ics")
                    and off_cfg.get("directory_site") == sk
                ):
                    return sch
            return None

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

    def get_school(self, school_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM schools WHERE school_key = ?",
                (school_key,),
            ).fetchone()
            return self._row_to_school(row)

    def _upsert_school_unlocked(
        self,
        *,
        school_key: str,
        name: str = "",
        short_name: str = "",
        calendar_mode: str = "ics",
        calendar_page_url: str | None = None,
        cycle_ics_url: str | None = None,
        events_ics_url: str | None = None,
        cycle_length: int = 6,
        offline_config: dict[str, Any] | None = None,
        cache_ttl_seconds: int = 21600,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        existing = self._row_to_school(
            self._conn.execute("SELECT * FROM schools WHERE school_key = ?", (school_key,)).fetchone()
        )
        if existing is None:
            next_name = name
            next_short = short_name
            next_page_url = calendar_page_url or ""
            next_cycle_url = "" if (cycle_ics_url is None and calendar_mode in ("offline", "weekly", "odd_even")) else (cycle_ics_url or "")
            next_events_url = events_ics_url or ""
            next_off_cfg = _json_dumps(offline_config or {})
        else:
            next_name = name or existing["name"]
            next_short = short_name or existing["short_name"]
            next_page_url = existing["calendar_page_url"] if calendar_page_url is None else calendar_page_url
            if cycle_ics_url is not None:
                next_cycle_url = cycle_ics_url
            elif calendar_mode in ("offline", "weekly", "odd_even"):
                next_cycle_url = ""
            else:
                next_cycle_url = existing["cycle_ics_url"]
            next_events_url = existing["events_ics_url"] if events_ics_url is None else events_ics_url
            next_off_cfg = _json_dumps(offline_config if offline_config is not None else existing["offline_config"])

        self._conn.execute(
            """
            INSERT INTO schools (
                school_key, name, short_name, calendar_mode,
                calendar_page_url, cycle_ics_url, events_ics_url,
                cycle_length, offline_config_json, cache_ttl_seconds, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(school_key) DO UPDATE SET
                name = excluded.name,
                short_name = excluded.short_name,
                calendar_mode = excluded.calendar_mode,
                calendar_page_url = excluded.calendar_page_url,
                cycle_ics_url = excluded.cycle_ics_url,
                events_ics_url = excluded.events_ics_url,
                cycle_length = excluded.cycle_length,
                offline_config_json = excluded.offline_config_json,
                cache_ttl_seconds = excluded.cache_ttl_seconds,
                updated_at = excluded.updated_at
            """,
            (
                school_key,
                next_name,
                next_short,
                calendar_mode,
                next_page_url,
                next_cycle_url,
                next_events_url,
                int(cycle_length),
                next_off_cfg,
                int(cache_ttl_seconds),
                now,
            ),
        )
        if existing and (existing["cycle_ics_url"], existing["events_ics_url"]) != (next_cycle_url, next_events_url):
            # Static dates are independent of the events URL. Never carry
            # dates from a removed/replaced cycle feed into the new calendar.
            keep_static_days = (
                not existing["cycle_ics_url"] and not next_cycle_url
                and existing["calendar_mode"] == calendar_mode
            )
            self._update_school_cache_unlocked(
                school_key,
                cycle_days=existing["cache_cycle_days"] if keep_static_days else {},
                event_ranges=[],
                synced_at_ts=0,
                synced_at_local="",
                external_events=None,
            )
        return self._row_to_school(
            self._conn.execute("SELECT * FROM schools WHERE school_key = ?", (school_key,)).fetchone()
        )  # type: ignore[return-value]

    def upsert_school(
        self,
        *,
        school_key: str,
        name: str = "",
        short_name: str = "",
        calendar_mode: str = "ics",
        calendar_page_url: str | None = None,
        cycle_ics_url: str | None = None,
        events_ics_url: str | None = None,
        cycle_length: int = 6,
        offline_config: dict[str, Any] | None = None,
        cache_ttl_seconds: int = 21600,
    ) -> dict[str, Any]:
        with self.transaction():
            rec = self._upsert_school_unlocked(
                school_key=school_key,
                name=name,
                short_name=short_name,
                calendar_mode=calendar_mode,
                calendar_page_url=calendar_page_url,
                cycle_ics_url=cycle_ics_url,
                events_ics_url=events_ics_url,
                cycle_length=cycle_length,
                offline_config=offline_config,
                cache_ttl_seconds=cache_ttl_seconds,
            )
            return rec

    def _update_school_cache_unlocked(
        self,
        school_key: str,
        *,
        cycle_days: dict[str, int],
        event_ranges: list[dict[str, Any]],
        synced_at_ts: float,
        synced_at_local: str,
        last_error: str = "",
        external_events: Any = _UNSET,
        cycle_length: int | None = None,
    ) -> None:
        set_parts = [
            "cache_cycle_days_json = ?",
            "cache_events_json = ?",
            "synced_at_ts = ?",
            "synced_at_local = ?",
            "last_error = ?",
            "updated_at = ?",
        ]
        params: list[Any] = [
            _json_dumps(cycle_days),
            _json_dumps(event_ranges),
            float(synced_at_ts),
            synced_at_local,
            last_error,
            _utc_now_iso(),
        ]
        if external_events is not _UNSET:
            set_parts.append("cache_external_events_json = ?")
            params.append("" if external_events is None else _json_dumps(external_events))
        if cycle_length is not None:
            set_parts.append("cycle_length = MAX(cycle_length, ?)")
            params.append(max(2, min(14, int(cycle_length))))
        params.append(school_key)
        self._conn.execute(
            f"UPDATE schools SET {', '.join(set_parts)} WHERE school_key = ?",
            params,
        )

    def update_school_cache(
        self,
        school_key: str,
        *,
        cycle_days: dict[str, int],
        event_ranges: list[dict[str, Any]],
        synced_at_ts: float,
        synced_at_local: str,
        last_error: str = "",
        external_events: Any = _UNSET,
        cycle_length: int | None = None,
    ) -> None:
        with self.transaction():
            self._update_school_cache_unlocked(
                school_key,
                cycle_days=cycle_days,
                event_ranges=event_ranges,
                synced_at_ts=synced_at_ts,
                synced_at_local=synced_at_local,
                last_error=last_error,
                external_events=external_events,
                cycle_length=cycle_length,
            )

    def list_active_ics_schools(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT s.*
                FROM schools s
                WHERE (
                    (s.calendar_mode IN ('ics', 'hybrid') AND s.cycle_ics_url != '')
                    OR s.events_ics_url != ''
                )
                AND (
                    EXISTS (SELECT 1 FROM users u WHERE u.school_key = s.school_key)
                    OR EXISTS (SELECT 1 FROM managed_classes mc WHERE mc.school_key = s.school_key)
                )
                """
            ).fetchall()
            return [self._row_to_school(r) for r in rows if r is not None]  # type: ignore[misc]

    def count_ics_schools(self) -> int:
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT COUNT(*) FROM schools
                WHERE {self._DIR_EXCLUDE_SQL}
                  AND calendar_mode IN ('ics', 'hybrid')
                  AND cycle_ics_url != ''
                """
            ).fetchone()
            return int(row[0]) if row is not None else 0

    _DIR_EXCLUDE_SQL = (
        "school_key NOT LIKE 'fork-%' "
        "AND school_key NOT LIKE 'snap-%' "
        "AND school_key NOT LIKE 'offline-%' "
        "AND school_key NOT LIKE 'weekly-%' "
        "AND school_key NOT LIKE 'oddeven-%' "
        "AND school_key NOT LIKE 'pack-%' "
        "AND school_key NOT LIKE 'usr-%' "
        "AND school_key != 'demo-example-school' "
        "AND json_valid(offline_config_json) "
        "AND COALESCE(json_extract(offline_config_json, '$.user_submitted_ics'), 0) != 1"
    )

    def count_directory_schools(self) -> dict[str, int]:
        """Count pre-indexed schools in `schools` table broken down by mutually-exclusive source type."""
        ex = self._DIR_EXCLUDE_SQL
        with self._lock:
            ics_cycle = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM schools WHERE {ex} AND calendar_mode IN ('ics', 'hybrid') AND cycle_ics_url != ''"
                ).fetchone()[0]
            )
            ics_events = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM schools "
                    f"WHERE {ex} AND NOT (calendar_mode IN ('ics', 'hybrid') AND cycle_ics_url != '') "
                    "AND events_ics_url != ''"
                ).fetchone()[0]
            )
            web_cal = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM schools "
                    f"WHERE {ex} AND NOT (calendar_mode IN ('ics', 'hybrid') AND cycle_ics_url != '') "
                    "AND events_ics_url = '' AND calendar_page_url != '' AND calendar_mode != 'snapshot'"
                ).fetchone()[0]
            )
            return {
                "ics_cycle": ics_cycle,
                "ics_events": ics_events,
                "web_calendar": web_cal,
                "total": ics_cycle + ics_events + web_cal,
            }

    def search_ics_schools(self, query: str = "", *, limit: int = 20) -> list[dict[str, Any]]:
        q = (query or "").strip()
        clauses = [self._DIR_EXCLUDE_SQL, "calendar_mode IN ('ics', 'hybrid')", "cycle_ics_url != ''"]
        params: list[Any] = []
        if q:
            like = f"%{_escape_sql_like(q)}%"
            clauses.append(
                "(LOWER(name) LIKE LOWER(?) ESCAPE '\\' OR LOWER(short_name) LIKE LOWER(?) ESCAPE '\\' "
                "OR LOWER(calendar_page_url) LIKE LOWER(?) ESCAPE '\\' OR LOWER(school_key) LIKE LOWER(?) ESCAPE '\\')"
            )
            params.extend([like, like, like, like])
        sql = (
            "SELECT * FROM schools WHERE "
            + " AND ".join(clauses)
            + " ORDER BY name COLLATE NOCASE ASC LIMIT ?"
        )
        params.append(max(1, min(limit, 50)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_school(r) for r in rows if r is not None]  # type: ignore[misc]

    def search_directory_schools(self, query: str = "", *, limit: int = 20) -> list[dict[str, Any]]:
        """
        Search all pre-indexed schools (live cycle .ics, live events .ics, and official web calendars),
        prioritized by fidelity: cycle .ics > events .ics > web calendar.
        """
        q = (query or "").strip()
        clauses = [
            self._DIR_EXCLUDE_SQL,
            "("
            "(calendar_mode IN ('ics', 'hybrid') AND cycle_ics_url != '') "
            "OR events_ics_url != '' "
            "OR (calendar_page_url != '' AND calendar_mode != 'snapshot')"
            ")",
        ]
        params: list[Any] = []
        if q:
            like = f"%{_escape_sql_like(q)}%"
            clauses.append(
                "(LOWER(name) LIKE LOWER(?) ESCAPE '\\' OR LOWER(short_name) LIKE LOWER(?) ESCAPE '\\' "
                "OR LOWER(calendar_page_url) LIKE LOWER(?) ESCAPE '\\' OR LOWER(school_key) LIKE LOWER(?) ESCAPE '\\')"
            )
            params.extend([like, like, like, like])
        sql = (
            "SELECT * FROM schools WHERE "
            + " AND ".join(clauses)
            + " ORDER BY "
            "CASE "
            "  WHEN calendar_mode IN ('ics', 'hybrid') AND cycle_ics_url != '' THEN 0 "
            "  WHEN events_ics_url != '' THEN 1 "
            "  ELSE 2 "
            "END ASC, "
            "name COLLATE NOCASE ASC LIMIT ?"
        )
        params.append(max(1, min(limit, 50)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_school(r) for r in rows if r is not None]  # type: ignore[misc]

    def bind_existing_school(self, discord_user_id: str | int, school_key: str) -> dict[str, Any] | None:
        uid = str(discord_user_id)
        with self.transaction():
            school = self.get_school(school_key)
            if school is None:
                return None
            self.leave_managed_class(uid)
            self.upsert_user(uid, school_key=school["school_key"], clear_calibration=True)
            return school

    def is_school_shared_or_directory(self, school_key: str, *, exclude_user_id: str | int = "") -> bool:
        """
        Return True if *school_key* is a pre-indexed HK public directory school, an immutable
        snapshot school ('snap-*'), the shared demo school, OR is referenced by any other user
        or active share code (so personal edits must copy-on-write fork).
        """
        skey = (school_key or "").strip()
        if not skey:
            return False
        if skey.startswith("snap-") or skey == "demo-example-school":
            return True
        uid = str(exclude_user_id) if exclude_user_id else ""
        with self._lock:
            school = self.get_school(skey)
            if school is None:
                return False
            off_cfg = school.get("offline_config") or {}
            if isinstance(off_cfg, dict) and off_cfg.get("directory_source"):
                return True
            other_user = self._conn.execute(
                "SELECT 1 FROM users WHERE school_key = ? AND discord_user_id != ? LIMIT 1",
                (skey, uid),
            ).fetchone()
            if other_user is not None:
                return True
            other_cls = self._conn.execute(
                "SELECT 1 FROM managed_classes WHERE school_key = ? LIMIT 1",
                (skey,),
            ).fetchone()
            if other_cls is not None:
                return True
            # Include creator's own active share codes so edits never poison an unredeemed link
            now_utc = datetime.now(timezone.utc)
            sc_rows = self._conn.execute(
                "SELECT expires_at FROM share_codes WHERE school_key = ?",
                (skey,),
            ).fetchall()
            for r in sc_rows:
                exp_dt = _parse_utc_dt(r["expires_at"])
                if exp_dt is not None and exp_dt >= now_utc:
                    return True
            return False

    # ---------- User operations ----------

    def get_user(self, discord_user_id: str | int) -> dict[str, Any] | None:
        uid = str(discord_user_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE discord_user_id = ?",
                (uid,),
            ).fetchone()
            return self._row_to_user(row)

    def _upsert_user_unlocked(
        self,
        discord_user_id: str | int,
        *,
        school_key: str | None = None,
        class_name: str | None = None,
        homeroom: str | None = None,
        electives_summary: str | None = None,
        bell_schedule: dict[str, Any] | None = None,
        subjects: dict[str, Any] | None = None,
        cycle_days: dict[str, Any] | None = None,
        raw_class_template: dict[str, Any] | None = None,
        day_tips: dict[str, Any] | None = None,
        calibration: dict[str, Any] | None = None,
        clear_calibration: bool = False,
        calibration_source: str | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        uid = str(discord_user_id)
        now = _utc_now_iso()
        norm_lang = normalize_lang(language) if language is not None else None
        existing = self._row_to_user(
            self._conn.execute("SELECT * FROM users WHERE discord_user_id = ?", (uid,)).fetchone()
        )
        school_key_supplied = school_key is not None
        if school_key_supplied:
            cleaned_sk = str(school_key or "").strip()
            if not cleaned_sk:
                resolved_school_key: str | None = None
            elif self._conn.execute("SELECT 1 FROM schools WHERE school_key = ?", (cleaned_sk,)).fetchone() is not None:
                resolved_school_key = cleaned_sk
            else:
                # Nonexistent non-empty key: preserve existing binding rather than silently clearing to NULL
                resolved_school_key = existing["school_key"] if existing is not None else None
        else:
            resolved_school_key = existing["school_key"] if existing is not None else None

        allowed_cal_srcs = ("personal", "class", "personal_cleared")
        if calibration_source in allowed_cal_srcs:
            next_cal_src = calibration_source
        elif clear_calibration:
            next_cal_src = "personal"
        elif existing is not None:
            next_cal_src = str(existing.get("calibration_source") or "personal")
            if next_cal_src not in allowed_cal_srcs:
                next_cal_src = "personal"
        else:
            next_cal_src = "personal"

        if existing is None:
            next_cal = "" if clear_calibration or calibration is None else _json_dumps(calibration)
            next_cls = class_name or ""
            next_hr = homeroom or ""
            next_elec = electives_summary or ""
            next_bell = _json_dumps(bell_schedule or {})
            next_subj = _json_dumps(subjects or {})
            next_cd = _json_dumps(cycle_days or {})
            next_tpl = _json_dumps(raw_class_template or {})
            next_tips = _json_dumps(day_tips or {})
            next_lang = norm_lang or "zh-Hant"
        else:
            next_cal = (
                ""
                if clear_calibration
                else (_json_dumps(calibration) if calibration is not None else (_json_dumps(existing["calibration"]) if existing["calibration"] is not None else ""))
            )
            next_cls = class_name if class_name is not None else existing["class_name"]
            next_hr = homeroom if homeroom is not None else existing["homeroom"]
            next_elec = electives_summary if electives_summary is not None else existing["electives_summary"]
            next_bell = _json_dumps(bell_schedule if bell_schedule is not None else existing["bell_schedule"])
            next_subj = _json_dumps(subjects if subjects is not None else existing["subjects"])
            next_cd = _json_dumps(cycle_days if cycle_days is not None else existing["cycle_days"])
            next_tpl = _json_dumps(raw_class_template if raw_class_template is not None else existing["raw_class_template"])
            next_tips = _json_dumps(day_tips if day_tips is not None else existing["day_tips"])
            next_lang = norm_lang if norm_lang is not None else existing.get("language", "zh-Hant")

        self._conn.execute(
            """
            INSERT INTO users (
                discord_user_id, school_key, class_name, homeroom,
                electives_summary, bell_schedule_json, subjects_json,
                cycle_days_json, raw_class_template_json, day_tips_json,
                calibration_json, calibration_source, language, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(discord_user_id) DO UPDATE SET
                school_key = excluded.school_key,
                class_name = excluded.class_name,
                homeroom = excluded.homeroom,
                electives_summary = excluded.electives_summary,
                bell_schedule_json = excluded.bell_schedule_json,
                subjects_json = excluded.subjects_json,
                cycle_days_json = excluded.cycle_days_json,
                raw_class_template_json = excluded.raw_class_template_json,
                day_tips_json = excluded.day_tips_json,
                calibration_json = excluded.calibration_json,
                calibration_source = excluded.calibration_source,
                language = excluded.language,
                updated_at = excluded.updated_at
            """,
            (
                uid,
                resolved_school_key,
                next_cls,
                next_hr,
                next_elec,
                next_bell,
                next_subj,
                next_cd,
                next_tpl,
                next_tips,
                next_cal,
                next_cal_src,
                next_lang,
                now,
                now,
            ),
        )
        prev_sk = existing["school_key"] if existing is not None else None
        if prev_sk and prev_sk != resolved_school_key:
            gc_cur = self._conn.cursor()
            try:
                self._cleanup_orphan_private_school_unlocked(gc_cur, prev_sk)
            finally:
                gc_cur.close()
        return self._row_to_user(
            self._conn.execute("SELECT * FROM users WHERE discord_user_id = ?", (uid,)).fetchone()
        )  # type: ignore[return-value]

    def upsert_user(
        self,
        discord_user_id: str | int,
        *,
        school_key: str | None = None,
        class_name: str | None = None,
        homeroom: str | None = None,
        electives_summary: str | None = None,
        bell_schedule: dict[str, Any] | None = None,
        subjects: dict[str, Any] | None = None,
        cycle_days: dict[str, Any] | None = None,
        raw_class_template: dict[str, Any] | None = None,
        day_tips: dict[str, Any] | None = None,
        calibration: dict[str, Any] | None = None,
        clear_calibration: bool = False,
        calibration_source: str | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        with self.transaction():
            rec = self._upsert_user_unlocked(
                discord_user_id,
                school_key=school_key,
                class_name=class_name,
                homeroom=homeroom,
                electives_summary=electives_summary,
                bell_schedule=bell_schedule,
                subjects=subjects,
                cycle_days=cycle_days,
                raw_class_template=raw_class_template,
                day_tips=day_tips,
                calibration=calibration,
                clear_calibration=clear_calibration,
                calibration_source=calibration_source,
                language=language,
            )
            return rec

    def update_user_language(self, discord_user_id: str | int, language: str) -> dict[str, Any]:
        uid = str(discord_user_id)
        norm = normalize_lang(language)
        return self.upsert_user(uid, language=norm)

    def update_user_calibration(
        self,
        discord_user_id: str | int,
        calibration: dict[str, Any] | None,
        *,
        source: str = "personal",
    ) -> dict[str, Any] | None:
        uid = str(discord_user_id)
        if calibration is not None:
            cal_src = source if source in ("personal", "class") else "personal"
            cal_json = _json_dumps(calibration)
        else:
            cal_src = "personal_cleared" if source == "personal_cleared" else "personal"
            cal_json = ""
        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        with self.transaction() as cur:
            cur.execute(
                """
                UPDATE users
                SET calibration_json = ?, calibration_source = ?, updated_at = ?
                WHERE discord_user_id = ?
                """,
                (cal_json, cal_src, now_iso, uid),
            )
            if cur.rowcount == 0:
                return None
            return self.get_user(uid)

    # ---------- Nightly DM Push ----------

    @contextmanager
    def dm_dispatch_slot(self) -> Iterator[bool]:
        """Only one sender per database. Never hold a SQLite transaction over network I/O."""
        if not self._dm_batch_lock.acquire(blocking=False):
            yield False
            return
        fd = None
        try:
            if self._file_backed and fcntl is not None:
                # A separate, stable inode avoids interfering with SQLite's own
                # locks. Closing the descriptor releases the lock, even on exit.
                path = self.db_path.resolve()
                lock = path.with_name(path.name + ".dm.lock")
                fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    yield False
                    return
            yield True
        finally:
            try:
                if fd is not None:
                    os.close(fd)
            finally:
                self._dm_batch_lock.release()

    def update_user_dm_push(
        self,
        discord_user_id: str | int,
        *,
        enabled: bool,
        push_time: str | None = None,
    ) -> dict[str, Any] | None:
        uid = str(discord_user_id)
        if push_time is not None:
            cleaned_time = push_time.strip()
            if not PUSH_TIME_RE.fullmatch(cleaned_time):
                raise ValueError(f"推送時間格式無效：{push_time!r}（請使用 24 小時制 HH:MM，例如 21:00）")
        else:
            cleaned_time = None

        with self.transaction():
            existing = self.get_user(uid)
            if existing is None:
                return None
            next_time = cleaned_time if cleaned_time is not None else existing["dm_push_time"]
            self._conn.execute(
                """
                UPDATE users
                SET dm_push_enabled = ?,
                    dm_push_time = ?,
                    updated_at = ?
                WHERE discord_user_id = ?
                """,
                (1 if enabled else 0, next_time, _utc_now_iso(), uid),
            )
            return self.get_user(uid)

    def list_due_dm_push_users(
        self,
        local_date_iso: str,
        current_hm: str,
        *,
        max_lag_minutes: int = 45,
        lightweight: bool = False,
    ) -> list[dict[str, Any]]:
        hm_clean = (current_hm or "").strip()
        if not PUSH_TIME_RE.fullmatch(hm_clean):
            return []
        try:
            ref_date = date.fromisoformat(local_date_iso)
            cur_h, cur_m = (int(x) for x in hm_clean.split(":", 1))
            cur_mins = cur_h * 60 + cur_m
        except Exception:
            return []

        local_date_iso = ref_date.isoformat()
        yesterday_iso = (ref_date - timedelta(days=1)).isoformat() if ref_date > date.min else ""
        with self._lock:
            rows = self._conn.execute(
                "SELECT discord_user_id, dm_push_time, dm_last_pushed_date FROM users WHERE dm_push_enabled = 1"
            )
            due: list[dict[str, Any]] = []
            for r in rows:
                if r is None:
                    continue
                p_time = str(r["dm_push_time"] or "").strip()
                if not PUSH_TIME_RE.fullmatch(p_time):
                    continue
                ph, pm = (int(x) for x in p_time.split(":", 1))
                p_mins = ph * 60 + pm
                last_pushed = str(r["dm_last_pushed_date"] or "").strip()

                target_push_date = ""
                lag = cur_mins - p_mins
                if 0 <= lag <= max_lag_minutes and last_pushed < local_date_iso:
                    target_push_date = local_date_iso
                elif cur_mins < max_lag_minutes and (not last_pushed or last_pushed < yesterday_iso):
                    # Handle midnight rollover (e.g. scheduled 23:55, checked at 00:05) without re-pushing today's users
                    wrap_lag = (cur_mins + 1440) - p_mins
                    if 0 <= wrap_lag <= max_lag_minutes:
                        target_push_date = yesterday_iso
                if target_push_date:
                    user_obj = dict(r) if lightweight else self.get_user(r["discord_user_id"])
                    if user_obj is not None:
                        user_obj["_push_target_date"] = target_push_date
                        due.append(user_obj)
            return due

    def record_dm_delivery(self, profile: dict[str, Any], target_date: str) -> None:
        """A successful in-flight send only counts for its original profile and slot."""
        with self.transaction() as cur:
            cur.execute(
                "UPDATE users SET dm_last_pushed_date = ? "
                "WHERE discord_user_id = ? AND created_at = ? AND dm_push_time = ? "
                "AND dm_push_enabled = 1 AND COALESCE(dm_last_pushed_date, '') < ?",
                (target_date, profile["discord_user_id"], profile["created_at"],
                 profile["dm_push_time"], target_date),
            )

    def mark_dm_pushed(self, discord_user_id: str | int, local_date_iso: str) -> None:
        uid = str(discord_user_id)
        with self.transaction():
            self._conn.execute(
                "UPDATE users SET dm_last_pushed_date = ? WHERE discord_user_id = ?",
                (local_date_iso, uid),
            )

    # ---------- Immutable School Calendar Snapshots (Anti-Poisoning) ----------

    @staticmethod
    def normalize_source_url(url: str) -> tuple[str, str]:
        """Normalize source URL (auto-prepending https://, stripping credentials/fragment/trailing slashes/default ports)."""
        raw = (url or "").strip()
        if not raw:
            return "", ""
        if "://" not in raw and re.match(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/.*)?$", raw):
            raw = "https://" + raw
        try:
            parsed = urllib.parse.urlsplit(raw)
            port = parsed.port
        except ValueError:
            return "", ""
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host:
            return "", ""
        netloc = f"[{host}]" if ":" in host else host
        if port is not None and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
            netloc = f"{netloc}:{port}"
        clean_path = parsed.path.rstrip("/")
        clean_url = urllib.parse.urlunsplit((scheme, netloc, clean_path, parsed.query, ""))
        return clean_url, host

    def create_calendar_snapshot(
        self,
        *,
        school_name: str,
        academic_year: str,
        calendar_payload: dict[str, Any],
        calendar_mode: str = "snapshot",
        cycle_length: int = 6,
        source_url: str = "",
        source_sha256: str = "",
        creator_user_id: str | int = "",
        initial_adopt_count: int = 1,
    ) -> dict[str, Any]:
        """Insert a brand-new immutable calendar snapshot row (never overwrites existing IDs)."""
        norm_url, domain = self.normalize_source_url(source_url)
        sha_clean = (source_sha256 or "").strip().lower()
        clean_name = (school_name or "").strip()[:80]
        clean_year = normalize_academic_year(academic_year) or infer_academic_year()
        now = _utc_now_iso()
        uid = str(creator_user_id) if creator_user_id else ""

        with self.transaction():
            for _ in range(16):
                suffix = "".join(secrets.choice(SHARE_ALPHABET) for _ in range(6))
                snap_id = f"CAL-{suffix}"
                exists = self._conn.execute(
                    "SELECT 1 FROM calendar_snapshots WHERE snapshot_id = ?",
                    (snap_id,),
                ).fetchone()
                if exists is None:
                    self._conn.execute(
                        """
                        INSERT INTO calendar_snapshots (
                            snapshot_id, school_name, school_domain, academic_year,
                            source_url, source_sha256, calendar_mode, cycle_length,
                            calendar_payload_json, creator_user_id, adopt_count, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            snap_id,
                            clean_name,
                            domain,
                            clean_year,
                            norm_url,
                            sha_clean,
                            calendar_mode,
                            int(cycle_length),
                            _json_dumps(calendar_payload),
                            uid,
                            int(initial_adopt_count),
                            now,
                        ),
                    )
                    return self.get_calendar_snapshot(snap_id)  # type: ignore[return-value]
        raise RuntimeError("無法產生唯一校曆快照編號，請稍後再試。")

    def get_calendar_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        sid = (snapshot_id or "").strip().upper()
        if not sid:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM calendar_snapshots WHERE snapshot_id = ?",
                (sid,),
            ).fetchone()
            return self._row_to_snapshot(row)

    def count_calendar_snapshots(self) -> int:
        """Return total number of stored school calendar snapshots."""
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM calendar_snapshots").fetchone()
            return int(row[0]) if row is not None else 0

    def find_snapshot_by_exact_source(
        self,
        *,
        source_url: str = "",
        source_sha256: str = "",
        academic_year: str = "",
    ) -> dict[str, Any] | None:
        """
        Exact-match deduplication lookup by normalized source_url or exact file SHA-256.
        Intentionally avoids fuzzy perceptual image hashing (pHash) to prevent cross-class
        or cross-year false merges.
        """
        norm_url, _ = self.normalize_source_url(source_url)
        sha_clean = (source_sha256 or "").strip().lower()
        year_clean = normalize_academic_year(academic_year)
        if not norm_url and not sha_clean:
            return None

        with self._lock:
            if sha_clean:
                sha_clauses = ["source_sha256 = ?"]
                sha_params: list[Any] = [sha_clean]
                if year_clean:
                    sha_clauses.append("academic_year = ?")
                    sha_params.append(year_clean)
                sha_sql = (
                    "SELECT * FROM calendar_snapshots WHERE "
                    + " AND ".join(sha_clauses)
                    + " ORDER BY adopt_count DESC, created_at DESC LIMIT 1"
                )
                row = self._conn.execute(sha_sql, sha_params).fetchone()
                if row is not None:
                    return self._row_to_snapshot(row)
            if not norm_url:
                return None
            url_clauses = ["source_url = ?"]
            url_params: list[Any] = [norm_url]
            if year_clean:
                url_clauses.append("academic_year = ?")
                url_params.append(year_clean)
            url_sql = (
                "SELECT * FROM calendar_snapshots WHERE "
                + " AND ".join(url_clauses)
                + " ORDER BY adopt_count DESC, created_at DESC LIMIT 1"
            )
            row = self._conn.execute(url_sql, url_params).fetchone()
            return self._row_to_snapshot(row)

    def search_calendar_snapshots(
        self,
        query: str,
        *,
        academic_year: str = "",
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        q = (query or "").strip()
        year_clean = normalize_academic_year(academic_year)
        clauses: list[str] = []
        params: list[Any] = []
        if q:
            like = f"%{_escape_sql_like(q)}%"
            clauses.append(
                "(LOWER(school_name) LIKE LOWER(?) ESCAPE '\\' OR LOWER(school_domain) LIKE LOWER(?) ESCAPE '\\' "
                "OR LOWER(snapshot_id) LIKE LOWER(?) ESCAPE '\\')"
            )
            params.extend([like, like, like])
        if year_clean:
            clauses.append("academic_year = ?")
            params.append(year_clean)

        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            f"SELECT * FROM calendar_snapshots{where_sql} "
            "ORDER BY adopt_count DESC, created_at DESC LIMIT ?"
        )
        params.append(max(1, min(limit, 25)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_snapshot(r) for r in rows if r is not None]  # type: ignore[misc]

    def adopt_calendar_snapshot(
        self,
        discord_user_id: str | int,
        snapshot_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        uid = str(discord_user_id)
        with self.transaction():
            snap = self.get_calendar_snapshot(snapshot_id)
            if snap is None:
                return None

            payload = snap.get("calendar_payload") or {}
            if not isinstance(payload, dict):
                payload = {}
            raw_cd = payload.get("cycle_days") or {}
            if not isinstance(raw_cd, dict):
                raise ValueError("Invalid snapshot cycle_days payload.")
            cycle_days = {str(k): int(v) for k, v in raw_cd.items()}
            raw_ev = payload.get("event_ranges") or []
            event_ranges = list(raw_ev) if isinstance(raw_ev, list) else []
            off_cfg = payload.get("offline_config") if isinstance(payload.get("offline_config"), dict) else {}

            school_key = f"snap-{snap['snapshot_id'].lower()}"
            existing_user = self.get_user(uid)
            prev_school_key = (existing_user or {}).get("school_key")

            with self.transaction():
                self._upsert_school_unlocked(
                    school_key=school_key,
                    name=snap["school_name"],
                    short_name=snap["school_name"][:18],
                    calendar_mode=snap["calendar_mode"],
                    calendar_page_url=snap["source_url"],
                    cycle_length=snap["cycle_length"],
                    offline_config=off_cfg,
                )
                self._update_school_cache_unlocked(
                    school_key,
                    cycle_days=cycle_days,
                    event_ranges=event_ranges,
                    synced_at_ts=time.time(),
                    synced_at_local=f"校曆快照 {snap['snapshot_id']} ({snap['academic_year']})",
                    last_error="",
                )
                self.leave_managed_class(uid)
                user_rec = self._upsert_user_unlocked(uid, school_key=school_key, clear_calibration=True)
                is_creator_repeat = bool(uid and uid == snap.get("creator_user_id") and int(snap.get("adopt_count") or 0) >= 1)
                adopter_hash = hashlib.sha256(f"{snap['snapshot_id']}:{uid}".encode("utf-8")).hexdigest()
                ins_cur = self._conn.execute(
                    "INSERT OR IGNORE INTO calendar_snapshot_adoptions (snapshot_id, user_hash) VALUES (?, ?)",
                    (snap["snapshot_id"], adopter_hash),
                )
                if prev_school_key != school_key and not is_creator_repeat and ins_cur.rowcount > 0:
                    self._conn.execute(
                        "UPDATE calendar_snapshots SET adopt_count = adopt_count + 1 WHERE snapshot_id = ?",
                        (snap["snapshot_id"],),
                    )
                snap = self.get_calendar_snapshot(snap["snapshot_id"]) or snap
                return snap, user_rec

    # ---------- Share codes ----------

    def create_share_code(
        self,
        creator_user_id: str | int,
        school_key: str,
        payload: dict[str, Any],
        *,
        ttl_days: int = 180,
        require_school_exists: bool = False,
    ) -> str:
        uid = str(creator_user_id)
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        exp_dt = now_dt + timedelta(days=ttl_days)
        clean_sk = str(school_key or "").strip()
        with self.transaction():
            if require_school_exists and clean_sk and self.get_school(clean_sk) is None:
                raise ValueError("綁定的學校校曆已不存在，請重新選擇校曆後再產生分享碼。")
            for _ in range(16):
                suffix = "".join(secrets.choice(SHARE_ALPHABET) for _ in range(6))
                code = f"HK-{suffix}"
                exists = self._conn.execute(
                    "SELECT 1 FROM share_codes WHERE code = ?",
                    (code,),
                ).fetchone()
                if exists is None:
                    self._conn.execute(
                        """
                        INSERT INTO share_codes (
                            code, creator_user_id, school_key, payload_json,
                            use_count, created_at, expires_at
                        ) VALUES (?, ?, ?, ?, 0, ?, ?)
                        """,
                        (
                            code,
                            uid,
                            clean_sk,
                            _json_dumps(payload),
                            now_dt.isoformat(),
                            exp_dt.isoformat(),
                        ),
                    )
                    return code
        raise RuntimeError("無法產生唯一分享碼，請稍後再試。")

    def redeem_share_code(
        self,
        raw_code: str,
        *,
        require_valid_template: bool = False,
    ) -> dict[str, Any] | None:
        code = (raw_code or "").strip().upper()
        if not code:
            return None
        with self.transaction():
            row = self._conn.execute(
                "SELECT * FROM share_codes WHERE code = ?",
                (code,),
            ).fetchone()
            if row is None:
                return None
            expires_at = _parse_utc_dt(row["expires_at"])
            if expires_at is None or expires_at <= datetime.now(timezone.utc):
                return None
            try:
                payload = json.loads(row["payload_json"])
            except Exception as err:
                raise ValueError("分享碼範本資料已損毀，無法套用。") from err
            if not isinstance(payload, dict):
                raise ValueError("分享碼範本資料已損毀，無法套用。")
            if require_valid_template and not _template_has_lessons(payload.get("template")):
                raise ValueError("分享碼課表範本不含有效課程，已取消套用以保護現有課表。")
            self._conn.execute(
                "UPDATE share_codes SET use_count = use_count + 1 WHERE code = ?",
                (code,),
            )
            return {
                "code": row["code"],
                "creator_user_id": row["creator_user_id"],
                "school_key": row["school_key"],
                "payload": payload,
                "use_count": int(row["use_count"]) + 1,
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
            }

    def prune_expired_share_codes(self, now_dt: datetime | None = None) -> int:
        """Delete expired share codes so unreferenced school caches can be garbage-collected."""
        ref_now = now_dt or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        with self.transaction() as cur:
            rows = cur.execute("SELECT code, school_key, expires_at FROM share_codes").fetchall()
            expired_codes: list[str] = []
            cand_schools: set[str] = set()
            for r in rows:
                exp_dt = _parse_utc_dt(r["expires_at"])
                if exp_dt is None or exp_dt <= ref_now:
                    expired_codes.append(r["code"])
                    if r["school_key"]:
                        cand_schools.add(str(r["school_key"]))
            if not expired_codes:
                return 0
            cur.executemany(
                "DELETE FROM share_codes WHERE code = ?",
                [(c,) for c in expired_codes],
            )
            for skey in cand_schools:
                self._cleanup_orphan_private_school_unlocked(cur, skey)
            return len(expired_codes)

    # ---------- B2C2B Managed Classes ----------

    def _generate_unique_class_code_unlocked(self, cur: sqlite3.Cursor, col: str = "join_code") -> str:
        # Check uniqueness across BOTH class_id and join_code to prevent cross-column collisions
        for _ in range(24):
            code = f"CLS-{''.join(secrets.choice(SHARE_ALPHABET) for _ in range(6))}"
            row = cur.execute(
                "SELECT 1 FROM managed_classes WHERE class_id = ? OR join_code = ? LIMIT 1",
                (code, code),
            ).fetchone()
            if row is None:
                return code
        raise RuntimeError("無法產生唯一班別代碼，請稍後再試。")

    def get_managed_class(self, class_id: str) -> dict[str, Any] | None:
        cid = (class_id or "").strip().upper()
        if not cid:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM managed_classes WHERE class_id = ?",
                (cid,),
            ).fetchone()
            return self._row_to_managed_class(row)

    def get_managed_class_by_join_code(self, raw_code: str) -> dict[str, Any] | None:
        code = (raw_code or "").strip().upper()
        if not code:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM managed_classes WHERE UPPER(join_code) = ?",
                (code,),
            ).fetchone()
            return self._row_to_managed_class(row)

    def list_managed_classes_by_manager(self, manager_user_id: str | int) -> list[dict[str, Any]]:
        uid = str(manager_user_id)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM managed_classes WHERE manager_user_id = ? ORDER BY updated_at DESC",
                (uid,),
            ).fetchall()
            return [self._row_to_managed_class(r) for r in rows if r is not None]  # type: ignore[misc]

    def count_managed_class_members(self, class_id: str) -> int:
        cid = (class_id or "").strip().upper()
        if not cid:
            return 0
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM users WHERE managed_class_id = ?",
                (cid,),
            ).fetchone()
            return int(row[0]) if row is not None else 0

    def get_managed_class_member_ids(self, class_id: str) -> list[str]:
        cid = (class_id or "").strip().upper()
        if not cid:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT discord_user_id FROM users WHERE managed_class_id = ?",
                (cid,),
            ).fetchall()
            return [str(r["discord_user_id"]) for r in rows]

    def increment_managed_class_query_count(self, class_id: str) -> None:
        cid = (class_id or "").strip().upper()
        if not cid:
            return
        with self.transaction():
            self._conn.execute(
                "UPDATE managed_classes SET query_count = query_count + 1 WHERE class_id = ?",
                (cid,),
            )

    def create_managed_class(
        self,
        manager_user_id: str | int,
        *,
        school_key: str | None,
        school_name: str,
        class_name: str,
        homeroom: str,
        template: dict[str, Any],
        class_calibration: dict[str, Any] | None = None,
        last_change_note: str = "",
    ) -> dict[str, Any]:
        uid = str(manager_user_id)
        now = _utc_now_iso()
        with self.transaction() as cur:
            resolved_sk: str | None = None
            if school_key and str(school_key).strip():
                cand = str(school_key).strip()
                if cur.execute("SELECT 1 FROM schools WHERE school_key = ?", (cand,)).fetchone() is not None:
                    resolved_sk = cand
            class_id = self._generate_unique_class_code_unlocked(cur, "class_id")
            join_code = class_id
            cal_json = _json_dumps(class_calibration) if class_calibration is not None else ""
            cur.execute(
                """
                INSERT INTO managed_classes (
                    class_id, join_code, manager_user_id, school_key, school_name,
                    class_name, homeroom, template_json, class_calibration_json,
                    version, last_change_note, join_count, query_count, sync_push_count,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0, 0, 1, ?, ?)
                """,
                (
                    class_id,
                    join_code,
                    uid,
                    resolved_sk,
                    str(school_name or ""),
                    str(class_name or ""),
                    str(homeroom or ""),
                    _json_dumps(template),
                    cal_json,
                    str(last_change_note or "")[:160],
                    now,
                    now,
                ),
            )
            return self._row_to_managed_class(
                self._conn.execute("SELECT * FROM managed_classes WHERE class_id = ?", (class_id,)).fetchone()
            )  # type: ignore[return-value]

    def update_managed_class(
        self,
        class_id: str,
        manager_user_id: str | int,
        *,
        school_key: Any = _UNSET,
        school_name: Any = _UNSET,
        class_name: Any = _UNSET,
        homeroom: Any = _UNSET,
        template: Any = _UNSET,
        class_calibration: Any = _UNSET,
        last_change_note: Any = _UNSET,
        bump_version: bool = True,
    ) -> dict[str, Any] | None:
        cid = (class_id or "").strip().upper()
        uid = str(manager_user_id)
        now = _utc_now_iso()
        with self.transaction() as cur:
            row = cur.execute("SELECT * FROM managed_classes WHERE class_id = ?", (cid,)).fetchone()
            if row is None or str(row["manager_user_id"]) != uid:
                return None
            next_sk = row["school_key"]
            if school_key is not _UNSET:
                if school_key and str(school_key).strip():
                    cand = str(school_key).strip()
                    if cur.execute("SELECT 1 FROM schools WHERE school_key = ?", (cand,)).fetchone() is not None:
                        next_sk = cand
                else:
                    next_sk = None
            next_sname = row["school_name"] if school_name is _UNSET else str(school_name or "")
            next_cname = row["class_name"] if class_name is _UNSET else str(class_name or "")
            next_hr = row["homeroom"] if homeroom is _UNSET else str(homeroom or "")
            next_tpl = row["template_json"] if template is _UNSET else _json_dumps(template or {})
            if class_calibration is _UNSET:
                next_cal = row["class_calibration_json"]
            else:
                next_cal = _json_dumps(class_calibration) if class_calibration is not None else ""
            next_note = row["last_change_note"] if last_change_note is _UNSET else str(last_change_note or "")[:160]
            next_ver = int(row["version"] or 1) + (1 if bump_version else 0)
            next_push = int(row["sync_push_count"] or 0) + (1 if bump_version else 0)
            cur.execute(
                """
                UPDATE managed_classes
                SET school_key = ?,
                    school_name = ?,
                    class_name = ?,
                    homeroom = ?,
                    template_json = ?,
                    class_calibration_json = ?,
                    version = ?,
                    last_change_note = ?,
                    sync_push_count = ?,
                    updated_at = ?
                WHERE class_id = ? AND manager_user_id = ?
                """,
                (
                    next_sk,
                    next_sname,
                    next_cname,
                    next_hr,
                    next_tpl,
                    next_cal,
                    next_ver,
                    next_note,
                    next_push,
                    now,
                    cid,
                    uid,
                ),
            )
            if row["school_key"] and row["school_key"] != next_sk:
                self._cleanup_orphan_private_school_unlocked(cur, str(row["school_key"]))
            return self._row_to_managed_class(
                self._conn.execute("SELECT * FROM managed_classes WHERE class_id = ?", (cid,)).fetchone()
            )

    def rotate_managed_class_join_code(
        self,
        class_id: str,
        manager_user_id: str | int,
    ) -> dict[str, Any] | None:
        cid = (class_id or "").strip().upper()
        uid = str(manager_user_id)
        with self.transaction() as cur:
            row = cur.execute("SELECT * FROM managed_classes WHERE class_id = ?", (cid,)).fetchone()
            if row is None or str(row["manager_user_id"]) != uid:
                return None
            new_code = self._generate_unique_class_code_unlocked(cur, "join_code")
            cur.execute(
                "UPDATE managed_classes SET join_code = ?, updated_at = ? WHERE class_id = ? AND manager_user_id = ?",
                (new_code, _utc_now_iso(), cid, uid),
            )
            return self._row_to_managed_class(
                self._conn.execute("SELECT * FROM managed_classes WHERE class_id = ?", (cid,)).fetchone()
            )

    def disband_managed_class(
        self,
        class_id: str,
        manager_user_id: str | int,
    ) -> dict[str, int] | None:
        cid = (class_id or "").strip().upper()
        uid = str(manager_user_id)
        with self.transaction() as cur:
            row = cur.execute(
                "SELECT class_id, school_key FROM managed_classes WHERE class_id = ? AND manager_user_id = ?",
                (cid, uid),
            ).fetchone()
            if row is None:
                return None
            mc_school_key = str(row["school_key"] or "")
            cur.execute(
                """
                UPDATE users
                SET managed_class_id = '',
                    synced_class_version = 0,
                    calibration_source = 'personal',
                    updated_at = ?
                WHERE managed_class_id = ?
                """,
                (_utc_now_iso(), cid),
            )
            detached = cur.rowcount
            cur.execute("DELETE FROM managed_classes WHERE class_id = ? AND manager_user_id = ?", (cid, uid))
            # Garbage-collect unreferenced private school rows so disbanded classes never accumulate orphans
            if mc_school_key:
                self._cleanup_orphan_private_school_unlocked(cur, mc_school_key)
            return {"detached_members": detached}

    def bind_user_to_managed_class(
        self,
        discord_user_id: str | int,
        class_id: str,
        version: int,
        *,
        bump_join_count: bool = False,
        calibration_source: str | None = None,
    ) -> bool:
        uid = str(discord_user_id)
        cid = (class_id or "").strip().upper()
        now = _utc_now_iso()
        with self.transaction() as cur:
            if not cid:
                return False
            cls_exists = cur.execute(
                "SELECT 1 FROM managed_classes WHERE class_id = ? LIMIT 1",
                (cid,),
            ).fetchone()
            if cls_exists is None:
                return False
            prev_row = cur.execute(
                "SELECT managed_class_id FROM users WHERE discord_user_id = ?",
                (uid,),
            ).fetchone()
            if prev_row is None:
                return False
            was_already_in = str(prev_row["managed_class_id"] or "").upper() == cid
            if calibration_source in ("personal", "class", "personal_cleared"):
                u_cur = cur.execute(
                    """
                    UPDATE users
                    SET managed_class_id = ?,
                        synced_class_version = ?,
                        calibration_source = ?,
                        updated_at = ?
                    WHERE discord_user_id = ?
                    """,
                    (cid, int(version), calibration_source, now, uid),
                )
            else:
                u_cur = cur.execute(
                    """
                    UPDATE users
                    SET managed_class_id = ?,
                        synced_class_version = ?,
                        updated_at = ?
                    WHERE discord_user_id = ?
                    """,
                    (cid, int(version), now, uid),
                )
            if bump_join_count and not was_already_in and u_cur.rowcount > 0:
                cur.execute(
                    "UPDATE managed_classes SET join_count = join_count + 1 WHERE class_id = ?",
                    (cid,),
                )
            return u_cur.rowcount > 0

    def leave_managed_class(
        self, discord_user_id: str | int, *, expected_class_id: str | None = None
    ) -> bool:
        uid = str(discord_user_id)
        with self.transaction():
            cur = self._conn.execute(
                """
                UPDATE users
                SET managed_class_id = '',
                    synced_class_version = 0,
                    calibration_source = 'personal',
                    updated_at = ?
                WHERE discord_user_id = ?
                  AND managed_class_id != ''
                  AND (? IS NULL OR managed_class_id = ?)
                  AND NOT EXISTS (
                      SELECT 1 FROM managed_classes
                      WHERE class_id = users.managed_class_id
                        AND manager_user_id = users.discord_user_id
                  )
                """,
                (_utc_now_iso(), uid, expected_class_id, expected_class_id),
            )
            return cur.rowcount > 0

    # ---------- Privacy deletion ----------

    def deletion_revision(self, discord_user_id: str | int) -> bytes:
        """Fingerprint the scope of a pending account deletion without storing its data in a view."""
        uid = str(discord_user_id)
        with self._lock:
            profile = self._conn.execute(
                "SELECT * FROM users WHERE discord_user_id = ?", (uid,)
            ).fetchone()
            classes = self._conn.execute(
                "SELECT class_id, version, join_code, join_count FROM managed_classes "
                "WHERE manager_user_id = ? ORDER BY class_id", (uid,)
            )
            codes = self._conn.execute(
                "SELECT code FROM share_codes WHERE creator_user_id = ? ORDER BY code", (uid,)
            )
            scope = (tuple(profile) if profile else None, [tuple(row) for row in classes],
                     [row[0] for row in codes])
            return hashlib.sha256(_json_dumps(scope).encode()).digest()

    def delete_user_data(
        self,
        discord_user_id: str | int,
        *,
        delete_created_share_codes: bool = True,
    ) -> dict[str, int]:
        uid = str(discord_user_id)
        with self.transaction() as cur:
            now_utc = datetime.now(timezone.utc)
            # 1. Record candidate schools referenced by this user before deleting user / share codes
            cand_schools: set[str] = set()
            u_row = cur.execute("SELECT school_key FROM users WHERE discord_user_id = ?", (uid,)).fetchone()
            if u_row and u_row["school_key"]:
                cand_schools.add(str(u_row["school_key"]))
            if delete_created_share_codes:
                for sr in cur.execute("SELECT school_key FROM share_codes WHERE creator_user_id = ?", (uid,)).fetchall():
                    if sr["school_key"]:
                        cand_schools.add(str(sr["school_key"]))

            # Detach members from any managed classes owned by this manager (keeping members' timetables intact!)
            deleted_managed_classes = 0
            mc_rows = cur.execute(
                "SELECT class_id, school_key FROM managed_classes WHERE manager_user_id = ?",
                (uid,),
            ).fetchall()
            for mr in mc_rows:
                mc_id = str(mr["class_id"])
                if mr["school_key"]:
                    cand_schools.add(str(mr["school_key"]))
                cur.execute(
                    """
                    UPDATE users
                    SET managed_class_id = '',
                        synced_class_version = 0,
                        calibration_source = 'personal',
                        updated_at = ?
                    WHERE managed_class_id = ?
                    """,
                    (_utc_now_iso(), mc_id),
                )
                cur.execute("DELETE FROM managed_classes WHERE class_id = ?", (mc_id,))
                deleted_managed_classes += cur.rowcount

            cur.execute("DELETE FROM users WHERE discord_user_id = ?", (uid,))
            deleted_users = cur.rowcount

            deleted_codes = 0
            if delete_created_share_codes:
                cur.execute("DELETE FROM share_codes WHERE creator_user_id = ?", (uid,))
                deleted_codes = cur.rowcount
            else:
                cur.execute("UPDATE share_codes SET creator_user_id = '' WHERE creator_user_id = ?", (uid,))

            # 2. Prune remaining expired / malformed share codes (other users) using Python UTC parsing
            sc_rows = cur.execute("SELECT code, school_key, expires_at FROM share_codes").fetchall()
            for sr in sc_rows:
                exp_dt = _parse_utc_dt(sr["expires_at"])
                if exp_dt is None or exp_dt < now_utc:
                    if sr["school_key"]:
                        cand_schools.add(str(sr["school_key"]))
                    cur.execute("DELETE FROM share_codes WHERE code = ?", (sr["code"],))

            legacy_cols = {r["name"] for r in cur.execute("PRAGMA table_info(ai_usage_log)")}
            if "discord_user_id" in legacy_cols:
                cur.execute("DELETE FROM ai_usage_log WHERE discord_user_id = ?", (uid,))
            elif "user_id" in legacy_cols:
                cur.execute("DELETE FROM ai_usage_log WHERE user_id = ?", (uid,))

            # 3. Preserve snapshots still used/adopted by other students or valid share codes
            snap_rows = cur.execute(
                "SELECT snapshot_id, adopt_count FROM calendar_snapshots WHERE creator_user_id = ?",
                (uid,),
            ).fetchall()
            deleted_snapshots = 0
            for sr in snap_rows:
                sid = sr["snapshot_id"]
                adopt_cnt = int(sr["adopt_count"] or 0)
                expected_skey = f"snap-{sid.lower()}"
                cand_schools.add(expected_skey)
                ref = cur.execute(
                    "SELECT 1 FROM users WHERE school_key = ? LIMIT 1",
                    (expected_skey,),
                ).fetchone()
                sc_ref = cur.execute(
                    "SELECT 1 FROM share_codes WHERE school_key = ? LIMIT 1",
                    (expected_skey,),
                ).fetchone()
                mc_ref = cur.execute(
                    "SELECT 1 FROM managed_classes WHERE school_key = ? LIMIT 1",
                    (expected_skey,),
                ).fetchone()
                if ref is not None or sc_ref is not None or mc_ref is not None:
                    cur.execute(
                        "UPDATE calendar_snapshots SET creator_user_id = '' WHERE snapshot_id = ?",
                        (sid,),
                    )
                else:
                    cur.execute(
                        "DELETE FROM calendar_snapshot_adoptions WHERE snapshot_id = ?",
                        (sid,),
                    )
                    cur.execute(
                        "DELETE FROM calendar_snapshots WHERE snapshot_id = ?",
                        (sid,),
                    )
                    deleted_snapshots += cur.rowcount

            # 3b. Remove any linkable per-user snapshot adoption records (keeping aggregate adopt_count intact)
            all_snap_ids = [r["snapshot_id"] for r in cur.execute("SELECT snapshot_id FROM calendar_snapshots").fetchall()]
            if all_snap_ids:
                user_hashes = [
                    (sid, hashlib.sha256(f"{sid}:{uid}".encode("utf-8")).hexdigest())
                    for sid in all_snap_ids
                ]
                cur.executemany(
                    "DELETE FROM calendar_snapshot_adoptions WHERE snapshot_id = ? AND user_hash = ?",
                    user_hashes,
                )

            # 4. Garbage-collect ONLY candidate non-directory schools formerly tied to this user
            cleaned_schools = 0
            for skey in cand_schools:
                if not skey or skey == "demo-example-school":
                    continue
                s_row = cur.execute(
                    "SELECT offline_config_json FROM schools WHERE school_key = ?",
                    (skey,),
                ).fetchone()
                if s_row is None:
                    continue
                off_cfg = _json_loads(s_row["offline_config_json"], {})
                if isinstance(off_cfg, dict) and off_cfg.get("directory_source"):
                    continue
                still_used = cur.execute(
                    "SELECT 1 FROM users WHERE school_key = ? LIMIT 1", (skey,)
                ).fetchone()
                still_shared = cur.execute(
                    "SELECT 1 FROM share_codes WHERE school_key = ? LIMIT 1", (skey,)
                ).fetchone()
                still_managed = cur.execute(
                    "SELECT 1 FROM managed_classes WHERE school_key = ? LIMIT 1", (skey,)
                ).fetchone()
                if still_used is None and still_shared is None and still_managed is None:
                    cur.execute("DELETE FROM schools WHERE school_key = ?", (skey,))
                    cleaned_schools += cur.rowcount

            return {
                "deleted_users": deleted_users,
                "deleted_share_codes": deleted_codes,
                "deleted_snapshots": deleted_snapshots,
                "deleted_managed_classes": deleted_managed_classes,
                "cleaned_orphan_schools": cleaned_schools,
            }

    # ---------- Safe online WAL backup ----------

    def _backup_files(self, target_dir: Path) -> Iterator[Path]:
        for path in target_dir.glob("timetable-*.db"):
            if not _BACKUP_NAME_RE.fullmatch(path.name):
                continue
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                if self._file_backed and path.samefile(self.db_path):
                    continue
            except OSError:
                continue
            yield path

    def latest_backup_mtime(self, dest_dir: Path | str | None = None) -> float:
        """Return the mtime of the newest existing SQLite backup file, or 0.0 if none exist."""
        target_dir = Path(dest_dir) if dest_dir is not None else (self.db_path.parent / "backups")
        if not target_dir.exists():
            return 0.0
        max_reasonable = time.time() + 300.0
        latest = 0.0
        for p in self._backup_files(target_dir):
            try:
                mt = p.stat().st_mtime
                if mt <= max_reasonable and mt > latest:
                    latest = mt
            except OSError:
                continue
        return latest

    def backup_to(self, dest_dir: Path | str | None = None, *, keep_count: int = 7) -> Path:
        """Create a consistent 0600 online SQLite backup snapshot atomically without stalling the event loop."""
        if self._is_special_uri:
            # Copying the same connection during a write would wait forever
            # for the calling thread to commit. Keep a consistent lock order.
            with self._lock, self._backup_lock:
                if self._conn.in_transaction:
                    raise RuntimeError("Cannot back up the writing connection during a transaction")
                return self._create_backup(dest_dir, keep_count)
        with self._backup_lock:
            return self._create_backup(dest_dir, keep_count)

    def _create_backup(self, dest_dir: Path | str | None, keep_count: int) -> Path:
        target_dir = Path(dest_dir) if dest_dir is not None else (self.db_path.parent / "backups")
        if target_dir.is_symlink():
            raise ValueError("Backup directory cannot be a symbolic link")
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_fd: int | None = None
        if fcntl is not None:
            lock_path = target_dir / ".backup.lock"
            if lock_path.is_symlink():
                raise ValueError("Backup lock file cannot be a symbolic link")
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            fcntl.flock(lock_fd, fcntl.LOCK_EX)

        try:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
            backup_path = target_dir / f"timetable-{stamp}.db"
            suffix_idx = 1
            while os.path.lexists(backup_path) or os.path.lexists(backup_path.with_suffix(".db.tmp")):
                backup_path = target_dir / f"timetable-{stamp}-{suffix_idx}.db"
                suffix_idx += 1
            tmp_path = backup_path.with_suffix(".db.tmp")

            # Create temp file with 0600 atomically before writing any bytes
            fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)

            src_conn: sqlite3.Connection | None = None
            dst_conn: sqlite3.Connection | None = None
            try:
                dst_conn = sqlite3.connect(str(tmp_path))
                if not self._is_special_uri:
                    # Separate read-only connection allows WAL snapshot copy without blocking main self._lock
                    src_uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
                    src_conn = sqlite3.connect(src_uri, uri=True, timeout=10.0)
                    src_conn.backup(dst_conn, pages=64, sleep=0.01)
                else:
                    with self._lock:
                        self._conn.backup(dst_conn)
                # A backup inherits WAL mode. Make the standalone snapshot readable
                # without creating -wal/-shm files, leaving the live journal untouched.
                mode = dst_conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
                if mode != "delete":
                    raise sqlite3.OperationalError("Cannot finalize standalone backup")
                dst_conn.close()
                dst_conn = None
                if src_conn is not None:
                    src_conn.close()
                    src_conn = None
                os.replace(tmp_path, backup_path)
                try:
                    os.chmod(backup_path, 0o600)
                except OSError:
                    pass
            except Exception:
                if dst_conn is not None:
                    dst_conn.close()
                if src_conn is not None:
                    src_conn.close()
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

            if keep_count > 0:
                def _backup_sort_key(p: Path) -> tuple[float, str]:
                    try:
                        return (p.stat().st_mtime, p.name)
                    except OSError:
                        return (0.0, p.name)

                # Always keep this snapshot even if an old file has a future mtime.
                previous = (p for p in self._backup_files(target_dir) if p != backup_path)
                existing = sorted(previous, key=_backup_sort_key, reverse=True)
                for stale in existing[keep_count - 1:]:
                    try:
                        # An opened/restored snapshot may still have uncheckpointed data.
                        if any(os.path.lexists(f"{stale}{suffix}") for suffix in ("-wal", "-shm", "-journal")):
                            continue
                        stale.unlink()
                    except OSError:
                        pass
            return backup_path
        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)
