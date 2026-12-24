"""Simulate delayed files and stale dialogs on a second device."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from class_sync_service import join_managed_class, publish_class_from_manager
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_class_admin import JoinClassCodeModal, ImportClassPackModal
from ui_setup import (PasteAiJsonModal, ShareCodeRedeemModal, UploadTimetablePdfModal,
                      apply_template_to_user)
from ui_setup_library import UploadCalendarJsonModal

JSON = b'{"class_name":"4B","grid":{"1":[{"period":1,"subject":"ENG"}]}}'


class ImportRaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.args = (self.db, CooldownManager(), "student")
        apply_template_to_user(self.db, "mgr", _sample_template())
        self.cls = publish_class_from_manager(self.db, "mgr")["class"]
        apply_template_to_user(self.db, "student", _sample_template("MATH"))

    async def test_old_paste_cannot_leave_new_class(self):
        form = PasteAiJsonModal(*self.args)
        form.json_input._value = JSON.decode()
        join_managed_class(self.db, "student", self.cls["join_code"])
        before = self.db.get_user("student")
        await form.on_submit(_MockInter("student"))
        self.assertEqual(self.db.get_user("student"), before)

    async def test_pdf_finished_after_deletion_must_not_recreate_profile(self):
        form = UploadTimetablePdfModal(*self.args)
        form.pdf_upload._values = [SimpleNamespace(filename="class.pdf", read=AsyncMock(return_value=b"%PDF"))]
        def parse(_):
            self.db.delete_user_data("student")
            return {"ok": True, "template": _sample_template()}
        with patch("ui_setup.parse_timetable_pdf", parse):
            await form.on_submit(_MockInter("student"))
        self.assertIsNone(self.db.get_user("student"))

    async def test_concurrent_file_import_preserves_newer_timetable(self):
        form = UploadTimetablePdfModal(*self.args)
        async def read():
            apply_template_to_user(self.db, "student", _sample_template("BIO"))
            return JSON
        form.pdf_upload._values = [SimpleNamespace(filename="class.json", read=read)]
        inter = _MockInter("student")
        await form.on_submit(inter)
        self.assertEqual(self.db.get_user("student")["cycle_days"]["1"][-1]["subject"], "BIO")
        self.assertIn("/setup", inter.response.edits[-1]["content"])

    async def test_broken_encoding_rejected_before_save_or_preview(self):
        broken = JSON.replace(b"ENG", b"E\xffNG")
        before = self.db.get_user("student")
        for form in (UploadTimetablePdfModal(*self.args), UploadCalendarJsonModal(*self.args),
                     ImportClassPackModal(*self.args)):
            with self.subTest(form=type(form).__name__):
                upload = getattr(form, "pdf_upload", None) or form.file_upload
                upload._values = [SimpleNamespace(filename="file.json", read=AsyncMock(return_value=broken))]
                inter = _MockInter("student")
                await form.on_submit(inter)
                self.assertIn("UTF-8", inter.response.edits[-1]["content"])
                self.assertEqual(self.db.get_user("student"), before)

    async def test_old_join_form_does_not_restore_deleted_user(self):
        for kind in (ShareCodeRedeemModal, JoinClassCodeModal):
            with self.subTest(form=kind.__name__):
                self.db.upsert_user("student", class_name="4A")
                form = kind(*self.args)
                form.code_input._value = self.cls["join_code"]
                self.db.delete_user_data("student")
                await form.on_submit(_MockInter("student"))
                self.assertIsNone(self.db.get_user("student"))

    async def test_language_change_does_not_block_normal_import(self):
        form = PasteAiJsonModal(*self.args)
        self.db.update_user_language("student", "en")
        form.json_input._value = JSON.decode()
        await form.on_submit(_MockInter("student"))
        user = self.db.get_user("student")
        self.assertEqual(user["class_name"], "4B")
        self.assertEqual(user["language"], "en")
