"""Discord uploads should recover cleanly when the download fails."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import discord

from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter
from ui_class_admin import ImportClassPackModal
from ui_setup import UploadTimetablePdfModal
from ui_setup_library import UploadCalendarJsonModal


def missing_attachment():
    return discord.NotFound(SimpleNamespace(status=404, reason="Not found"), "expired")


class AttachmentRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.original = self.db.upsert_user(42, language="en", class_name="4A")

    def upload(self, modal, read, filename="file.json"):
        form = modal(self.db, CooldownManager(), "42")
        widget = getattr(form, "pdf_upload", None) or form.file_upload
        widget._values = [SimpleNamespace(filename=filename, read=read)]
        return form

    async def test_unavailable_json_does_not_change_any_profile(self):
        for modal in (UploadTimetablePdfModal, UploadCalendarJsonModal, ImportClassPackModal):
            for error in (TimeoutError(), missing_attachment(), aiohttp.ClientPayloadError("incomplete")):
                with self.subTest(modal=modal.__name__, error=type(error).__name__):
                    form = self.upload(modal, AsyncMock(side_effect=error))
                    inter = _MockInter("42")
                    await form.on_submit(inter)
                    self.assertTrue(inter.response.deferred)
                    self.assertIn("try again", inter.response.edits[-1]["content"].lower())
                    self.assertEqual(self.db.get_user(42), self.original)

    async def test_interrupted_pdf_releases_single_worker_slot(self):
        for _ in range(2):
            read = AsyncMock(side_effect=ConnectionResetError())
            inter = _MockInter("42")
            await self.upload(UploadTimetablePdfModal, read, "file.pdf").on_submit(inter)
            read.assert_awaited_once()
            self.assertIn("try again", inter.response.edits[-1]["content"].lower())

    async def test_reply_fallback_is_private_in_guild(self):
        inter = _MockInter("42", guild=object())
        inter.edit_original_response = AsyncMock(side_effect=missing_attachment())
        inter.followup = SimpleNamespace(send=AsyncMock())
        await self.upload(UploadCalendarJsonModal, AsyncMock(side_effect=OSError("internal"))).on_submit(inter)
        inter.followup.send.assert_awaited_once()
        self.assertTrue(inter.followup.send.await_args.kwargs["ephemeral"])
        self.assertNotIn("internal", str(inter.followup.send.await_args))

    async def test_download_deadline_cancels_the_stalled_read(self):
        cancelled = asyncio.Event()

        async def stall():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        inter = _MockInter("42")
        form = self.upload(UploadTimetablePdfModal, stall)
        with patch("ui_setup_common.ATTACHMENT_TIMEOUT_SECONDS", 0.02, create=True):
            await asyncio.wait_for(form.on_submit(inter), 1)
        self.assertTrue(cancelled.is_set())
        self.assertIn("timed out", inter.response.edits[-1]["content"])

    async def test_cancellation_still_propagates(self):
        form = self.upload(ImportClassPackModal, AsyncMock(side_effect=asyncio.CancelledError))
        with self.assertRaises(asyncio.CancelledError):
            await form.on_submit(_MockInter("42"))
