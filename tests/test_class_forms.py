"""Forms opened on another device must not mutate a newer class."""
import unittest
from unittest.mock import AsyncMock

from class_sync_service import publish_class_calibration, publish_class_from_manager
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_class_admin import (ClassAdminDashboardView, ClassCalibrationModal, ClassPublishNoteModal,
                            ConfirmDisbandClassView, ConfirmPublishClassView, JoinClassCodeModal)
from ui_setup import apply_template_to_user


class ClassFormTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.args = (self.db, CooldownManager(), "mgr")
        apply_template_to_user(self.db, "mgr", _sample_template())

    def publish(self):
        return publish_class_from_manager(self.db, "mgr")["class"]

    async def preview(self):
        panel = ClassAdminDashboardView(*self.args)
        click = _MockInter("mgr")
        click.response.send_modal = AsyncMock()
        await panel._on_create_class(click)
        click.response.send_modal.assert_not_awaited()
        message = click.response.edits[-1]
        self.assertIsInstance(message["view"], ConfirmPublishClassView)
        self.assertFalse(self.db.list_managed_classes_by_manager("mgr"))
        return message["view"], message["embed"]

    async def test_publish_is_private_owner_only_and_one_shot(self):
        self.db.upsert_school(school_key="school", name="Test School", calendar_mode="weekly", cycle_length=5)
        self.db.upsert_user("mgr", school_key="school", day_tips={"1": "PrivateReminder"})
        view, embed = await self.preview()
        self.assertEqual([field.value for field in embed.fields], ["4A", "Test School"])
        self.assertNotIn("PrivateReminder", str(embed.to_dict()))
        self.assertNotIn("變更說明", str(embed.to_dict()))
        intruder = _MockInter("other")
        await view.confirm_btn.callback(intruder)
        self.assertTrue(intruder.response.sent[-1]["ephemeral"])
        self.assertFalse(self.db.list_managed_classes_by_manager("mgr"))
        click = _MockInter("mgr")
        await view.confirm_btn.callback(click)
        cls, = self.db.list_managed_classes_by_manager("mgr")
        self.assertEqual(cls["version"], 1)
        self.assertEqual(cls["last_change_note"], "初始班別課表已發布")
        self.assertIn(cls["join_code"], click.response.edits[-1]["content"])
        self.assertEqual(click.response.edits[-1]["view"].role, "manager")
        await view.confirm_btn.callback(_MockInter("mgr"))
        self.assertEqual(self.db.list_managed_classes_by_manager("mgr"), [cls])

    async def test_cancel_returns_to_class_and_rejects_late_confirm(self):
        for lang, label, missing in (("zh-Hant", "確認發布", "尚未綁定"),
                                     ("zh-Hans", "确认发布", "尚未绑定"),
                                     ("en", "Publish", "No calendar")):
            with self.subTest(lang=lang):
                self.db.update_user_language("mgr", lang)
                view, embed = await self.preview()
                self.assertEqual(view.confirm_btn.label, label)
                self.assertIn(missing, embed.fields[1].value)
                inter = _MockInter("mgr")
                await view.cancel_btn.callback(inter)
                self.assertIsInstance(inter.response.edits[-1]["view"], ClassAdminDashboardView)
                await view.confirm_btn.callback(_MockInter("mgr"))
                self.assertFalse(self.db.list_managed_classes_by_manager("mgr"))

    async def test_changed_draft_cannot_be_published_from_preview(self):
        view, _ = await self.preview()
        apply_template_to_user(self.db, "mgr", _sample_template("MATH"))
        await view.confirm_btn.callback(_MockInter("mgr"))
        self.assertFalse(self.db.list_managed_classes_by_manager("mgr"))

    async def test_only_updates_offer_an_optional_note(self):
        cls = self.publish()
        panel = ClassAdminDashboardView(*self.args)
        inter = _MockInter("mgr")
        inter.response.send_modal = AsyncMock()
        await panel._on_push_update(inter)
        modal = inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, ClassPublishNoteModal)
        self.assertFalse(modal.note_input.required)
        self.assertEqual(modal.note_input.max_length, 120)
        self.assertIn("選填", modal.children[0].text)
        modal.note_input._value = "Day 3 P4 MATH"
        await modal.on_submit(_MockInter("mgr"))
        updated = self.db.get_managed_class(cls["class_id"])
        self.assertEqual(updated["version"], 2)
        self.assertEqual(updated["last_change_note"], "Day 3 P4 MATH")

    async def test_old_create_is_not_converted_to_push(self):
        form, _ = await self.preview()
        cls = self.publish()
        inter = _MockInter("mgr")
        await form.confirm_btn.callback(inter)
        self.assertEqual(self.db.get_managed_class(cls["class_id"]), cls)
        self.assertIn("/class", inter.response.edits[-1]["content"])
        self.assertFalse(inter.response.sent)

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
        cls = self.publish()
        for form in (ClassPublishNoteModal(*self.args, class_id=cls["class_id"]), JoinClassCodeModal(*self.args)):
            with self.subTest(form=type(form).__name__):
                other = _MockInter("other")
                self.assertFalse(await form.interaction_check(other))
                self.assertTrue(other.response.sent[0]["ephemeral"])
                self.assertTrue(await form.interaction_check(_MockInter("mgr")))
                self.assertIsNotNone(form.timeout)

    async def test_cancel_or_confirm_cross_class_push(self):
        from class_sync_service import join_managed_class
        cls = self.publish()
        join_managed_class(self.db, "stu", cls["join_code"])
        apply_template_to_user(self.db, "mgr", dict(_sample_template(), class_name="5B"))
        for action in ("cancel", "confirm"):
            form = ClassPublishNoteModal(*self.args, class_id=cls["class_id"])
            event = _MockInter("mgr")
            await form.on_submit(event)
            preview = event.response.edits[-1]
            self.assertIn("4A", preview["content"])
            self.assertIn("5B", preview["content"])
            self.assertEqual(self.db.get_user("stu")["class_name"], "4A")
            click = _MockInter("mgr")
            await getattr(preview["view"], action).callback(click)
            expected = "4A" if action == "cancel" else "5B"
            self.assertEqual(self.db.get_user("stu")["class_name"], expected)
            if action == "confirm":
                self.assertIn("`1` 位同學", click.response.edits[-1]["content"])

    async def test_unchanged_draft_does_not_push(self):
        cls = self.publish()
        modal = ClassPublishNoteModal(*self.args, class_id=cls["class_id"])
        self.assertIn("0 位同學", modal.children[0].description)
        await modal.on_submit(_MockInter("mgr"))
        self.assertEqual(self.db.get_managed_class(cls["class_id"])["version"], 1)

    async def test_append_and_confirm_clear_calibration(self):
        cid = self.publish()["class_id"]
        old = {"anchor_day": 3, "anchor_date": "2026-09-02", "cycle_length": 6,
               "suspended_dates": ["2026-09-03"]}
        publish_class_calibration(self.db, "mgr", cid, old)
        form = ClassCalibrationModal(*self.args, cid)
        self.assertEqual(form.actual_input.default, "3")
        form.suspended_input._value = "2026-09-04"
        event = _MockInter("mgr")
        await form.on_submit(event)
        current = self.db.get_managed_class(cid)["class_calibration"]
        self.assertEqual(current["anchor_day"], 3)
        self.assertEqual(current["suspended_dates"], ["2026-09-03", "2026-09-04"])
        desc = event.response.edits[-1]["embed"].description
        self.assertIn("Day 3", desc)
        self.assertIn("2026-09-04", desc)
        for action in ("cancel", "confirm"):
            form = ClassCalibrationModal(self.db, CooldownManager(), "mgr", cid)
            form.actual_input._value = ""
            form.current_fields[0]._value = ""
            x = _MockInter("mgr")
            await form.on_submit(x)
            self.assertEqual(self.db.get_managed_class(cid)["class_calibration"], current)
            preview = x.response.edits[-1]
            self.assertIn("Day 3", preview["embed"].description)
            await getattr(preview["view"], action).callback(_MockInter("mgr"))
        self.assertFalse(self.db.get_managed_class(cid)["class_calibration"])
