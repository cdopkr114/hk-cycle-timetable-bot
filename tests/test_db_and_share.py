import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import CooldownManager, TimetableDB


class TestDBAndShare(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.db"
        self.db = TimetableDB(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmpdir.cleanup()

    def test_dual_tier_isolation_and_shared_school_cache(self) -> None:
        self.db.upsert_school(
            school_key="school-a",
            name="Alpha Secondary School",
            short_name="ASS",
            calendar_mode="ics",
            cycle_ics_url="https://calendar.google.com/calendar/ical/alpha/public/basic.ics",
            cycle_length=6,
        )
        self.db.update_school_cache(
            "school-a",
            cycle_days={"2026-12-07": 2},
            event_ranges=[],
            synced_at_ts=1700000000.0,
            synced_at_local="2026-12-06 10:00 HKT",
        )

        self.db.upsert_user("1001", school_key="school-a", class_name="4A", electives_summary="CHEM / ICT")
        self.db.upsert_user("1002", school_key="school-a", class_name="4B", electives_summary="PHY / ECON")

        u1 = self.db.get_user("1001")
        u2 = self.db.get_user("1002")
        self.assertIsNotNone(u1)
        self.assertIsNotNone(u2)
        self.assertEqual(u1["electives_summary"], "CHEM / ICT")
        self.assertEqual(u2["electives_summary"], "PHY / ECON")

        active = self.db.list_active_ics_schools()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["cache_cycle_days"], {"2026-12-07": 2})

    def test_share_code_create_redeem_expiry_and_delete_cleanup(self) -> None:
        self.db.upsert_school(school_key="school-b", name="Beta School", short_name="BS", calendar_mode="offline")
        self.db.upsert_user("2001", school_key="school-b", class_name="5C")
        code = self.db.create_share_code(
            "2001",
            "school-b",
            {"template": {"class_name": "5C", "grid": {"1": [{"period": 1, "subject": "ENG"}]}}},
        )
        self.assertTrue(code.startswith("HK-"))

        redeemed = self.db.redeem_share_code(f"  {code.lower()} ")
        self.assertIsNotNone(redeemed)
        self.assertEqual(redeemed["use_count"], 1)
        self.assertEqual(redeemed["payload"]["template"]["class_name"], "5C")

        # Expired code returns None
        expired_code = self.db.create_share_code("2001", "school-b", {"template": {}}, ttl_days=-1)
        self.assertIsNone(self.db.redeem_share_code(expired_code))

        # Deleting user removes user, their share codes, and orphaned school
        stats = self.db.delete_user_data("2001", delete_created_share_codes=True)
        self.assertEqual(stats["deleted_users"], 1)
        self.assertEqual(stats["deleted_share_codes"], 2)
        self.assertEqual(stats["cleaned_orphan_schools"], 1)
        self.assertIsNone(self.db.get_user("2001"))
        self.assertIsNone(self.db.get_school("school-b"))

    def test_orphan_school_not_deleted_if_another_user_uses_it(self) -> None:
        self.db.upsert_school(school_key="shared-s", name="Shared School", short_name="SS")
        self.db.upsert_user("3001", school_key="shared-s", class_name="4A")
        self.db.upsert_user("3002", school_key="shared-s", class_name="4A")
        stats = self.db.delete_user_data("3001")
        self.assertEqual(stats["cleaned_orphan_schools"], 0)
        self.assertIsNotNone(self.db.get_school("shared-s"))

    def test_cooldown_manager(self) -> None:
        cd = CooldownManager()
        self.assertEqual(cd.check_and_touch("u1", "pdf", 10.0), 0.0)
        rem = cd.check_and_touch("u1", "pdf", 10.0)
        self.assertGreater(rem, 0.0)
        self.assertEqual(cd.check_and_touch("u2", "pdf", 10.0), 0.0)

    def test_upsert_user_missing_or_blank_school_key_avoids_fk_error(self) -> None:
        rec_missing = self.db.upsert_user("4001", school_key="nonexistent-school", class_name="4A")
        self.assertIsNone(rec_missing["school_key"])
        self.assertEqual(rec_missing["class_name"], "4A")

        rec_blank = self.db.upsert_user("4002", school_key="   ", class_name="4B")
        self.assertIsNone(rec_blank["school_key"])

    def test_online_backup_snapshot_and_pruning(self) -> None:
        self.db.upsert_user("5001", class_name="6A", electives_summary="CHEM / PHY")
        backup_dir = Path(self.tmpdir.name) / "backups"
        # Create two older dummy snapshots to verify keep_count pruning
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "timetable-20250101-000000.db").write_bytes(b"old1")
        (backup_dir / "timetable-20250102-000000.db").write_bytes(b"old2")
        snap = self.db.backup_to(backup_dir, keep_count=2)
        self.assertTrue(snap.exists())
        remaining = sorted(backup_dir.glob("timetable-*.db"))
        self.assertEqual(len(remaining), 2)
        self.assertIn(snap, remaining)
        # Verify backup SQLite snapshot actually contains the user record
        restored = TimetableDB(snap)
        try:
            u = restored.get_user("5001")
            self.assertIsNotNone(u)
            self.assertEqual(u["class_name"], "6A")
        finally:
            restored.close()

    def test_dm_push_lag_window_and_expired_share_code_pruning(self) -> None:
        self.db.upsert_user("6001", class_name="4A")
        self.db.update_user_dm_push("6001", enabled=True, push_time="21:00")

        # Within 45-minute grace window -> due
        due_ok = self.db.list_due_dm_push_users("2026-12-07", "21:30")
        self.assertEqual([u["discord_user_id"] for u in due_ok], ["6001"])

        # Hours later (e.g. 23:45 late-night reboot) -> outside grace window, NOT due
        due_late = self.db.list_due_dm_push_users("2026-12-07", "23:45")
        self.assertEqual(due_late, [])

        # Expired share codes from another user do not block orphan school cleanup
        self.db.upsert_school(school_key="exp-school", name="Expired School", short_name="ES")
        self.db.upsert_user("6002", school_key="exp-school", class_name="4B")
        self.db.create_share_code("9999", "exp-school", {"template": {}}, ttl_days=-2)
        active_code = self.db.create_share_code("6001", "", {"template": {}}, ttl_days=30)

        stats = self.db.delete_user_data("6002", delete_created_share_codes=True)
        self.assertEqual(stats["cleaned_orphan_schools"], 1)
        self.assertIsNone(self.db.get_school("exp-school"))
        self.assertIsNotNone(self.db.redeem_share_code(active_code))

        # Direct prune_expired_share_codes helper
        self.db.create_share_code("6001", "", {"template": {}}, ttl_days=-1)
        self.assertEqual(self.db.prune_expired_share_codes(), 1)
        self.assertEqual(self.db.prune_expired_share_codes(), 0)

    def test_delete_user_preserves_preindexed_directory_schools_and_drops_empty_legacy_table(self) -> None:
        # Pre-indexed directory schools (all 3 tiers) must NEVER be wiped when a user deletes their data
        self.db.upsert_school(
            school_key="dir-ics-cycle",
            name="Directory Cycle School",
            short_name="DCS",
            calendar_mode="ics",
            cycle_ics_url="https://calendar.google.com/calendar/ical/dir/public/basic.ics",
            offline_config={"directory_source": "ics_cycle"},
        )
        self.db.upsert_school(
            school_key="dir-web-cal",
            name="Directory Web School",
            short_name="DWS",
            calendar_mode="offline",
            calendar_page_url="https://www.dws.edu.hk/cal",
            offline_config={"directory_source": "web_calendar"},
        )
        self.db.upsert_school(
            school_key="adhoc-user-school",
            name="Adhoc Custom School",
            short_name="ACS",
            calendar_mode="offline",
        )
        self.db.upsert_user("7001", school_key="adhoc-user-school", class_name="4A")

        stats = self.db.delete_user_data("7001")
        self.assertEqual(stats["cleaned_orphan_schools"], 1)
        self.assertIsNone(self.db.get_school("adhoc-user-school"))
        self.assertIsNotNone(self.db.get_school("dir-ics-cycle"))
        self.assertIsNotNone(self.db.get_school("dir-web-cal"))

        # Legacy empty ai_usage_log table is cleaned automatically on re-init
        with self.db._lock:
            self.db._conn.execute("CREATE TABLE ai_usage_log (id INTEGER PRIMARY KEY, discord_user_id TEXT)")
            self.db._conn.commit()
        reopened = TimetableDB(self.db_path)
        try:
            row = reopened._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_usage_log'"
            ).fetchone()
            self.assertIsNone(row)
        finally:
            reopened.close()

    def test_wave7_wave8_db_and_scanner_regressions(self) -> None:
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        from unittest.mock import patch
        import scan_hk_schools

        # In-memory DB does not create a literal ':memory:' file on disk
        mem_db = TimetableDB(":memory:")
        try:
            self.assertFalse(Path(":memory:").exists())
            mem_db.upsert_school(
                school_key="like-test-pct",
                name="100% Example_School",
                short_name="EX",
                calendar_mode="offline",
                calendar_page_url="https://example.edu.hk/cal",
                offline_config={"directory_source": "web_calendar"},
            )
            mem_db.upsert_school(
                school_key="like-test-other",
                name="1000 ExampleXSchool",
                short_name="EX2",
                calendar_mode="offline",
                calendar_page_url="https://example.edu.hk/cal",
                offline_config={"directory_source": "web_calendar"},
            )
            hits = mem_db.search_directory_schools("100% Example_School")
            self.assertEqual([h["school_key"] for h in hits], ["like-test-pct"])

            # upsert_user preserves existing school_key when given nonexistent non-empty key; "" unbinds
            mem_db.upsert_user("u_keep", school_key="like-test-pct", class_name="4A")
            mem_db.upsert_user("u_keep", school_key="nonexistent-key")
            self.assertEqual(mem_db.get_user("u_keep")["school_key"], "like-test-pct")
            mem_db.upsert_user("u_keep", school_key="")
            self.assertIsNone(mem_db.get_user("u_keep")["school_key"])

            # Midnight rollover: 23:55 push checked at 00:05 marks previous day in _push_target_date
            mem_db.upsert_user("u_mid", school_key="like-test-pct", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
            mem_db.update_user_dm_push("u_mid", enabled=True, push_time="23:55")
            due = mem_db.list_due_dm_push_users("2026-12-08", "00:05")
            self.assertEqual(len(due), 1)
            self.assertEqual(due[0]["_push_target_date"], "2026-12-07")
        finally:
            mem_db.close()

        # CooldownManager lazy expiry cleanup
        cd = CooldownManager()
        self.assertEqual(cd.check_and_touch("u1", "act", 10.0), 0.0)
        self.assertGreater(cd.check_and_touch("u1", "act", 10.0), 0.0)

        # scan_hk_schools helpers
        self.assertEqual(
            scan_hk_schools._normalize_edb_url("http://www.example.edu.hk:80/cal/"),
            ("https://www.example.edu.hk/cal/", "example.edu.hk", "/cal"),
        )
        shared_hol = "https://calendar.google.com/calendar/ical/en.hong_kong%23holiday%40group.v.calendar.google.com/public/basic.ics"
        k1, _ = scan_hk_schools._resolve_directory_school_key(
            self.db,
            {"url": "https://a.edu.hk", "name_en": "Alpha School", "host": "a.edu.hk"},
            {"school_key": "shared-hol", "events_ics_url": shared_hol},
        )
        k2, _ = scan_hk_schools._resolve_directory_school_key(
            self.db,
            {"url": "https://b.edu.hk", "name_en": "Beta School", "host": "b.edu.hk"},
            {"school_key": "shared-hol", "events_ics_url": shared_hol},
        )
        self.assertNotEqual(k1, k2)
        with patch.dict("os.environ", {"OPT_OUT_HOSTS": "optout.edu.hk, blocked.edu.hk"}):
            hosts = scan_hk_schools.load_opt_out_hosts()
            self.assertIn("optout.edu.hk", hosts)
            self.assertIn("blocked.edu.hk", hosts)

    def test_wave9_db_midnight_rollover_shared_guard_and_scanner_hostname(self) -> None:
        import tempfile
        from unittest.mock import patch
        import scan_hk_schools

        with tempfile.TemporaryDirectory() as tmpdir:
            tdb = TimetableDB(f"{tmpdir}/w9.db")
            try:
                tdb.upsert_school(school_key="w9-sch", name="W9 School", short_name="W9", calendar_mode="weekly", cycle_length=5)
                tdb.upsert_user("u_roll", school_key="w9-sch", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
                tdb.update_user_dm_push("u_roll", enabled=True, push_time="23:55")
                # Already pushed TODAY (2026-12-08) -> 00:05 rollover check MUST NOT re-push for yesterday!
                tdb.mark_dm_pushed("u_roll", "2026-12-08")
                self.assertEqual(tdb.list_due_dm_push_users("2026-12-08", "00:05"), [])

                # is_school_shared_or_directory includes manager's own managed_class
                tdb.upsert_user("u_mgr", school_key="w9-sch", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
                tdb.create_managed_class("u_mgr", school_key="w9-sch", school_name="W9", class_name="4A", homeroom="R1", template={"grid": {"1": [{"period": 1, "subject": "ENG"}]}})
                self.assertTrue(tdb.is_school_shared_or_directory("w9-sch", exclude_user_id="u_mgr"))

                # Exact hostname match prevents css.edu.hk matching excss.edu.hk
                tdb.upsert_school(
                    school_key="ext-shared",
                    name="Alpha Secondary",
                    short_name="Alpha",
                    calendar_mode="ics",
                    calendar_page_url="https://excss.edu.hk/cal",
                    cycle_ics_url="https://ext.example.com/c.ics",
                    cycle_length=6,
                )
                iso_key, _ = scan_hk_schools._resolve_directory_school_key(
                    tdb,
                    {"url": "https://css.edu.hk", "host": "css.edu.hk"},
                    {"school_key": "ext-shared", "calendar_page_url": "https://css.edu.hk/cal", "cycle_ics_url": "https://ext.example.com/c.ics"},
                )
                self.assertNotEqual(iso_key, "ext-shared")
            finally:
                tdb.close()

        # Opt-out normalizes full URLs with trailing slash/dot
        with patch.dict("os.environ", {"OPT_OUT_HOSTS": "https://www.OptOut.edu.hk./"}):
            self.assertIn("optout.edu.hk", scan_hk_schools.load_opt_out_hosts())


if __name__ == "__main__":
    unittest.main()
