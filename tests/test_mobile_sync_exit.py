import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from class_sync_service import join_managed_class, publish_class_from_manager
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_setup import (PasteAiJsonModal, ShareCodeRedeemModal, UploadTimetablePdfModal,
                      WeeklyCalendarModal, apply_template_to_user)


class SyncExitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.args = (self.db, CooldownManager(), "student")
        apply_template_to_user(self.db, "mgr", _sample_template())
        cls = publish_class_from_manager(self.db, "mgr")["class"]
        join_managed_class(self.db, "student", cls["join_code"])
        self.original = self.db.get_user("student")
        self.raw = '{"class_name":"4B","grid":{"1":[{"period":1,"subject":"ENG"}]}}'

    async def prompt(self, form):
        x = _MockInter("student")
        await form.on_submit(x)
        self.assertEqual(self.original, self.db.get_user("student"))
        msg = x.response.edits[-1]
        self.assertIn("退出", msg["content"])
        self.assertIn("4A", msg["content"])
        return msg["view"]

    async def test_cancel_stale_and_confirmed_json(self):
        for action in ("cancel", "confirm"):
            form = PasteAiJsonModal(*self.args)
            form.json_input._value = self.raw
            view = await self.prompt(form)
            await getattr(view, action).callback(_MockInter("student"))
            if action == "cancel":
                self.assertEqual(self.original, self.db.get_user("student"))
        after = self.db.get_user("student")
        self.assertFalse(after["managed_class_id"])
        self.assertEqual(after["class_name"], "4B")

    async def test_calendar_confirmation_preserves_newer_edits(self):
        form = WeeklyCalendarModal(*self.args)
        form.school_name._value = "New"
        form.hk_holidays._value = "No"
        view = await self.prompt(form)
        self.db.upsert_user("student", class_name="Newer")
        await view.confirm.callback(_MockInter("student"))
        self.assertEqual(self.db.get_user("student")["class_name"], "Newer")
        self.assertTrue(self.db.get_user("student")["managed_class_id"])

    async def test_file_waits_for_confirmation_without_second_download(self):
        form = UploadTimetablePdfModal(*self.args)
        read = AsyncMock(return_value=self.raw.encode())
        form.pdf_upload._values = [SimpleNamespace(filename="class.json", read=read)]
        view = await self.prompt(form)
        await view.confirm.callback(_MockInter("student"))
        self.assertEqual(self.db.get_user("student")["class_name"], "4B")
        read.assert_awaited_once()

    async def test_cancelled_share_code_is_not_consumed(self):
        key = self.db.create_share_code("source", "", {"template": _sample_template()})
        form = ShareCodeRedeemModal(*self.args)
        form.code_input._value = key
        view = await self.prompt(form)
        await view.cancel.callback(_MockInter("student"))
        self.assertEqual(self.db.redeem_share_code(key)["use_count"], 1)
