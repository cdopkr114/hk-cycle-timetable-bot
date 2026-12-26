"""Simulate Discord editors left open across elective choices and publications."""
import unittest
from unittest.mock import patch

from class_sync_service import join_managed_class, publish_class_from_manager
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_setup import ElectivePickerView, apply_template_to_user
from ui_setup_editors import EditLessonDetailModal


class ElectiveEditorStateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="s", calendar_mode="weekly", cycle_length=5)
        self.args = (self.db, CooldownManager(), "stu")

    def editor(self, period=1):
        return EditLessonDetailModal(*self.args, day_num=1, period_num=period)

    def publish(self, tpl):
        apply_template_to_user(self.db, "mgr", tpl, school_key="s")
        return publish_class_from_manager(self.db, "mgr")["class"]

    async def test_noop_save_does_not_freeze_class_room_or_teacher(self):
        cls = self.publish(_sample_template())
        join_managed_class(self.db, "stu", cls["join_code"])
        await self.editor().on_submit(_MockInter("stu"))
        updated = _sample_template()
        updated["grid"]["1"][0]["room_override"]["CHEM"] = "LAB9"
        updated["elective_groups"]["Elective 1"][0]["teacher"] = "NEW"
        self.publish(updated)
        lesson = self.db.get_user("stu")["cycle_days"]["1"][0]
        self.assertEqual((lesson["teacher"], lesson["room"]), ("NEW", "LAB9"))

    async def test_noop_regular_lesson_preserves_raw_metadata_and_tips(self):
        tpl = _sample_template()
        tpl["grid"]["1"][1]["room_override"] = {"ENG": "HALL"}
        before, _ = apply_template_to_user(self.db, "stu", tpl)
        with patch.object(self.db, "upsert_user", wraps=self.db.upsert_user) as write:
            await self.editor(2).on_submit(_MockInter("stu"))
        write.assert_not_called()
        self.assertEqual(self.db.get_user("stu"), before)

    async def switch_sections(self):
        tpl = _sample_template()
        tpl["elective_groups"]["Elective 1"] = [
            {"subject": "CHEM", "teacher": "T01", "room": room} for room in ("R101", "R102")
        ]
        before, _ = apply_template_to_user(self.db, "stu", tpl)
        old = self.editor()
        other = self.editor(2)
        picker = ElectivePickerView(self.db, "stu", before["raw_class_template"])
        picker.selected["Elective 1"] = "CHEM#2"
        await picker.confirm_btn.callback(_MockInter("stu"))
        after = self.db.get_user("stu")
        self.assertEqual(before["cycle_days"]["1"], after["cycle_days"]["1"])
        self.assertEqual(after["cycle_days"]["2"][0]["room"], "R102")
        return old, other, after

    async def test_stale_edit_cannot_write_into_identical_looking_section(self):
        old, _, after = await self.switch_sections()
        old.room_input._value = "LIB"
        inter = _MockInter("stu")
        await old.on_submit(inter)
        self.assertEqual(self.db.get_user("stu")["cycle_days"], after["cycle_days"])
        self.assertIn("/setup", inter.response.sent[0]["content"])

    async def test_stale_delete_cannot_remove_other_section(self):
        old, _, after = await self.switch_sections()
        old.subject_input._value = ""
        await old.on_submit(_MockInter("stu"))
        self.assertEqual(self.db.get_user("stu")["cycle_days"], after["cycle_days"])

    async def test_unrelated_lesson_remains_editable_after_section_change(self):
        _, other, _ = await self.switch_sections()
        other.room_input._value = "LIB"
        await other.on_submit(_MockInter("stu"))
        self.assertEqual(self.db.get_user("stu")["cycle_days"]["1"][1]["room"], "LIB")
