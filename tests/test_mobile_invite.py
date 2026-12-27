import unittest
from types import SimpleNamespace

from class_sync_service import publish_class_from_manager
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from timetable_service import apply_template_to_user
from ui_class_admin import ClassAdminDashboardView, JoinClassCodeModal
from ui_setup import ShareCodeRedeemModal


class ClassInvite(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        apply_template_to_user(self.db, "mgr", _sample_template())
        self.cls = publish_class_from_manager(self.db, "mgr")["class"]
        self.panel = ClassAdminDashboardView(self.db, CooldownManager(), "mgr")

    async def preview(self, form_type, uid):
        x = _MockInter("mgr", guild=object())
        x.client = SimpleNamespace(application_id=1234)
        await self.panel._on_copy_invite(x)
        msg = x.response.sent[-1]
        self.assertIn("integration_type=1", msg["content"])
        self.assertTrue(msg["ephemeral"])
        form = form_type(self.db, CooldownManager(), uid)
        form.code_input._value = msg["content"]
        click = _MockInter(uid)
        await form.on_submit(click)
        self.assertIsNone(self.db.get_user(uid))
        self.assertIn("4A", click.response.edits[-1]["content"])
        return click.response.edits[-1]["view"]

    async def test_forwarded_invite_needs_confirmation(self):
        for uid, kind in (("a", JoinClassCodeModal), ("b", ShareCodeRedeemModal)):
            prompt = await self.preview(kind, uid)
            await prompt.confirm.callback(_MockInter(uid))
            self.assertEqual(self.db.get_user(uid)["managed_class_id"], self.cls["class_id"])

    async def test_rotation_invalidates_preview_only_after_consent(self):
        prompt = await self.preview(JoinClassCodeModal, "s")
        code = self.cls["join_code"]
        for action in ("cancel", "confirm"):
            x = _MockInter("mgr")
            await self.panel._on_rotate_code(x)
            self.assertIsNotNone(self.db.get_managed_class_by_join_code(code))
            view = x.response.edits[-1]["view"]
            await getattr(view, action).callback(_MockInter("mgr"))
        self.assertIsNone(self.db.get_managed_class_by_join_code(code))
        await prompt.confirm.callback(_MockInter("s"))
        self.assertIsNone(self.db.get_user("s"))
