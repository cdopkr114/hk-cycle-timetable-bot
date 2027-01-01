"""Public timetable storage API and standalone SQLite backup."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]


BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = BASE_DIR / "data" / "timetable.db"
_BACKUP_NAME_RE = re.compile(r"timetable-[0-9]{8}-[0-9]{6}(?:-[0-9]{6}(?:-[0-9]+)?)?\.db")


def _baseline_schema(cur: sqlite3.Cursor) -> None:
    # execute() preserves the enclosing transaction, including all ALTER statements.
    for statement in (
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
            cache_external_events_json TEXT NOT NULL DEFAULT '',
            synced_at_ts REAL NOT NULL DEFAULT 0,
            synced_at_local TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            cache_ttl_seconds INTEGER NOT NULL DEFAULT 21600,
            updated_at TEXT NOT NULL
        )
        """,
        """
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
            dm_delivery_paused INTEGER NOT NULL DEFAULT 0,
            dm_push_time TEXT NOT NULL DEFAULT '21:00',
            dm_last_pushed_date TEXT NOT NULL DEFAULT '',
            language TEXT NOT NULL DEFAULT 'zh-Hant',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS share_codes (
            code TEXT PRIMARY KEY,
            creator_user_id TEXT NOT NULL,
            school_key TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            use_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
        """,
        """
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
        )
        """,
        """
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
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS calendar_snapshot_adoptions (
            snapshot_id TEXT NOT NULL,
            user_hash TEXT NOT NULL,
            PRIMARY KEY (snapshot_id, user_hash)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_users_school_key ON users(school_key)",
        "CREATE INDEX IF NOT EXISTS idx_share_codes_creator ON share_codes(creator_user_id)",
        "CREATE INDEX IF NOT EXISTS idx_cal_snap_year ON calendar_snapshots(academic_year)",
        "CREATE INDEX IF NOT EXISTS idx_cal_snap_domain ON calendar_snapshots(school_domain)",
        "CREATE INDEX IF NOT EXISTS idx_cal_snap_sha ON calendar_snapshots(source_sha256)",
        "CREATE INDEX IF NOT EXISTS idx_managed_classes_manager ON managed_classes(manager_user_id)",
        "CREATE INDEX IF NOT EXISTS idx_managed_classes_join_code ON managed_classes(join_code)",
        "CREATE INDEX IF NOT EXISTS idx_managed_classes_school ON managed_classes(school_key)",
    ):
        cur.execute(statement)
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
        ("dm_delivery_paused", "INTEGER NOT NULL DEFAULT 0"),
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
    # Older databases acquire the reminder columns in the migration above.
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_due_reminders "
        "ON users(dm_push_time, dm_last_pushed_date, discord_user_id) WHERE dm_push_enabled = 1"
    )


def _index_class_pages(cur: sqlite3.Cursor) -> None:
    # The leading column retains the old membership lookup and count plans.
    cur.execute("DROP INDEX IF EXISTS idx_users_managed_class")
    cur.execute("CREATE INDEX idx_users_managed_class ON users(managed_class_id, discord_user_id)")


def _network_tables(cur: sqlite3.Cursor) -> None:
    # No existing code or profile is published by this migration.
    cur.execute("""CREATE TABLE network_exports(
        code TEXT PRIMARY KEY, uid TEXT NOT NULL, kind TEXT NOT NULL, class_id TEXT,
        source TEXT NOT NULL, hub TEXT NOT NULL, mirror TEXT NOT NULL,
        owner TEXT NOT NULL, reader TEXT NOT NULL, revision INTEGER NOT NULL,
        fingerprint TEXT NOT NULL, expires INTEGER NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0,
        registered INTEGER NOT NULL DEFAULT 0
    )""")
    cur.execute("CREATE UNIQUE INDEX network_owner ON network_exports(uid,kind) WHERE cancelled=0")
    cur.execute("""CREATE TABLE network_imports(
        source TEXT NOT NULL, code TEXT NOT NULL, reader TEXT NOT NULL,
        mirror TEXT NOT NULL, revision INTEGER NOT NULL, fingerprint TEXT NOT NULL,
        class_id TEXT UNIQUE NOT NULL REFERENCES managed_classes(class_id) ON DELETE CASCADE,
        PRIMARY KEY(source,code)
    )""")
    # Keep only delivery coordinates for outstanding withdrawals, even when
    # the operator is offline at the time of profile deletion or disbanding.
    for name, event, match in (
        ("forget", "DELETE ON users", "uid=OLD.discord_user_id"),
        ("disband", "DELETE ON managed_classes", "class_id=OLD.class_id"),
        ("rotate", "UPDATE OF join_code ON managed_classes WHEN NEW.join_code!=OLD.join_code",
         "class_id=OLD.class_id"),
    ):
        cur.execute(f"""CREATE TRIGGER network_{name} AFTER {event} BEGIN
            UPDATE network_exports SET cancelled=1, uid='', reader='', fingerprint='', class_id=NULL
            WHERE {match};
        END""")


_MIGRATIONS = (_baseline_schema, _index_class_pages, _network_tables)
SCHEMA_VERSION = len(_MIGRATIONS)


def _schema_version(cur: sqlite3.Cursor) -> int:
    version = int(cur.execute("PRAGMA user_version").fetchone()[0])
    if not 0 <= version <= SCHEMA_VERSION:
        raise RuntimeError(f"Unsupported database version {version}, expected 0..{SCHEMA_VERSION}")
    return version


class SQLiteStore:
    """Connection lifecycle, schema, transactions and online backup."""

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
        # Keep this runner in db.py so standalone backup needs no domain modules.
        with self._lock, self._conn:
            cur = self._conn.cursor()
            cur.execute("PRAGMA busy_timeout=5000")
            _schema_version(cur)
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("BEGIN IMMEDIATE")
            # A second process may have upgraded the file while this connection waited.
            version = _schema_version(cur)
            for target, migrate in enumerate(_MIGRATIONS, 1):
                if version < target:
                    migrate(cur)
                    cur.execute(f"PRAGMA user_version={target}")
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


def _standalone_backup() -> None:
    """Keep the operations script usable without the bot or its domain modules."""
    import sys
    from dotenv import load_dotenv
    load_dotenv(Path(".env"))
    db = SQLiteStore()
    try:
        if not db._file_backed:
            print("Error: standalone backup requires a file-backed DB_PATH (cannot back up an in-memory database).", file=sys.stderr)
            raise SystemExit(2)
        p = db.backup_to()
        print("Backup created:", p)
    finally:
        db.close()


if __name__ == "__main__":
    import sys

    if sys.argv[1:] == ["backup"]:
        _standalone_backup()
    raise SystemExit(0)


# Only normal application imports need the timetable domain operations.
from _db_core import (
    PUSH_TIME_RE,
    SHARE_ALPHABET,
    _UNSET,
    _json_dumps,
    _json_loads,
    _parse_utc_dt,
    _template_has_lessons,
    _utc_now_iso,
    infer_academic_year,
    normalize_academic_year,
)
from models import School
from refresh_policy import RefreshBackoff
from _db_classes import ClassStore
from _db_profiles import ProfileStore
from _db_schools import SchoolStore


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


_P = ParamSpec("_P")
_T = TypeVar("_T")


def atomic(func: Callable[Concatenate[TimetableDB, _P], _T]) -> Callable[Concatenate[TimetableDB, _P], _T]:
    """Run a synchronous service operation in one database transaction."""
    @wraps(func)
    def wrapped(db: TimetableDB, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        with db.transaction():
            return func(db, *args, **kwargs)

    return wrapped


class TimetableDB(SQLiteStore, SchoolStore, ProfileStore, ClassStore):
    """Public store for operations spanning multiple domains.

    Only SQLiteStore owns a connection. The domain classes use its lock and
    nested transaction implementation on the same instance.
    """

    def __init__(self, db_path: Path | str | None = None) -> None:
        super().__init__(db_path)
        self.refresh_backoff = RefreshBackoff()

    def bind_existing_school(self, discord_user_id: str | int, school_key: str) -> School | None:
        uid = str(discord_user_id)
        with self.transaction():
            school = self.get_school(school_key)
            if school is None:
                return None
            self.leave_managed_class(uid)
            self.upsert_user(uid, school_key=school["school_key"], clear_calibration=True)
            return school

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
            prev_school_key = existing_user["school_key"] if existing_user else None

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
        preview: bool = False,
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
            if not preview:
                self._conn.execute(
                    "UPDATE share_codes SET use_count = use_count + 1 WHERE code = ?",
                    (code,),
                )
            return {
                "code": row["code"],
                "creator_user_id": row["creator_user_id"],
                "school_key": row["school_key"],
                "payload": payload,
                "use_count": int(row["use_count"]) + (0 if preview else 1),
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
            network = self._conn.execute("SELECT code FROM network_exports WHERE uid=? ORDER BY code", (uid,))
            scope = (tuple(profile) if profile else None, [tuple(row) for row in classes],
                     [row[0] for row in codes], [row[0] for row in network])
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
            withdrawals = cur.execute(
                "SELECT COUNT(*) FROM network_exports WHERE uid=? AND cancelled=0", (uid,)
            ).fetchone()[0]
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
                "queued_withdrawals": withdrawals,
                "deleted_snapshots": deleted_snapshots,
                "deleted_managed_classes": deleted_managed_classes,
                "cleaned_orphan_schools": cleaned_schools,
            }
