"""A personal override belongs only to the selected section and edited field."""
import json
import unittest

from class_sync_service import join_managed_class, publish_class_from_manager, strip_personal_template_fields
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from timetable_parser import parse_ai_json_timetable
from ui_setup import ElectivePickerView, apply_template_to_user
from ui_setup_editors import EditLessonDetailModal, build_user_backup_json


class PersonalElectiveFieldTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="s", calendar_mode="weekly", cycle_length=5)
        self.cooldowns = CooldownManager()

    def publish(self, tpl):
        apply_template_to_user(self.db, "mgr", tpl, school_key="s")
        return publish_class_from_manager(self.db, "mgr")["class"]

    def join(self):
        cls = self.publish(_sample_template())
        join_managed_class(self.db, "stu", cls["join_code"])

    def update_class(self):
        tpl = _sample_template()
        tpl["elective_groups"]["Elective 1"][0]["teacher"] = "T90"
        tpl["grid"]["1"][0]["room_override"]["CHEM"] = "R909"
        self.publish(tpl)

    def lesson(self, who="stu"):
        return self.db.get_user(who)["cycle_days"]["1"][0]

    async def edit(self, **fields):
        form = EditLessonDetailModal(self.db, self.cooldowns, "stu", day_num=1, period_num=1)
        for key, value in fields.items():
            getattr(form, key + "_input")._value = value
        await form.on_submit(_MockInter("stu"))

    async def pick(self, choice):
        picker = ElectivePickerView(self.db, "stu", self.db.get_user("stu")["raw_class_template"])
        picker.selected["Elective 1"] = choice
        await picker.confirm_btn.callback(_MockInter("stu"))

    async def test_teacher_only_follows_new_special_room_and_keeps_note(self):
        self.join()
        await self.edit(teacher="Tutor")
        self.update_class()
        lesson = self.lesson()
        self.assertEqual((lesson["teacher"], lesson["room"]), ("Tutor", "R909"))
        self.assertIn("R909", lesson["note"])

    async def test_room_only_follows_class_teacher_after_picker_and_sync(self):
        self.join()
        await self.edit(room="R888")
        await self.pick("CHEM")
        self.update_class()
        lesson = self.lesson()
        self.assertEqual((lesson["teacher"], lesson["room"]), ("T90", "R888"))
        self.assertNotIn("R909", lesson["note"])

    async def test_explicit_blank_room_is_different_from_inherited_room(self):
        self.join()
        await self.edit(room="")
        self.update_class()
        lesson = self.lesson()
        self.assertEqual((lesson["teacher"], lesson["room"]), ("T90", ""))

    async def test_resetting_one_override_to_default_restores_inheritance(self):
        self.join()
        await self.edit(room="R888", teacher="Tutor")
        await self.edit(room="R302")
        self.assertIn("R302", self.lesson()["note"])
        self.update_class()
        lesson = self.lesson()
        self.assertEqual((lesson["teacher"], lesson["room"]), ("Tutor", "R909"))

    async def test_single_field_backup_restores_but_share_has_no_personal_edits(self):
        self.join()
        await self.edit(teacher="Tutor")
        student = self.db.get_user("stu")
        self.assertNotIn("Tutor", json.dumps(strip_personal_template_fields(student)))
        parsed = parse_ai_json_timetable(build_user_backup_json(student), strict_periods=True)
        self.assertTrue(parsed["ok"], parsed["error"])
        apply_template_to_user(self.db, "copy", parsed["template"])
        self.assertEqual(self.lesson("copy")["teacher"], "Tutor")
        self.assertEqual(self.lesson("copy")["room"], "R302")
        self.assertIn("R302", self.lesson("copy")["note"])

    async def test_unchanged_numbered_section_without_metadata_keeps_its_edits(self):
        tpl = _sample_template()
        tpl["elective_groups"]["Elective 1"] = [{"subject": "CHEM"}, {"subject": "CHEM"}]
        apply_template_to_user(self.db, "stu", tpl)
        await self.pick("CHEM#2")
        await self.edit(room="Lab")
        await self.pick("CHEM#2")
        self.assertEqual(self.lesson()["room"], "Lab")
        await self.pick("CHEM#1")
        self.assertEqual(self.lesson()["room"], "R302")

    async def test_existing_two_field_backups_still_restore_both(self):
        tpl = _sample_template()
        tpl["personal_lesson_edits"] = {"1:1": {"option": "CHEM", "teacher": "", "room": "R801"}}
        parsed = parse_ai_json_timetable(json.dumps(tpl), strict_periods=True)
        self.assertTrue(parsed["ok"], parsed["error"])
        apply_template_to_user(self.db, "stu", parsed["template"])
        await self.pick("CHEM")
        self.assertEqual((self.lesson()["teacher"], self.lesson()["room"]), ("", "R801"))

    async def test_backup_keeps_current_values_for_readers_without_inheritance_support(self):
        self.join()
        await self.edit(teacher="Tutor")
        self.update_class()
        data = json.loads(build_user_backup_json(self.db.get_user("stu")))
        entry = data["personal_lesson_edits"]["1:1"]
        self.assertEqual((entry["teacher"], entry["room"]), ("Tutor", "R909"))
        parsed = parse_ai_json_timetable(json.dumps(data), strict_periods=True)
        self.assertTrue(parsed["ok"], parsed["error"])
        self.assertEqual(parsed["template"]["personal_lesson_edits"]["1:1"]["inherit"], "room")
        del entry["inherit"]
        legacy = parse_ai_json_timetable(json.dumps(data), strict_periods=True)
        apply_template_to_user(self.db, "copy", legacy["template"])
        self.assertEqual((self.lesson("copy")["teacher"], self.lesson("copy")["room"]), ("Tutor", "R909"))
