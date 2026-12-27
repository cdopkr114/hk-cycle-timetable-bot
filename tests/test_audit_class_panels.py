"""Cross-device class actions must apply to the membership shown to the user."""
import json
import unittest
from unittest.mock import patch

from class_sync_service import (join_managed_class, leave_managed_class_keep_personal,
                                publish_class_from_manager, strip_personal_template_fields,
                                sync_member_to_class)
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_class_admin import ClassAdminDashboardView
from ui_setup import apply_template_to_user
from ui_setup_editors import EditLessonDetailModal


class ClassPanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.args = (self.db, CooldownManager(), "stu")
        apply_template_to_user(self.db, "mgr", _sample_template())
        self.cls = publish_class_from_manager(self.db, "mgr")["class"]
        self.join()

    def join(self):
        return join_managed_class(self.db, "stu", self.cls["join_code"])

    def rejoin(self):
        self.assertTrue(leave_managed_class_keep_personal(self.db, "stu"))
        self.join()

    def room(self):
        return self.db.get_user("stu")["cycle_days"]["1"][1]["room"]

    def editor(self):
        form = EditLessonDetailModal(*self.args, day_num=1, period_num=2)
        form.subject_input._value = "ENG"
        form.room_input._value = "R999"
        return form

    async def test_old_sync_does_not_discard_new_room(self):
        panel = ClassAdminDashboardView(*self.args)
        await self.editor().on_submit(_MockInter("stu"))
        self.assertEqual(self.room(), "R999")
        inter = _MockInter("stu")
        await panel._on_member_sync(inter)
        self.assertEqual(self.room(), "R999")
        self.assertTrue(inter.response.sent[0]["ephemeral"])

    async def test_sync_checks_again_in_worker(self):
        panel = ClassAdminDashboardView(*self.args)
        async def change_before_worker(callback, *args, **kwargs):
            await self.editor().on_submit(_MockInter("stu"))
            return callback(*args, **kwargs)
        with patch("ui_class_admin.asyncio.to_thread", change_before_worker):
            await panel._on_member_sync(_MockInter("stu"))
        self.assertEqual(self.room(), "R999")

    async def test_old_leave_cannot_detach_a_rejoined_member(self):
        panel = ClassAdminDashboardView(*self.args)
        self.rejoin()
        await panel._on_member_leave(_MockInter("stu"))
        self.assertEqual(self.db.get_user("stu")["managed_class_id"], self.cls["class_id"])
        await ClassAdminDashboardView(*self.args)._on_member_leave(_MockInter("stu"))
        self.assertFalse(self.db.get_user("stu")["managed_class_id"])

    async def test_old_editor_cannot_follow_a_rejoin_to_the_same_class(self):
        form = self.editor()
        self.rejoin()
        await form.on_submit(_MockInter("stu"))
        self.assertEqual(self.room(), "R301")

    async def test_new_panel_can_force_sync_after_language_change(self):
        await self.editor().on_submit(_MockInter("stu"))
        panel = ClassAdminDashboardView(*self.args)
        self.db.update_user_language("stu", "en")
        event = _MockInter("stu")
        await panel._on_member_sync(event)
        preview = event.response.edits[-1]
        self.assertIn("Day 1 P2", preview["content"])
        self.assertEqual(self.room(), "R999")
        await preview["view"].confirm.callback(_MockInter("stu"))
        self.assertEqual(self.room(), "R301")
        self.assertEqual(self.db.get_user("stu")["language"], "en")

    async def test_membership_identifier_is_stable_and_not_shared(self):
        before = self.db.get_user("stu")["raw_class_template"].get("import_nonce")
        self.assertTrue(before)
        sync_member_to_class(self.db, "stu", self.cls)
        current = self.db.get_user("stu")
        self.assertEqual(current["raw_class_template"].get("import_nonce"), before)
        self.assertNotIn(before, json.dumps(strip_personal_template_fields(current)))
        self.assertNotIn(before, json.dumps(self.db.get_managed_class(self.cls["class_id"])))

    async def test_stale_rotate_does_not_revoke_a_freshly_issued_code(self):
        panel = ClassAdminDashboardView(self.db, CooldownManager(), "mgr")
        updated = self.db.rotate_managed_class_join_code(self.cls["class_id"], "mgr")
        await panel._on_rotate_code(_MockInter("mgr"))
        current = self.db.get_managed_class(self.cls["class_id"])
        self.assertEqual(current["join_code"], updated["join_code"])

    async def test_cancel_or_edit_after_resync_preview(self):
        for action in ("cancel", "confirm"):
            await self.editor().on_submit(_MockInter("stu"))
            panel = ClassAdminDashboardView(self.db, CooldownManager(), "stu")
            x = _MockInter("stu")
            await panel._on_member_sync(x)
            if action == "confirm":
                self.db.upsert_user("stu", class_name="Newer")
            await getattr(x.response.edits[-1]["view"], action).callback(_MockInter("stu"))
            self.assertEqual(self.room(), "R999")
