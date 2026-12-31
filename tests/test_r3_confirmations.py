"""Destructive buttons must still describe the data they are about to remove."""
import unittest

from class_sync_service import join_managed_class, publish_class_from_manager
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_class_admin import ConfirmDisbandClassView
from ui_setup import CalibrationView, ConfirmDeleteView, MoreMenuView, apply_template_to_user


class ConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.args = (self.db, CooldownManager(), "mgr")
        apply_template_to_user(self.db, "mgr", _sample_template())

    def publish(self):
        return publish_class_from_manager(self.db, "mgr")["class"]

    async def test_delete_discloses_backup_retention_before_and_after_confirmation(self):
        for lang, notice, button in (("zh-Hant", "舊備份", "確認刪除個人資料"),
                                     ("zh-Hans", "旧备份", "确认删除个人资料"),
                                     ("en", "Earlier backups", "Delete My Profile")):
            with self.subTest(lang=lang):
                apply_template_to_user(self.db, "mgr", _sample_template())
                self.db.update_user_language("mgr", lang)
                menu = MoreMenuView(*self.args)
                click = _MockInter("mgr")
                await menu._on_delete(click)
                prompt = click.response.edits[-1]
                self.assertIn(notice, prompt["content"])
                self.assertIsNotNone(self.db.get_user("mgr"))
                confirm = prompt["view"].confirm_delete_btn
                self.assertIn(button, confirm.label)
                reply = _MockInter("mgr")
                await confirm.callback(reply)
                self.assertIsNone(self.db.get_user("mgr"))
                self.assertIn(notice, reply.response.edits[-1]["content"])
                menu.stop()

    async def test_cancel_beats_queued_delete(self):
        view = ConfirmDeleteView(*self.args)
        await view.cancel_btn.callback(_MockInter("mgr"))
        await view.confirm_delete_btn.callback(_MockInter("mgr"))
        self.assertIsNotNone(self.db.get_user("mgr"))

    async def test_successful_confirmation_cannot_delete_recreated_profile(self):
        view = ConfirmDeleteView(*self.args)
        await view.confirm_delete_btn.callback(_MockInter("mgr"))
        self.assertIsNone(self.db.get_user("mgr"))
        apply_template_to_user(self.db, "mgr", _sample_template())
        await view.confirm_delete_btn.callback(_MockInter("mgr"))
        self.assertIsNotNone(self.db.get_user("mgr"))

    async def test_new_timetable_survives_old_deletion(self):
        view = ConfirmDeleteView(*self.args)
        apply_template_to_user(self.db, "mgr", _sample_template("MATH"))
        before = self.db.get_user("mgr")
        inter = _MockInter("mgr")
        await view.confirm_delete_btn.callback(inter)
        self.assertEqual(self.db.get_user("mgr"), before)
        self.assertTrue(inter.response.sent[0]["ephemeral"])

    async def test_new_share_code_survives_old_deletion(self):
        view = ConfirmDeleteView(*self.args)
        code = self.db.create_share_code("mgr", "", {"class_name": "4A"})
        await view.confirm_delete_btn.callback(_MockInter("mgr"))
        self.assertIsNotNone(self.db.redeem_share_code(code))

    async def test_new_publication_survives_old_deletion(self):
        view = ConfirmDeleteView(*self.args)
        cls = self.publish()
        await view.confirm_delete_btn.callback(_MockInter("mgr"))
        self.assertEqual(self.db.get_managed_class(cls["class_id"]), cls)

    async def test_cancel_beats_queued_disband(self):
        cls = self.publish()
        view = ConfirmDisbandClassView(*self.args, cls["class_id"])
        await view.cancel_btn.callback(_MockInter("mgr"))
        await view.confirm_btn.callback(_MockInter("mgr"))
        self.assertEqual(self.db.get_managed_class(cls["class_id"]), cls)

    async def test_another_user_cannot_consume_or_confirm_manager_dialog(self):
        cls = self.publish()
        view = ConfirmDisbandClassView(*self.args, cls["class_id"])
        await view.confirm_btn.callback(_MockInter("other"))
        self.assertEqual(self.db.get_managed_class(cls["class_id"]), cls)
        await view.confirm_btn.callback(_MockInter("mgr"))
        self.assertIsNone(self.db.get_managed_class(cls["class_id"]))

    async def test_new_member_requires_fresh_confirmation(self):
        cls = self.publish()
        disband = ConfirmDisbandClassView(*self.args, cls["class_id"])
        delete = ConfirmDeleteView(*self.args)
        join_managed_class(self.db, "member", cls["join_code"])
        await disband.confirm_btn.callback(_MockInter("mgr"))
        await delete.confirm_delete_btn.callback(_MockInter("mgr"))
        self.assertEqual(self.db.get_user("member")["managed_class_id"], cls["class_id"])

    async def test_reset_cannot_erase_new_suspensions(self):
        self.db.update_user_calibration("mgr", {"anchor_day": 1})
        view = CalibrationView(self.db, "mgr")
        changed = {"anchor_day": 2, "suspended_dates": ["2026-09-10"]}
        self.db.update_user_calibration("mgr", changed)
        await view._on_reset(_MockInter("mgr"))
        self.assertEqual(self.db.get_user("mgr")["calibration"], changed)
        await CalibrationView(self.db, "mgr")._on_reset(_MockInter("mgr"))
        self.assertIsNone(self.db.get_user("mgr")["calibration"])
