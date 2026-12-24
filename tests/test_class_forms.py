"""Forms opened on another device must not mutate a newer class."""
import unittest

from class_sync_service import publish_class_calibration, publish_class_from_manager
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_class_admin import (ClassAdminDashboardView, ClassCalibrationModal, ClassPublishNoteModal,
                            ConfirmDisbandClassView, JoinClassCodeModal)
from ui_setup import apply_template_to_user


class ClassFormTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.args = (self.db, CooldownManager(), "mgr")
        apply_template_to_user(self.db, "mgr", _sample_template())

    def publish(self):
        return publish_class_from_manager(self.db, "mgr")["class"]

    async def test_old_create_is_not_converted_to_push(self):
        form = ClassPublishNoteModal(*self.args)
        cls = self.publish()
        inter = _MockInter("mgr")
        await form.on_submit(inter)
        self.assertEqual(self.db.get_managed_class(cls["class_id"]), cls)
        self.assertTrue(inter.response.sent[0]["ephemeral"])

    async def test_changed_draft_is_not_published_by_old_window(self):
        cls = self.publish()
        form = ClassPublishNoteModal(*self.args, class_id=cls["class_id"])
        apply_template_to_user(self.db, "mgr", _sample_template("MATH"))
        await form.on_submit(_MockInter("mgr"))
        self.assertEqual(self.db.get_managed_class(cls["class_id"])["version"], 1)

    async def test_stale_calibration_cannot_clear_newer_suspension(self):
        cid = self.publish()["class_id"]
        form = ClassCalibrationModal(*self.args, cid)
        cal = {"suspended_dates": ["2026-09-10"], "cycle_length": 6}
        publish_class_calibration(self.db, "mgr", cid, cal)
        await form.on_submit(_MockInter("mgr"))
        self.assertEqual(self.db.get_managed_class(cid)["class_calibration"], cal)

    async def test_old_disband_confirmation_cannot_remove_newer_class_version(self):
        cid = self.publish()["class_id"]
        confirm = ConfirmDisbandClassView(*self.args, cid)
        self.publish()
        await confirm.confirm_btn.callback(_MockInter("mgr"))
        self.assertIsNotNone(self.db.get_managed_class(cid))

    async def test_member_panel_never_shows_manager_join_code(self):
        cls = self.publish()
        from class_sync_service import join_managed_class
        join_managed_class(self.db, "member", cls["join_code"])
        panel = ClassAdminDashboardView(self.db, CooldownManager(), "member")
        inter = _MockInter("member")
        await panel._on_copy_code(inter)
        self.assertNotIn(cls["join_code"], inter.response.sent[0]["content"])

    async def test_modal_expires_and_is_owner_scoped(self):
        for form in (ClassPublishNoteModal(*self.args), JoinClassCodeModal(*self.args)):
            with self.subTest(form=type(form).__name__):
                other = _MockInter("other")
                self.assertFalse(await form.interaction_check(other))
                self.assertTrue(other.response.sent[0]["ephemeral"])
                self.assertTrue(await form.interaction_check(_MockInter("mgr")))
                self.assertIsNotNone(form.timeout)
