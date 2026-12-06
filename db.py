#!/usr/bin/env python3
"""
db.py
Two-tier SQLite persistence layer (schools shared cache + per-user isolated profiles
+ 10-second classmate share codes + per-user cooldown limiter).
Zero chat logs, real names, or student IDs are ever stored.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "timetable.db"
SHARE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


class CooldownManager:
    """Lightweight in-memory per-(user, action) rate limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_used: dict[tuple[str, str], float] = {}

    def check_and_touch(self, user_id: str, action: str, cooldown_seconds: float) -> float:
        """
        Return 0.0 if allowed (and record current timestamp), or remaining wait seconds > 0.
        """
        now = time.monotonic()
        key = (str(user_id), action)
        with self._lock:
            prev = self._last_used.get(key)
            if prev is not None:
                elapsed = now - prev
                if elapsed < cooldown_seconds:
                    return round(cooldown_seconds - elapsed, 1)
            self._last_used[key] = now
            # Prune stale entries periodically to keep memory tiny
            if len(self._last_used) > 2048:
                cutoff = now - 3600
                self._last_used = {k: v for k, v in self._last_used.items() if v >= cutoff}
            return 0.0


class TimetableDB:
    """Thread-safe SQLite store with dual-tier school cache and user timetable isolation."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        raw_path = db_path or os.getenv("DB_PATH") or DEFAULT_DB_PATH
        p = Path(raw_path)
        if not p.is_absolute():
            p = BASE_DIR / p
        p.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = p
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA busy_timeout=5000;")
            cur.executescript(
                """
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

                CREATE INDEX IF NOT EXISTS idx_users_school_key ON users(school_key);
                CREATE INDEX IF NOT EXISTS idx_share_codes_creator ON share_codes(creator_user_id);
                """
            )
            self._conn.commit()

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
            "calibration": _json_loads(row["calibration_json"], None),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # ---------- School operations ----------

    def get_school(self, school_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM schools WHERE school_key = ?",
                (school_key,),
            ).fetchone()
            return self._row_to_school(row)

    def upsert_school(
        self,
        *,
        school_key: str,
        name: str = "",
        short_name: str = "",
        calendar_mode: str = "ics",
        calendar_page_url: str = "",
        cycle_ics_url: str = "",
        events_ics_url: str = "",
        cycle_length: int = 6,
        offline_config: dict[str, Any] | None = None,
        cache_ttl_seconds: int = 21600,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._lock:
            existing = self.get_school(school_key)
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO schools (
                        school_key, name, short_name, calendar_mode,
                        calendar_page_url, cycle_ics_url, events_ics_url,
                        cycle_length, offline_config_json, cache_ttl_seconds, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        school_key,
                        name,
                        short_name,
                        calendar_mode,
                        calendar_page_url,
                        cycle_ics_url,
                        events_ics_url,
                        int(cycle_length),
                        _json_dumps(offline_config or {}),
                        int(cache_ttl_seconds),
                        now,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE schools
                    SET name = ?,
                        short_name = ?,
                        calendar_mode = ?,
                        calendar_page_url = ?,
                        cycle_ics_url = ?,
                        events_ics_url = ?,
                        cycle_length = ?,
                        offline_config_json = ?,
                        cache_ttl_seconds = ?,
                        updated_at = ?
                    WHERE school_key = ?
                    """,
                    (
                        name or existing["name"],
                        short_name or existing["short_name"],
                        calendar_mode,
                        calendar_page_url or existing["calendar_page_url"],
                        cycle_ics_url if calendar_mode != "offline" else existing["cycle_ics_url"],
                        events_ics_url if calendar_mode != "offline" else existing["events_ics_url"],
                        int(cycle_length),
                        _json_dumps(offline_config if offline_config is not None else existing["offline_config"]),
                        int(cache_ttl_seconds),
                        now,
                        school_key,
                    ),
                )
            self._conn.commit()
            return self.get_school(school_key)  # type: ignore[return-value]

    def update_school_cache(
        self,
        school_key: str,
        *,
        cycle_days: dict[str, int],
        event_ranges: list[dict[str, Any]],
        synced_at_ts: float,
        synced_at_local: str,
        last_error: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE schools
                SET cache_cycle_days_json = ?,
                    cache_events_json = ?,
                    synced_at_ts = ?,
                    synced_at_local = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE school_key = ?
                """,
                (
                    _json_dumps(cycle_days),
                    _json_dumps(event_ranges),
                    float(synced_at_ts),
                    synced_at_local,
                    last_error,
                    _utc_now_iso(),
                    school_key,
                ),
            )
            self._conn.commit()

    def list_active_ics_schools(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT s.*
                FROM schools s
                INNER JOIN users u ON u.school_key = s.school_key
                WHERE s.calendar_mode IN ('ics', 'hybrid')
                  AND s.cycle_ics_url != ''
                """
            ).fetchall()
            return [self._row_to_school(r) for r in rows if r is not None]  # type: ignore[misc]

    # ---------- User operations ----------

    def get_user(self, discord_user_id: str | int) -> dict[str, Any] | None:
        uid = str(discord_user_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE discord_user_id = ?",
                (uid,),
            ).fetchone()
            return self._row_to_user(row)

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
    ) -> dict[str, Any]:
        uid = str(discord_user_id)
        now = _utc_now_iso()
        with self._lock:
            if school_key is not None:
                school_key = school_key.strip() or None
                if school_key is not None and self.get_school(school_key) is None:
                    school_key = None
            existing = self.get_user(uid)
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO users (
                        discord_user_id, school_key, class_name, homeroom,
                        electives_summary, bell_schedule_json, subjects_json,
                        cycle_days_json, raw_class_template_json, day_tips_json,
                        calibration_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uid,
                        school_key,
                        class_name or "",
                        homeroom or "",
                        electives_summary or "",
                        _json_dumps(bell_schedule or {}),
                        _json_dumps(subjects or {}),
                        _json_dumps(cycle_days or {}),
                        _json_dumps(raw_class_template or {}),
                        _json_dumps(day_tips or {}),
                        "" if clear_calibration or calibration is None else _json_dumps(calibration),
                        now,
                        now,
                    ),
                )
            else:
                next_cal = (
                    ""
                    if clear_calibration
                    else (_json_dumps(calibration) if calibration is not None else (_json_dumps(existing["calibration"]) if existing["calibration"] is not None else ""))
                )
                self._conn.execute(
                    """
                    UPDATE users
                    SET school_key = ?,
                        class_name = ?,
                        homeroom = ?,
                        electives_summary = ?,
                        bell_schedule_json = ?,
                        subjects_json = ?,
                        cycle_days_json = ?,
                        raw_class_template_json = ?,
                        day_tips_json = ?,
                        calibration_json = ?,
                        updated_at = ?
                    WHERE discord_user_id = ?
                    """,
                    (
                        school_key if school_key is not None else existing["school_key"],
                        class_name if class_name is not None else existing["class_name"],
                        homeroom if homeroom is not None else existing["homeroom"],
                        electives_summary if electives_summary is not None else existing["electives_summary"],
                        _json_dumps(bell_schedule if bell_schedule is not None else existing["bell_schedule"]),
                        _json_dumps(subjects if subjects is not None else existing["subjects"]),
                        _json_dumps(cycle_days if cycle_days is not None else existing["cycle_days"]),
                        _json_dumps(raw_class_template if raw_class_template is not None else existing["raw_class_template"]),
                        _json_dumps(day_tips if day_tips is not None else existing["day_tips"]),
                        next_cal,
                        now,
                        uid,
                    ),
                )
            self._conn.commit()
            return self.get_user(uid)  # type: ignore[return-value]

    def update_user_calibration(
        self,
        discord_user_id: str | int,
        calibration: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        uid = str(discord_user_id)
        with self._lock:
            existing = self.get_user(uid)
            if existing is None:
                return None
            return self.upsert_user(
                uid,
                calibration=calibration,
                clear_calibration=(calibration is None),
            )

    # ---------- Share codes ----------

    def create_share_code(
        self,
        creator_user_id: str | int,
        school_key: str,
        payload: dict[str, Any],
        *,
        ttl_days: int = 180,
    ) -> str:
        uid = str(creator_user_id)
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        exp_dt = now_dt + timedelta(days=ttl_days)
        with self._lock:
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
                            school_key,
                            _json_dumps(payload),
                            now_dt.isoformat(),
                            exp_dt.isoformat(),
                        ),
                    )
                    self._conn.commit()
                    return code
        raise RuntimeError("無法產生唯一分享碼，請稍後再試。")

    def redeem_share_code(self, raw_code: str) -> dict[str, Any] | None:
        code = (raw_code or "").strip().upper()
        if not code:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM share_codes WHERE code = ?",
                (code,),
            ).fetchone()
            if row is None:
                return None
            expires_at = datetime.fromisoformat(row["expires_at"])
            if expires_at < datetime.now(timezone.utc):
                return None
            self._conn.execute(
                "UPDATE share_codes SET use_count = use_count + 1 WHERE code = ?",
                (code,),
            )
            self._conn.commit()
            return {
                "code": row["code"],
                "creator_user_id": row["creator_user_id"],
                "school_key": row["school_key"],
                "payload": _json_loads(row["payload_json"], {}),
                "use_count": int(row["use_count"]) + 1,
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
            }

    # ---------- Privacy deletion ----------

    def delete_user_data(
        self,
        discord_user_id: str | int,
        *,
        delete_created_share_codes: bool = True,
    ) -> dict[str, int]:
        uid = str(discord_user_id)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("DELETE FROM users WHERE discord_user_id = ?", (uid,))
            deleted_users = cur.rowcount

            deleted_codes = 0
            if delete_created_share_codes:
                cur.execute("DELETE FROM share_codes WHERE creator_user_id = ?", (uid,))
                deleted_codes = cur.rowcount

            # Clean up orphaned schools not referenced by any remaining user or share code
            cur.execute(
                """
                DELETE FROM schools
                WHERE school_key NOT IN (
                    SELECT DISTINCT school_key FROM users WHERE school_key IS NOT NULL
                    UNION
                    SELECT DISTINCT school_key FROM share_codes WHERE school_key != ''
                )
                """
            )
            cleaned_schools = cur.rowcount
            self._conn.commit()
            return {
                "deleted_users": deleted_users,
                "deleted_share_codes": deleted_codes,
                "cleaned_orphan_schools": cleaned_schools,
            }

    # ---------- Safe online WAL backup ----------

    def backup_to(self, dest_dir: Path | str | None = None, *, keep_count: int = 7) -> Path:
        """Create a consistent online SQLite backup snapshot and prune old backups."""
        target_dir = Path(dest_dir) if dest_dir is not None else (self.db_path.parent / "backups")
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup_path = target_dir / f"timetable-{stamp}.db"
        with self._lock:
            dst_conn = sqlite3.connect(str(backup_path))
            try:
                self._conn.backup(dst_conn)
            finally:
                dst_conn.close()
        try:
            os.chmod(backup_path, 0o600)
        except OSError:
            pass

        if keep_count > 0:
            existing = sorted(target_dir.glob("timetable-*.db"))
            for stale in existing[:-keep_count]:
                try:
                    stale.unlink()
                except OSError:
                    pass
        return backup_path
