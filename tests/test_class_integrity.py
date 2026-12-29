"""Regression tests for transactions, stale Discord panels and class synchronization."""

import asyncio
import json
import sqlite3
import unittest
from unittest.mock import patch

from class_sync_service import (
    export_class_pack_json,
    import_class_pack_json,
    join_managed_class,
    publish_class_calibration,
    publish_class_from_manager,
    sync_member_to_class,
)
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_class_admin import ClassAdminDashboardView
from ui_setup import ElectivePickerView, apply_template_to_user


class ClassIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="offline-a", name="School A", calendar_mode="offline")
        apply_template_to_user(self.db, "manager", _sample_template(), school_key="offline-a")
        self.cls = publish_class_from_manager(self.db, "manager")["class"]
        self.cid = self.cls["class_id"]
        join_managed_class(self.db, "student", self.cls["join_code"])

    def test_publication_reads_by_page_and_preserves_personal_fields(self):
        for i in range(39):
            join_managed_class(self.db, f"s{i}", self.cls["join_code"])
        self.db.upsert_user("s20", language="en", day_tips={"1": "Private"})
        self.db.update_user_dm_push("s20", enabled=True, push_time="19:18")
        apply_template_to_user(self.db, "manager", _sample_template("MATH"))
        selects = []
        self.db._conn.set_trace_callback(lambda q: selects.append(1) if q.strip().startswith("SELECT") else None)
        try:
            result = publish_class_from_manager(self.db, "manager", class_id=self.cid)
        finally:
            self.db._conn.set_trace_callback(None)
        self.assertEqual(result["synced_students"], 40)
        self.assertLessEqual(len(selects), 16)
        tokens = set()
        for uid in self.db.get_managed_class_member_ids(self.cid):
            if uid == "manager":
                continue
            user = self.db.get_user(uid)
            tokens.add(user["raw_class_template"]["import_nonce"])
            self.assertEqual(user["synced_class_version"], result["class"]["version"])
            self.assertEqual(user["day_tips"].get("1") == "Private", uid == "s20")
        self.assertEqual(len(tokens), 40)
        saved = self.db.get_user("s20")
        self.assertEqual((saved["language"], saved["dm_push_time"], saved["dm_push_enabled"]), ("en", "19:18", True))

    def test_partial_publication_rolls_back_both_version_and_all_users(self):
        join_managed_class(self.db, "second", self.cls["join_code"])
        apply_template_to_user(self.db, "manager", _sample_template("MATH"))
        before_class = self.db.get_managed_class(self.cid)
        members = self.db.get_managed_class_member_ids(self.cid)
        before = [self.db.get_user(uid) for uid in members]
        # Exercise a real mid-batch SQLite failure, after the first member was updated.
        self.db._conn.execute("""
            CREATE TEMP TRIGGER fail_late_member BEFORE UPDATE ON users
            WHEN NEW.discord_user_id = 'student'
            BEGIN SELECT RAISE(ABORT, 'interrupted'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted"):
            publish_class_from_manager(self.db, "manager", class_id=self.cid)
        self.assertEqual(self.db.get_managed_class(self.cid), before_class)
        self.assertEqual([self.db.get_user(uid) for uid in members], before)
        self.assertFalse(self.db._conn.in_transaction)

    def test_failed_pack_install_never_leaves_a_school_or_broken_class(self):
        pack = export_class_pack_json(self.db, self.cid, "manager")
        with patch.object(self.db, "bind_user_to_managed_class", return_value=False):
            with self.assertRaises(RuntimeError):
                import_class_pack_json(self.db, "importer", pack)
        self.assertIsNone(self.db.get_user("importer"))
        self.assertFalse(self.db.list_managed_classes_by_manager("importer"))
        self.assertEqual(self.db._conn.execute("SELECT COUNT(*) FROM schools").fetchone()[0], 1)

    def test_sync_must_not_recreate_deleted_or_departed_students(self):
        for uid in ("deleted", "departed"):
            join_managed_class(self.db, uid, self.cls["join_code"])
        self.db.delete_user_data("deleted")
        self.db.leave_managed_class("departed")
        for uid in ("deleted", "departed"):
            sync_member_to_class(self.db, uid, self.cls)
        self.assertIsNone(self.db.get_user("deleted"))
        self.assertEqual(self.db.get_user("departed")["managed_class_id"], "")

    def test_stale_version_cannot_undo_latest_publish_or_overwrite_manager_draft(self):
        apply_template_to_user(self.db, "manager", _sample_template("MATH"))
        publish_class_from_manager(self.db, "manager")
        sync_member_to_class(self.db, "student", self.cls)
        self.assertEqual(self.db.get_user("student")["synced_class_version"], 2)
        self.assertEqual(self.db.get_user("student")["cycle_days"]["1"][1]["subject"], "MATH")
        apply_template_to_user(self.db, "manager", _sample_template("BIO"))
        join_managed_class(self.db, "manager", self.cls["join_code"])
        self.assertEqual(self.db.get_user("manager")["cycle_days"]["1"][1]["subject"], "BIO")

    def test_calibration_only_update_keeps_students_local_edits_and_managers_new_school(self):
        local = self.db.get_user("student")["cycle_days"]
        local["1"][1]["room"] = "Special"
        self.db.upsert_user("student", cycle_days=local)
        self.db.upsert_school(school_key="offline-b", name="School B", calendar_mode="offline")
        draft = {"anchor_date": "2026-09-02", "anchor_day": 4, "cycle_length": 6}
        self.db.upsert_user("manager", school_key="offline-b", calibration=draft)
        cal = {"anchor_date": "2026-09-01", "anchor_day": 2, "cycle_length": 6}
        publish_class_calibration(self.db, "manager", self.cid, cal)
        student = self.db.get_user("student")
        self.assertEqual(student["cycle_days"], local)
        self.assertEqual(student["calibration"], cal)
        self.assertEqual(student["synced_class_version"], 2)
        self.assertEqual(self.db.get_user("manager")["calibration"], draft)

    def test_old_class_console_cannot_leave_or_rejoin_after_switch(self):
        async def interact():
            for action in ("_on_member_sync", "_on_member_leave"):
                join_managed_class(self.db, "student", self.cls["join_code"])
                panel = ClassAdminDashboardView(self.db, CooldownManager(), "student")
                join_managed_class(self.db, "student", other["join_code"])
                await getattr(panel, action)(_MockInter("student"))
                self.assertEqual(self.db.get_user("student")["managed_class_id"], other["class_id"])

        apply_template_to_user(self.db, "other", _sample_template("MATH"))
        other = publish_class_from_manager(self.db, "other")["class"]
        asyncio.run(interact())

    def test_old_elective_picker_cannot_revert_class_update_or_restore_deleted_user(self):
        async def interact():
            for deleted in (False, True):
                user = self.db.get_user("student")
                picker = ElectivePickerView(self.db, "student", user["raw_class_template"])
                if deleted:
                    self.db.delete_user_data("student")
                else:
                    apply_template_to_user(self.db, "manager", _sample_template("MATH"))
                    publish_class_from_manager(self.db, "manager")
                await picker.confirm_btn.callback(_MockInter("student"))
                if deleted:
                    self.assertIsNone(self.db.get_user("student"))
                else:
                    self.assertEqual(self.db.get_user("student")["cycle_days"]["1"][1]["subject"], "MATH")

        asyncio.run(interact())

    def test_import_preserves_unnamed_school_and_cycle_calibration(self):
        raw = json.loads(export_class_pack_json(self.db, self.cid, "manager"))
        raw["school"].update(name="", short_name="", cycle_length=7,
                             offline_config={"anchor_date": "2026-09-01", "anchor_day": 1})
        raw["class_calibration"] = {"anchor_date": "2026-09-03", "anchor_day": 7}
        result = import_class_pack_json(self.db, "new", json.dumps(raw))
        self.assertIsNotNone(result["school_key"])
        self.assertEqual(self.db.get_user("new")["calibration"]["cycle_length"], 7)

    def test_all_groups_and_options_reachable_within_discord_limits(self):
        import discord
        template = {
            "elective_groups": {
                f"E{i}": [{"subject": "CHEM", "teacher": f"T{j}"} for j in range(26 if i == 5 else 2)]
                for i in range(1, 6)
            },
            "grid": {"1": [{"period": i, "subject": f"E{i}"} for i in range(1, 6)]},
        }
        apply_template_to_user(self.db, "picker", template)

        async def interact():
            view = ElectivePickerView(self.db, "picker", template)
            visited = set()
            for page in range(len(view.pages)):
                selects = [s for s in view.children if isinstance(s, discord.ui.Select)]
                self.assertLessEqual(len(selects), 4)
                for select in selects:
                    self.assertLessEqual(len(select.options), 25)
                    visited.update((select.group_name, opt.value) for opt in select.options)
                if page < len(view.pages) - 1:
                    await view.next_btn.callback(_MockInter("picker"))
            self.assertEqual(len(visited), 34)
            self.assertIn(("E5", "CHEM#26"), visited)
            view.selected["E5"] = "CHEM#26"
            await view.confirm_btn.callback(_MockInter("picker"))
            self.assertEqual(self.db.get_user("picker")["cycle_days"]["1"][-1]["teacher"], "T25")

        asyncio.run(interact())

    def test_duplicate_subject_selection_survives_reordering_and_personal_backup(self):
        from timetable_parser import parse_ai_json_timetable
        from ui_setup_editors import build_user_backup_json
        template = _sample_template()
        options = [{"subject": "CHEM", "teacher": "T01"}, {"subject": "CHEM", "teacher": "T02"}]
        template["elective_groups"]["Elective 1"] = options
        apply_template_to_user(self.db, "picker", template)

        async def choose():
            view = ElectivePickerView(self.db, "picker", template)
            view.selected["Elective 1"] = "CHEM#2"
            await view.confirm_btn.callback(_MockInter("picker"))

        asyncio.run(choose())
        backup = build_user_backup_json(self.db.get_user("picker"))
        restored = parse_ai_json_timetable(backup)
        self.assertTrue(restored["ok"])
        user, needs_picker = apply_template_to_user(self.db, "restore", restored["template"])
        self.assertTrue(needs_picker)
        self.assertEqual(user["cycle_days"]["1"][0]["teacher"], "T02")
        options.reverse()
        new_user, _ = apply_template_to_user(self.db, "picker", template)
        self.assertEqual(new_user["cycle_days"]["1"][0]["teacher"], "T02")
        public = publish_class_from_manager(self.db, "restore")["class"]["template"]
        self.assertNotIn("selected_electives", public)
        self.assertNotIn("cycle_days", public)
