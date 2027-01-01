"""Managed classes, join codes and membership changes."""

from __future__ import annotations

import secrets
import sqlite3
from typing import Any

from models import MemberChange, UserProfile
from _db_core import (
    SHARE_ALPHABET,
    StoredRows,
    _UNSET,
    _json_dumps,
    _utc_now_iso,
)


class ClassStore(StoredRows):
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
                "SELECT * FROM managed_classes WHERE UPPER(join_code) = ? "
                "AND NOT EXISTS (SELECT 1 FROM network_imports n WHERE n.class_id=managed_classes.class_id)",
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

    def class_page(self, class_id: str, after: str | None, limit: int) -> list[UserProfile]:
        """Keyset pagination keeps large templates bounded during publication."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM users WHERE managed_class_id = ? "
                + ("AND discord_user_id > ? " if after is not None else "")
                + "ORDER BY discord_user_id LIMIT ?",
                (class_id, after, limit) if after is not None else (class_id, limit),
            )
            return [user for row in rows if (user := self._row_to_user(row)) is not None]

    def apply_member_changes(self, class_id: str, version: int, changes: list[MemberChange]) -> None:
        """Write one page inside the publication transaction without touching DM or language fields."""
        full: list[tuple[Any, ...]] = []
        partial: list[tuple[Any, ...]] = []
        retired: set[str] = set()
        now = _utc_now_iso()
        for change in changes:
            cal = "" if change.calibration is None else _json_dumps(change.calibration)
            common = (cal, change.source, version, now, change.user_id, class_id)
            data = change.timetable
            if data is None:
                partial.append(common)
                continue
            key = data["school_key"] or None
            if change.previous_school and change.previous_school != key:
                retired.add(change.previous_school)
            full.append((
                key, data["class_name"], data["homeroom"], data["electives_summary"],
                _json_dumps(data["bell_schedule"]), _json_dumps(data["subjects"]),
                _json_dumps(data["cycle_days"]), _json_dumps(data["raw_class_template"]),
                _json_dumps(data["day_tips"]), *common,
            ))
        suffix = """calibration_json=?, calibration_source=?, synced_class_version=?, updated_at=?
                    WHERE discord_user_id=? AND managed_class_id=?"""
        fields = """school_key=?, class_name=?, homeroom=?, electives_summary=?,
                    bell_schedule_json=?, subjects_json=?, cycle_days_json=?,
                    raw_class_template_json=?, day_tips_json=?, """
        with self.transaction() as cur:
            for columns, values in ((fields, full), ("", partial)):
                if values:
                    cur.executemany("UPDATE users SET " + columns + suffix, values)
                    if cur.rowcount != len(values):
                        raise RuntimeError("Membership changed during publication")
            for old_key in retired:
                self._cleanup_orphan_private_school_unlocked(cur, old_key)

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
