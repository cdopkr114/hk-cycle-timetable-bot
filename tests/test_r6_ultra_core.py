"""Round 6 Ultra audit regression tests: Batch 1 (db, schedule_engine, class_sync_service, hk_holidays)."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from class_sync_service import (
    export_class_pack_json,
    import_class_pack_json,
    join_managed_class,
    publish_class_calibration,
    publish_class_from_manager,
    sync_member_to_class,
)
from db import TimetableDB
from hk_holidays import lookup_subject_meta
from schedule_engine import (
    compute_live_lesson_status,
    find_next_school_day,
    get_day_info,
    parse_date_ranges_text,
)
from ui_setup import apply_template_to_user


def _tpl(days: int = 6) -> dict:
    return {
        "class_name": "4A",
        "homeroom": "R301",
        "cycle_length": days,
        "bell_schedule": {"regular": {"periods": {"1": "08:30-09:15"}, "dismissal_hm": [15, 35]}},
        "subjects": {"CHIN": {"name": "中文", "emoji": "📖"}},
        "elective_groups": {},
        "grid": {
            str(i): [{"period": 1, "subject": "CHIN", "room": "R301", "teacher": "T01"}]
            for i in range(1, days + 1)
        },
    }


class Round6UltraCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)

    def test_h1_01_only_if_outdated_skips_stale_query_resync(self) -> None:
        self.db.upsert_school(school_key="s1", name="S1", calendar_mode="offline", cycle_length=6)
        apply_template_to_user(self.db, "mgr", _tpl(6), school_key="s1")
        cls_v1 = publish_class_from_manager(self.db, "mgr")["class"]
        join_managed_class(self.db, "stu", cls_v1["join_code"])
        # Student edits homeroom locally (or manager holds unpublished draft)
        self.db.upsert_user("stu", homeroom="DRAFT999")
        # Class calibration bumps version to v2 while preserving student's local homeroom
        publish_class_calibration(self.db, "mgr", cls_v1["class_id"], {"anchor_date": "2026-09-07", "anchor_day": 2, "cycle_length": 6})
        self.assertEqual(self.db.get_user("stu")["homeroom"], "DRAFT999")
        # Stale reader that saw v1 now invokes lazy sync with only_if_outdated=True
        res = sync_member_to_class(self.db, "stu", cls_v1, only_if_outdated=True)
        self.assertTrue(res["skipped"])
        self.assertEqual(self.db.get_user("stu")["homeroom"], "DRAFT999")

    def test_h1_02_corrupt_share_code_and_class_template_rejected(self) -> None:
        code = self.db.create_share_code("u1", "s1", {"template": _tpl(6)})
        # Corrupt payload_json directly
        with self.db.transaction() as cur:
            cur.execute("UPDATE share_codes SET payload_json = '{bad' WHERE code = ?", (code,))
        with self.assertRaises(ValueError):
            self.db.redeem_share_code(code, require_valid_template=True)
        row = self.db._conn.execute("SELECT use_count FROM share_codes WHERE code = ?", (code,)).fetchone()
        self.assertEqual(row["use_count"], 0)

        code_empty = self.db.create_share_code("u1", "s1", {"template": {"grid": {}}})
        with self.assertRaises(ValueError):
            self.db.redeem_share_code(code_empty, require_valid_template=True)

        # Corrupt managed class template must not wipe student profile
        self.db.upsert_school(school_key="s1", name="S1", calendar_mode="offline", cycle_length=6)
        apply_template_to_user(self.db, "mgr", _tpl(6), school_key="s1")
        cls = publish_class_from_manager(self.db, "mgr")["class"]
        join_managed_class(self.db, "stu", cls["join_code"])
        with self.db.transaction() as cur:
            cur.execute("UPDATE managed_classes SET template_json = '{\"grid\":{}}' WHERE class_id = ?", (cls["class_id"],))
        with self.assertRaises(ValueError):
            sync_member_to_class(self.db, "stu", cls)
        self.assertTrue(any((self.db.get_user("stu")["cycle_days"] or {}).values()))

    def test_h1_04_directory_exclusion_handles_spaced_and_invalid_json(self) -> None:
        self.db.upsert_school(
            school_key="custom-pub-test",
            name="Private Spaced",
            short_name="PS",
            calendar_mode="ics",
            cycle_ics_url="https://priv.edu.hk/c.ics",
        )
        with self.db.transaction() as cur:
            cur.execute(
                "UPDATE schools SET offline_config_json = ? WHERE school_key = ?",
                ('{"user_submitted_ics": true}', "custom-pub-test"),
            )
        self.assertEqual(self.db.search_directory_schools("Private Spaced"), [])
        self.assertEqual(self.db.search_ics_schools("Private Spaced"), [])

        with self.db.transaction() as cur:
            cur.execute(
                "UPDATE schools SET offline_config_json = ? WHERE school_key = ?",
                ("{corrupt-json", "custom-pub-test"),
            )
        self.assertEqual(self.db.search_directory_schools("Private Spaced"), [])

    def test_h1_05_and_h1_13_cross_instance_backup_lock_and_future_mtime(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "timetable.db"
        bk_dir = Path(tmp.name) / "backups"
        with closing(TimetableDB(db_path)) as db0:
            db0.upsert_user("u1", class_name="4A")

        def do_backup(_i: int) -> Path:
            with closing(TimetableDB(db_path)) as inst:
                return inst.backup_to(bk_dir, keep_count=1)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(do_backup, range(4)))
        snaps = list(bk_dir.glob("timetable-*.db"))
        self.assertGreaterEqual(len(snaps), 1)

        # Future mtime must not poison latest_backup_mtime
        future_file = bk_dir / "timetable-20990101-000000.db"
        future_file.write_bytes(snaps[0].read_bytes())
        os.utime(future_file, (4070908800, 4070908800))
        with closing(TimetableDB(db_path)) as db1:
            latest = db1.latest_backup_mtime(bk_dir)
            self.assertLess(latest, 4070908800)

    def test_h1_06_pack_school_key_collision_retries(self) -> None:
        pack = {
            "schema_version": "b2c2b_class_pack_v1",
            "school": {"name": "Alpha", "short_name": "A", "calendar_mode": "offline", "cycle_length": 6, "offline_config": {}},
            "template": _tpl(6),
            "class_calibration": None,
        }
        with patch("class_sync_service.secrets.token_hex", side_effect=["aaaaaa111111", "aaaaaa111111", "bbbbbb222222"]):
            r1 = import_class_pack_json(self.db, "m1", json.dumps(pack))
            pack2 = json.loads(json.dumps(pack))
            pack2["school"]["name"] = "Beta"
            r2 = import_class_pack_json(self.db, "m2", json.dumps(pack2))
        self.assertNotEqual(r1["class"]["school_key"], r2["class"]["school_key"])
        self.assertEqual(self.db.get_school(r1["class"]["school_key"])["name"], "Alpha")
        self.assertEqual(self.db.get_school(r2["class"]["school_key"])["name"], "Beta")

    def test_h1_07_saturday_makeup_day_preserved_under_calibration_and_offset(self) -> None:
        cfg = {
            "school": {"calendar_mode": "snapshot", "cycle_length": 6},
            "offline_config": {
                "anchor_date": "2026-09-04",
                "anchor_day": 2,
                "cycle_length": 6,
                "use_hk_holidays": False,
                "school_weekdays": [0, 1, 2, 3, 4],
            },
            "calibration": {"anchor_date": "2026-09-04", "anchor_day": 2, "cycle_length": 6, "suspended_dates": []},
            "cycle_days": {str(i): [{"period": 1, "subject": "CHIN"}] for i in range(1, 7)},
        }
        cal = {"cycle_days": {"2026-09-04": 2, "2026-09-05": 3}, "event_ranges": []}
        sat = get_day_info(cfg, date(2026, 9, 5), cal)
        mon = get_day_info(cfg, date(2026, 9, 7), cal)
        self.assertEqual(sat["cycle_day"], 3)
        self.assertEqual(mon["cycle_day"], 4)

    def test_h1_09_and_h1_10_and_h1_11_legacy_migration_calibration_safety(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "legacy.db"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript("CREATE TABLE users(discord_user_id TEXT PRIMARY KEY, school_key TEXT); INSERT INTO users VALUES ('100', NULL);")
        with closing(TimetableDB(db_path)) as db:
            u = db.get_user("100")
            self.assertIsNotNone(u)
            self.assertEqual(u["class_name"], "")
            # Updating calibration for deleted user must NOT recreate it
            db.delete_user_data("100")
            self.assertIsNone(db.update_user_calibration("100", {"anchor_date": "2026-09-07", "anchor_day": 1}))
            self.assertIsNone(db.get_user("100"))
            # Malformed calibration_json must decode safely to None
            db.upsert_user("200", class_name="4A")
            with db.transaction() as cur:
                cur.execute("UPDATE users SET calibration_json = '[1,2,3]' WHERE discord_user_id = '200'")
            self.assertIsNone(db.get_user("200")["calibration"])

    def test_h1_14_dropped_section_does_not_migrate_personal_override_to_other_section(self) -> None:
        self.db.upsert_school(school_key="s1", name="S1", calendar_mode="offline", cycle_length=6)
        tpl1 = {
            "class_name": "4A",
            "homeroom": "R301",
            "cycle_length": 6,
            "bell_schedule": {"regular": {"periods": {"1": "08:30-09:15"}}},
            "subjects": {},
            "elective_groups": {
                "Elective 1": [
                    {"option_id": "CHEM#1", "subject": "CHEM", "teacher": "TA", "room": "LAB1"},
                    {"option_id": "CHEM#2", "subject": "CHEM", "teacher": "TB", "room": "LAB2"},
                ]
            },
            "grid": {"1": [{"period": 1, "subject": "Elective 1", "teacher": "", "room": ""}]},
        }
        apply_template_to_user(self.db, "mgr", tpl1, school_key="s1")
        cls = publish_class_from_manager(self.db, "mgr")["class"]
        join_managed_class(self.db, "stu", cls["join_code"])
        # Student picks CHEM#2 with custom room edit
        u = self.db.get_user("stu")
        raw = dict(u["raw_class_template"])
        raw["selected_electives"] = {"Elective 1": "CHEM#2"}
        raw["personal_lesson_edits"] = {"1:1": {"option": "CHEM#2", "teacher": "TB", "room": "CUSTOM_R"}}
        self.db.upsert_user("stu", raw_class_template=raw, electives_summary="CHEM")

        # Manager drops CHEM#2, leaving only CHEM#1 (TA/LAB1)
        tpl2 = json.loads(json.dumps(tpl1))
        tpl2["elective_groups"]["Elective 1"] = [{"option_id": "CHEM", "subject": "CHEM", "teacher": "TA", "room": "LAB1"}]
        apply_template_to_user(self.db, "mgr", tpl2, school_key="s1")
        publish_class_from_manager(self.db, "mgr")

        stu_after = self.db.get_user("stu")
        lesson = stu_after["cycle_days"]["1"][0]
        self.assertEqual(lesson["teacher"], "TA")
        self.assertEqual(lesson["room"], "LAB1")

    def test_h1_17_export_pack_rejects_dangling_school(self) -> None:
        self.db.upsert_school(school_key="s1", name="S1", calendar_mode="offline", cycle_length=6)
        apply_template_to_user(self.db, "mgr", _tpl(6), school_key="s1")
        cls = publish_class_from_manager(self.db, "mgr")["class"]
        with patch.object(self.db, "get_school", return_value=None):
            with self.assertRaises(ValueError):
                export_class_pack_json(self.db, cls["class_id"], "mgr")

    def test_h1_18_19_21_22_24_25_engine_and_subject_fixes(self) -> None:
        # H1-18: school cycle_length expanded from 6 -> 7 overrides stale offline_config cycle_length=6
        cfg18 = {
            "school": {"calendar_mode": "hybrid", "cycle_length": 7},
            "offline_config": {"anchor_date": "2026-09-07", "anchor_day": 6, "cycle_length": 6, "use_hk_holidays": False},
            "cycle_days": {str(i): [{"period": 1, "subject": "CHIN"}] for i in range(1, 8)},
        }
        info18 = get_day_info(cfg18, date(2026, 9, 9), {"cycle_days": {"2026-09-07": 6, "2026-09-08": 7}, "event_ranges": []})
        self.assertEqual(info18["cycle_day"], 1)

        # H1-19: explicit odd_even week correction applies to rest of same week
        cfg19 = {
            "school": {"calendar_mode": "odd_even", "cycle_length": 10},
            "offline_config": {"anchor_date": "2026-09-07", "anchor_week": "A", "use_hk_holidays": False},
            "cycle_days": {str(i): [{"period": 1, "subject": "CHIN"}] for i in range(1, 11)},
        }
        info19 = get_day_info(cfg19, date(2026, 9, 15), {"cycle_days": {"2026-09-07": 1, "2026-09-14": 1}, "event_ranges": []})
        self.assertEqual(info19["cycle_day"], 2)  # Week A Tuesday, NOT Week B

        # H1-21: strict mode rejects truncated Chinese date range missing end year
        with self.assertRaises(ValueError):
            parse_date_ranges_text("2026年9月7日至9月11日", strict=True)

        # H1-22: aware UTC datetime converts to HKT before date/hour checks
        utc_dt = datetime(2026, 9, 6, 16, 30, tzinfo=timezone.utc)  # 2026-09-07 00:30 HKT (Monday)
        cfg22 = {
            "school": {"calendar_mode": "weekly", "cycle_length": 5},
            "offline_config": {"use_hk_holidays": False},
            "bell_schedule": {"regular": {"periods": {"1": "08:30-09:15"}, "dismissal_hm": [15, 35]}},
            "cycle_days": {"1": [{"period": 1, "subject": "CHIN", "time": "08:30-09:15"}]},
        }
        nxt = find_next_school_day(cfg22, now_dt=utc_dt, cal={"cycle_days": {}, "event_ranges": []})
        self.assertEqual(nxt["info"]["date"], "2026-09-07")
        self.assertTrue(nxt["is_today_ongoing"])
        live = compute_live_lesson_status(nxt["info"]["lessons"], "2026-09-07", utc_dt)
        self.assertIsNotNone(live)

        # H1-24: malformed event element in ICS cache does not crash query
        cfg24 = {
            "school": {"calendar_mode": "ics", "cycle_length": 6},
            "cycle_days": {"1": [{"period": 1, "subject": "CHIN"}]},
        }
        info24 = get_day_info(cfg24, date(2026, 9, 7), {"cycle_days": {"2026-09-07": 1}, "event_ranges": [None, {}, {"start": "2026-09-07", "end": "2026-09-07", "summary": "OK"}]})
        self.assertEqual(info24["cycle_day"], 1)
        self.assertEqual(info24["events"], ["OK"])

        # H1-25: custom Chinese subject name for CS is NOT overwritten with Citizenship in EN mode
        meta_cs = lookup_subject_meta("CS", {"CS": {"name": "電腦科學", "emoji": "💻"}}, lang="en")
        self.assertEqual(meta_cs["name"], "電腦科學")
        meta_hist = lookup_subject_meta("HIST", {"HIST": {"name": "歷史", "emoji": "📜"}}, lang="en")
        self.assertEqual(meta_hist["name"], "History")


if __name__ == "__main__":
    unittest.main()
