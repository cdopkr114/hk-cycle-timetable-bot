"""Simulated interactions spanning edits, class publications, backups and rebinds."""

import json
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from class_sync_service import join_managed_class, publish_class_from_manager, strip_personal_template_fields
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from timetable_parser import parse_ai_json_timetable
from ui_setup import (
    CalibrationModal, EditOfflineEventsModal, ElectivePickerView, PasteAiJsonModal, apply_template_to_user,
)
from ui_setup_editors import (
    AddLessonModal, CustomBellModal, EditDayTipModal, EditLessonDetailModal, build_user_backup_json,
)
from ui_setup_library import SnapshotPreviewConfirmView


class EditorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.cooldowns = CooldownManager()
        self.db.upsert_school(school_key="offline-a", name="Example", short_name="EX", calendar_mode="offline",
                              offline_config={"anchor_date": "2026-09-01", "anchor_day": 1})
        self.db.upsert_school(school_key="offline-b", name="Example B", short_name="EXB", calendar_mode="offline")
        apply_template_to_user(self.db, "mgr", _sample_template(), school_key="offline-a")
        self.cls = publish_class_from_manager(self.db, "mgr")["class"]
        join_managed_class(self.db, "stu", self.cls["join_code"])
        self.args = (self.db, self.cooldowns, "stu")

    def student(self):
        return self.db.get_user("stu")

    async def test_old_lesson_editor_cannot_overwrite_new_class_publication(self):
        edit = EditLessonDetailModal(*self.args, day_num=1, period_num=2)
        edit.subject_input._value = "PHY"
        apply_template_to_user(self.db, "mgr", _sample_template("ICT"))
        publish_class_from_manager(self.db, "mgr")
        await edit.on_submit(_MockInter("stu"))
        self.assertEqual(self.student()["cycle_days"]["1"][1]["subject"], "ICT")

    async def test_add_occupied_period_does_not_replace_lesson(self):
        for number in ("P2", "²"):
            add = AddLessonModal(*self.args, day_num=1)
            add.period_input._value = number
            add.subject_input._value = "MATH"
            await add.on_submit(_MockInter("stu"))
            self.assertEqual(self.student()["cycle_days"]["1"][1]["subject"], "ENG")

    async def test_personal_elective_room_and_teacher_round_trip_without_sharing(self):
        edit = EditLessonDetailModal(*self.args, day_num=1, period_num=1)
        edit.subject_input._value = "CHEM"
        edit.teacher_input._value = "SpecialTeacher"
        edit.room_input._value = "SpecialRoom"
        await edit.on_submit(_MockInter("stu"))
        user = self.student()
        self.assertEqual(user["raw_class_template"]["grid"]["1"][0]["subject"], "Elective 1")
        self.assertNotIn("Special", json.dumps(strip_personal_template_fields(user)))
        parsed = parse_ai_json_timetable(build_user_backup_json(user))
        self.assertTrue(parsed["ok"])
        restored, _ = apply_template_to_user(self.db, "restored", parsed["template"])
        self.assertEqual(restored["cycle_days"]["1"][0]["room"], "SpecialRoom")
        self.assertEqual(restored["cycle_days"]["1"][0]["teacher"], "SpecialTeacher")
        picker = ElectivePickerView(self.db, "stu", user["raw_class_template"])
        picker.selected["Elective 1"] = "BIO"
        await picker.confirm_btn.callback(_MockInter("stu"))
        self.assertEqual(self.student()["cycle_days"]["1"][0]["room"], "B.LAB")

    async def test_cleared_imported_reminder_does_not_return_after_elective_change(self):
        template = _sample_template()
        template["day_tips"] = {"1": "Old note"}
        apply_template_to_user(self.db, "stu", template)
        editor = EditDayTipModal(*self.args, day_num=1)
        editor.tip_input._value = ""
        await editor.on_submit(_MockInter("stu"))
        picker = ElectivePickerView(self.db, "stu", self.student()["raw_class_template"])
        await picker.confirm_btn.callback(_MockInter("stu"))
        self.assertNotEqual(self.student()["day_tips"].get("1"), "Old note")

    async def test_new_independent_import_survives_old_class_push(self):
        apply_template_to_user(self.db, "stu", _sample_template("SELF"))
        apply_template_to_user(self.db, "mgr", _sample_template("ICT"))
        publish_class_from_manager(self.db, "mgr")
        self.assertEqual(self.student()["cycle_days"]["1"][1]["subject"], "SELF")
        self.assertFalse(self.student()["managed_class_id"])
        self.assertEqual(self.db.get_user("mgr")["managed_class_id"], self.cls["class_id"])

    async def test_rejected_legacy_duplicate_leaves_timetable_untouched(self):
        before = self.student()
        modal = PasteAiJsonModal(*self.args)
        modal.json_input._value = '{"cycle_days":{"1":[{"period":1,"subject":"ENG"},{"period":1,"subject":"MATH"}]}}'
        await modal.on_submit(_MockInter("stu"))
        self.assertEqual(self.student(), before)

    async def test_old_event_bell_and_calibration_editors_cannot_modify_new_school(self):
        edit = EditOfflineEventsModal(*self.args)
        edit.holidays_input._value = "2026-12-01 Closed"
        bells = CustomBellModal(*self.args)
        bells.regular_input._value = "09:00-10:00"
        cal = CalibrationModal(self.db, "stu")
        cal.anchor_date._value = "2026-12-01"
        cal.actual_day._value = "2"
        self.db.bind_existing_school("stu", "offline-b")
        before = self.student()
        school = self.db.get_school("offline-b")
        for modal in (edit, bells, cal):
            await modal.on_submit(_MockInter("stu"))
        self.assertEqual(self.db.get_school("offline-b"), school)
        self.assertEqual(self.student(), before)

    async def test_partial_modal_preserves_hidden_holiday_ranges(self):
        days = [(date(2026, 9, 1) + timedelta(days=i)).isoformat() for i in range(108)]
        holidays = [{"start": day, "end": day, "label": "School Holiday"} for day in days]
        self.db.upsert_school(school_key="offline-b", calendar_mode="offline", offline_config={"holidays": holidays})
        self.db.bind_existing_school("stu", "offline-b")
        edit = EditOfflineEventsModal(*self.args)
        self.assertNotIn(days[-1], edit.holidays_input.default)
        edit.holidays_input._value = edit.holidays_input.default.replace("School Holiday", "Closed", 1)
        await edit.on_submit(_MockInter("stu"))
        saved = self.db.get_school(self.student()["school_key"])["offline_config"]["holidays"]
        self.assertEqual(len(saved), len(days))
        self.assertEqual(saved[0]["label"], "Closed")
        self.assertEqual(saved[-1], holidays[-1])

    async def test_editing_same_school_holidays_keeps_personal_calibration_on_publish(self):
        personal = {"anchor_date": "2026-09-01", "anchor_day": 3, "cycle_length": 6}
        self.db.update_user_calibration("stu", personal)
        edit = EditOfflineEventsModal(self.db, self.cooldowns, "mgr")
        edit.holidays_input._value = "2026-12-01 Closed"
        await edit.on_submit(_MockInter("mgr"))
        publish_class_from_manager(self.db, "mgr")
        self.assertNotEqual(self.student()["school_key"], "offline-a")
        self.assertEqual(self.student()["calibration"], personal)

    async def test_snapshot_creation_and_adoption_are_atomic_and_idempotent(self):
        draft = {"school_name": "Example", "academic_year": "2026-27", "calendar_payload": {"cycle_days": {"2026-09-01": 1}},
                 "calendar_mode": "snapshot", "cycle_length": 6}
        view = SnapshotPreviewConfirmView(*self.args, draft)
        async def consent():
            click = _MockInter("stu")
            await view.confirm_publish_btn.callback(click)
            return click.response.edits[-1]["view"]
        confirm = await consent()
        self.assertTrue(self.student()["managed_class_id"])
        with patch.object(self.db, "adopt_calendar_snapshot", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                await confirm.confirm.callback(_MockInter("stu"))
        self.assertEqual(self.db.search_calendar_snapshots("Example"), [])
        confirm = await consent()
        await confirm.confirm.callback(_MockInter("stu"))
        await view.confirm_publish_btn.callback(_MockInter("stu"))
        self.assertEqual(len(self.db.search_calendar_snapshots("Example")), 1)
        self.assertFalse(self.student()["managed_class_id"])
