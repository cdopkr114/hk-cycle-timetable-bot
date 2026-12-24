"""Bound PDF memory use even if the submitting coroutine goes away."""
import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_setup import UploadTimetablePdfModal


class UploadLoadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.cooldowns = CooldownManager()

    def upload(self, uid, read=None):
        form = UploadTimetablePdfModal(self.db, self.cooldowns, uid)
        reader = read or AsyncMock(return_value=b"%PDF")
        form.pdf_upload._values = [SimpleNamespace(filename="class.pdf", read=reader)]
        return form, _MockInter(uid), reader

    async def test_parallel_upload_is_rejected_before_download_then_retries(self):
        started = asyncio.Event()
        resume = asyncio.Event()

        async def hold():
            started.set()
            await resume.wait()
            return b"%PDF"

        first, a, _ = self.upload("1", hold)
        second, b, read = self.upload("2")
        with patch("ui_setup.parse_timetable_pdf", return_value={"ok": True, "template": _sample_template()}):
            task = asyncio.create_task(first.on_submit(a))
            try:
                await asyncio.wait_for(started.wait(), 2)
                await second.on_submit(b)
                read.assert_not_awaited()
                self.assertTrue(b.response.sent[0]["ephemeral"])
            finally:
                resume.set()
                await task
            retry, inter, _ = self.upload("2")
            await retry.on_submit(inter)
            self.assertIsNotNone(self.db.get_user("2"))

    async def test_cancelled_waiter_does_not_release_a_running_worker(self):
        started = asyncio.Event()
        resume = threading.Event()
        loop = asyncio.get_running_loop()

        def parse(_):
            loop.call_soon_threadsafe(started.set)
            resume.wait(2)
            return {"ok": True, "template": _sample_template()}

        with patch("ui_setup.parse_timetable_pdf", side_effect=parse):
            first, a, _ = self.upload("1")
            task = asyncio.create_task(first.on_submit(a))
            try:
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                second, b, read = self.upload("2")
                await second.on_submit(b)
                read.assert_not_awaited()
                self.assertIsNone(self.db.get_user("1"))
            finally:
                resume.set()

    async def test_download_timeout_releases_slot(self):
        first, a, _ = self.upload("1", AsyncMock(side_effect=TimeoutError))
        await first.on_submit(a)
        self.assertTrue(a.response.edits)
        second, b, read = self.upload("2")
        await second.on_submit(b)
        read.assert_awaited_once()

    async def test_worker_failure_releases_slot(self):
        first, a, _ = self.upload("1")
        with patch("ui_setup.parse_timetable_pdf", side_effect=RuntimeError("failed")):
            with self.assertRaises(RuntimeError):
                await first.on_submit(a)
        second, b, read = self.upload("2")
        await second.on_submit(b)
        read.assert_awaited_once()
