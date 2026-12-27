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

    async def test_bare_code_warns_before_removing_calendar(self):
        self.db.upsert_school(school_key="orig", name="School A", calendar_mode="offline")
        for kind in (ShareCodeRedeemModal, JoinClassCodeModal):
            uid = kind.__name__
            self.db.upsert_user(uid, school_key="orig", class_name="4B", language="en")
            before = self.db.get_user(uid)
            for action in ("cancel", "confirm"):
                form = kind(self.db, CooldownManager(), uid)
                form.code_input._value = self.cls["join_code"].lower()
                event = _MockInter(uid)
                await form.on_submit(event)
                preview = event.response.edits[-1]
                for term in ("4A", "4B", "School A", "removes"):
                    self.assertIn(term, preview["content"])
                self.assertEqual(self.db.get_user(uid), before)
                click = _MockInter(uid)
                await getattr(preview["view"], action).callback(click)
                if action == "cancel":
                    self.assertEqual(self.db.get_user(uid), before)
                else:
                    self.assertIn("Day 1", click.response.edits[-1]["content"])
                    self.assertFalse(self.db.get_user(uid)["school_key"])

    async def test_wrong_code_gets_directions(self):
        for kind, code, hint in ((JoinClassCodeModal, "HK-ABC123", "/setup"),
                                 (ShareCodeRedeemModal, "CAL-ABC123", "Cal Lib")):
            form = kind(self.db, CooldownManager(), "a", lang_override="en")
            form.code_input._value = code
            x = _MockInter("a")
            await form.on_submit(x)
            self.assertIn(hint, x.response.sent[-1]["content"])
            self.assertIsNone(self.db.get_user("a"))
