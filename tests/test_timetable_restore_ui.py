"""Both manual JSON import paths should honor backups and surface incomplete bells."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from db import CooldownManager, TimetableDB
from hk_holidays import get_default_bell_schedule
from tests.test_b2c2b_sync import _MockInter
from timetable_parser import parse_ai_json_timetable
from ui_setup import PasteAiJsonModal, UploadTimetablePdfModal, apply_template_to_user
from ui_setup_editors import build_user_backup_json


class TimetableRestoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.args = (self.db, CooldownManager(), "42")
        self.grid = {"1": [{"period": 1, "subject": "ENG"}, {"period": 5, "subject": "MATH"}]}
        self.previous = get_default_bell_schedule()
        self.db.upsert_user(42, language="en", bell_schedule=self.previous, cycle_days=self.grid)

    async def submit(self, raw, *, upload):
        inter = _MockInter("42")
        if upload:
            modal = UploadTimetablePdfModal(*self.args)
            modal.pdf_upload._values = [SimpleNamespace(filename="class.json", size=len(raw),
                                                        read=AsyncMock(return_value=raw.encode()))]
        else:
            modal = PasteAiJsonModal(*self.args)
            modal.json_input._value = raw
        await modal.on_submit(inter)
        return inter.response.edits[-1]["content"]

    async def test_real_backup_with_no_compressed_mode_clears_previous_bells(self):
        source = self.db.upsert_user(43, cycle_days=self.grid, bell_schedule={
            "regular": self.previous["regular"], "compressed": {}})
        await self.submit(build_user_backup_json(source), upload=True)
        self.assertEqual(self.db.get_user(42)["bell_schedule"]["compressed"], {})

    async def test_unspecified_compression_keeps_existing_custom_bell(self):
        data = {"grid": self.grid, "bell_schedule": {"regular": self.previous["regular"]}}
        parsed = parse_ai_json_timetable(json.dumps(data), strict_periods=True)
        restored, _ = apply_template_to_user(self.db, "42", parsed["template"])
        self.assertEqual(restored["bell_schedule"]["compressed"], self.previous["compressed"])

    async def test_paste_and_attachment_surface_partial_bell_warning(self):
        for upload in (False, True):
            for elective in (False, True):
                with self.subTest(upload=upload, elective=elective):
                    data = {"grid": self.grid, "bell": {"1": "08:10-08:50"}}
                    if elective:
                        data["elective_groups"] = {"ENG": [{"subject": "English"}]}
                    msg = await self.submit(json.dumps(data), upload=upload)
                    self.assertIn("dismissal", msg.lower())
                    self.assertIn("⚠️", msg)
                    self.assertNotRegex(msg, r"[\u4e00-\u9fff]")

    async def test_complete_bell_has_no_warning(self):
        raw = json.dumps({"grid": self.grid, "bell": {"5": "11:00-11:45"}})
        self.assertNotIn("⚠️", await self.submit(raw, upload=False))
