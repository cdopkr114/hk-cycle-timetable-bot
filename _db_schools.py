"""School directory, cache and immutable calendar snapshots."""

from __future__ import annotations

import re
import secrets
import threading
import urllib.parse
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from models import School
from _db_core import (
    SHARE_ALPHABET,
    StoredRows,
    _UNSET,
    _escape_sql_like,
    _json_dumps,
    _parse_utc_dt,
    _utc_now_iso,
    infer_academic_year,
    normalize_academic_year,
)


class SchoolStore(StoredRows):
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

    def get_school(self, school_key: str) -> School | None:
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
        event_ranges: Sequence[Mapping[str, Any]],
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
        event_ranges: Sequence[Mapping[str, Any]],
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
