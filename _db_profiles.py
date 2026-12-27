"""User profiles, calibration and nightly delivery state."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any

from i18n import normalize_lang
from models import UserProfile
from _db_core import (
    PUSH_TIME_RE,
    StoredRows,
    _json_dumps,
    _utc_now_iso,
    fcntl,
)


class ProfileStore(StoredRows):
    # ---------- User operations ----------

    def get_user(self, discord_user_id: str | int) -> UserProfile | None:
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
        delivery_failed: bool = False,
    ) -> UserProfile | None:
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
                SET dm_push_enabled = ?, dm_delivery_paused = ?,
                    dm_push_time = ?,
                    updated_at = ?
                WHERE discord_user_id = ?
                """,
                (int(enabled), int(not enabled and delivery_failed), next_time, _utc_now_iso(), uid),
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
