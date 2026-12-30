"""Member review through real service calls and simulated Discord interactions."""

import unittest

from class_sync_service import join_managed_class, publish_class_from_manager
from db import CooldownManager, TimetableDB
from schedule_engine import build_user_schedule_payload
from tests.test_b2c2b_sync import _MockInter
from timetable_service import apply_template_to_user, elective_revision, save_electives
from ui_class_admin import ClassAdminDashboardView
from ui_setup import CustomBellModal, EditOfflineEventsModal


def template(*sections):
    return {
        "cycle_length": 5,
        "grid": {"1": [{"period": 1, "subject": "E1"}]},
        "elective_groups": {"E1": [
            {"subject": "CHEM", "teacher": f"T{i}", "room": f"R{i}"} for i in sections
        ]},
    }


class ClassReview(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.args = (self.db, CooldownManager(), "student")
        self.db.upsert_school(school_key="weekly-origin", name="School", calendar_mode="weekly", cycle_length=5)
        apply_template_to_user(self.db, "manager", template(1, 2), school_key="weekly-origin")
        group = publish_class_from_manager(self.db, "manager")["class"]
        user = join_managed_class(self.db, "student", group["join_code"])["user"]
        save_electives(self.db, "student", user["raw_class_template"], {"E1": "CHEM#2"}, elective_revision(user))

    def monday(self):
        return build_user_schedule_payload(self.db, "student", custom="2026-09-07")[0]["info"]

    async def resync_once(self):
        event = _MockInter("student")
        await ClassAdminDashboardView(*self.args)._on_member_sync(event)
        return event.response.edits[-1]["content"]

    async def test_resync_does_not_remove_a_private_holiday_before_confirmation(self):
        form = EditOfflineEventsModal(*self.args)
        form.holidays_input._value = "2026-09-07 Break"
        await form.on_submit(_MockInter("student"))
        self.assertTrue(self.monday()["is_holiday"])
        private_key = self.db.get_user("student")["school_key"]
        self.assertTrue(private_key.startswith("fork-"))
        response = await self.resync_once()
        after = (self.monday()["is_holiday"], self.db.get_school(private_key) is not None)
        self.assertEqual(after, (True, True), response)

    async def test_resync_does_not_reset_custom_times_before_confirmation(self):
        form = CustomBellModal(*self.args)
        form.regular_input._value = "09:10-09:35"
        form.compressed_input._value = ""
        await form.on_submit(_MockInter("student"))
        self.assertEqual(self.monday()["lessons"][0]["time"], "09:10-09:35")
        response = await self.resync_once()
        self.assertEqual(self.monday()["lessons"][0]["time"], "09:10-09:35", response)

    def test_removed_section_is_not_confirmed_by_position(self):
        self.assertEqual(self.monday()["lessons"][0]["teacher"], "T2")
        apply_template_to_user(self.db, "manager", template(1, 3))
        publish_class_from_manager(self.db, "manager")
        payload, config = build_user_schedule_payload(self.db, "student", custom="2026-09-07")
        self.assertTrue(config["student"]["electives_pending"], payload["info"]["lessons"])

    async def test_publish_keeps_private_overrides_until_explicit_reset(self):
        holiday = EditOfflineEventsModal(*self.args)
        holiday.holidays_input._value = "2026-09-07 Break"
        await holiday.on_submit(_MockInter("student"))
        clocks = CustomBellModal(*self.args)
        clocks.regular_input._value = "09:10-09:35"
        clocks.compressed_input._value = ""
        await clocks.on_submit(_MockInter("student"))
        publish_class_from_manager(self.db, "manager")
        self.assertTrue(self.monday()["is_holiday"])
        self.assertEqual(self.db.get_user("student")["bell_schedule"]["regular"]["periods"]["1"], "09:10-09:35")
        event = _MockInter("student")
        await ClassAdminDashboardView(*self.args)._on_member_sync(event)
        preview = event.response.edits[-1]
        self.assertIn("個人校曆", preview["content"])
        self.assertIn("自訂鐘點", preview["content"])
        await preview["view"].confirm.callback(_MockInter("student"))
        self.assertFalse(self.monday()["is_holiday"])
        self.assertEqual(self.monday()["lessons"][0]["time"], "08:30-09:15")

    async def test_new_private_calendar_edit_invalidates_confirmation(self):
        form = EditOfflineEventsModal(*self.args)
        form.holidays_input._value = "2026-09-07 Break"
        await form.on_submit(_MockInter("student"))
        event = _MockInter("student")
        await ClassAdminDashboardView(*self.args)._on_member_sync(event)
        edit = EditOfflineEventsModal(self.db, CooldownManager(), "student")
        edit.holidays_input._value = "2026-09-07 Extra"
        await edit.on_submit(_MockInter("student"))
        await event.response.edits[-1]["view"].confirm.callback(_MockInter("student"))
        self.assertTrue(self.monday()["is_holiday"])
        self.assertIn("Extra", self.monday()["events"])
