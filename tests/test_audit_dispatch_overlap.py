"""Offline concurrency tests against a temporary SQLite file, never Discord."""
import asyncio
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from bot import TimetableBotClient
from db import CooldownManager, TimetableDB, fcntl
from tests.test_dispatch_and_maintenance import NOW


class DispatchOverlapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "school day.db"
        self.db = TimetableDB(self.path)
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="weekly", calendar_mode="weekly", cycle_length=5)
        self.add_student("701")
        self.target = SimpleNamespace(send=AsyncMock())
        self.first = self.client(self.db)

    def add_student(self, uid):
        self.db.upsert_user(uid, school_key="weekly", cycle_days={"2": [{"period": 1, "subject": "ENG"}]})
        self.db.update_user_dm_push(uid, enabled=True)

    def client(self, db):
        client = TimetableBotClient(db=db, cooldowns=CooldownManager())
        self.addAsyncCleanup(client.close)
        client.get_user = lambda uid: self.target
        return client

    async def overlap(self, peer):
        started = asyncio.Event()
        release = asyncio.Event()

        async def hold_first(**kwargs):
            if not started.is_set():
                started.set()
                await release.wait()

        self.target.send.side_effect = hold_first
        task = asyncio.create_task(self.first.dispatch_due_dm_pushes(NOW))
        try:
            await asyncio.wait_for(started.wait(), 3)
            # Other instances should skip a busy batch, without holding SQLite
            # transactions open across Discord I/O.
            peer.db.update_user_language("701", "en")
            await asyncio.wait_for(peer.dispatch_due_dm_pushes(NOW), 3)
        finally:
            release.set()
            await task
        await peer.dispatch_due_dm_pushes(NOW)
        self.target.send.assert_awaited_once()

    async def test_clients_sharing_connection_do_not_duplicate_delivery(self):
        await self.overlap(self.client(self.db))

    @unittest.skipIf(fcntl is None, "requires POSIX file locks")
    async def test_independent_connections_and_file_uri_share_batch_lock(self):
        peer = TimetableDB(self.path.as_uri())
        self.addCleanup(peer.close)
        await self.overlap(self.client(peer))

    @unittest.skipIf(fcntl is None, "requires POSIX file locks")
    async def test_process_exit_releases_lock_without_removing_lockfile(self):
        code = """
import os, sys
from db import TimetableDB
db = TimetableDB(sys.argv[1])
with db.dm_dispatch_slot() as acquired:
    os._exit(0 if acquired else 2)
"""
        async def try_in_child():
            result = await asyncio.to_thread(
                subprocess.run, [sys.executable, "-B", "-c", code, str(self.path)],
                cwd=Path(__file__).resolve().parents[1] / "src", timeout=10,
            )
            return result.returncode

        with self.db.dm_dispatch_slot() as acquired:
            self.assertTrue(acquired)
            self.assertEqual(await try_in_child(), 2)
        self.assertEqual(await try_in_child(), 0)
        with self.db.dm_dispatch_slot() as recovered:
            self.assertTrue(recovered)

    async def test_cancellation_keeps_priority_over_a_failed_receipt(self):
        writing = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def fail(*args):
            loop.call_soon_threadsafe(writing.set)
            release.wait(4)
            raise sqlite3.OperationalError("busy")

        with patch.object(self.db, "record_dm_delivery", side_effect=fail):
            task = asyncio.create_task(self.first.dispatch_due_dm_pushes(NOW))
            try:
                await asyncio.wait_for(writing.wait(), 3)
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with self.db.dm_dispatch_slot() as acquired:
            self.assertTrue(acquired)

    async def test_shutdown_waits_for_receipt_after_successful_send(self):
        writing = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        original = self.db.record_dm_delivery

        def delayed(*args):
            loop.call_soon_threadsafe(writing.set)
            if not release.wait(4):
                raise TimeoutError
            original(*args)

        with patch.object(self.db, "record_dm_delivery", side_effect=delayed):
            task = asyncio.create_task(self.first.dispatch_due_dm_pushes(NOW))
            self.first._dm_task = task
            await asyncio.wait_for(writing.wait(), 3)
            stopping = asyncio.create_task(self.first.close())
            try:
                await asyncio.wait_for(asyncio.shield(stopping), 0.1)
            except asyncio.TimeoutError:
                pass
            finally:
                stopped_early = stopping.done()
                release.set()
                await stopping
            self.assertFalse(stopped_early)
            self.assertEqual(self.db.get_user("701")["dm_last_pushed_date"], NOW.date().isoformat())

    async def test_failed_disable_does_not_abort_remaining_deliveries(self):
        self.add_student("702")
        denied = discord.Forbidden(SimpleNamespace(status=403, reason="test"), "test")
        self.target.send.side_effect = [denied, None]
        with patch.object(self.db, "update_user_dm_push", side_effect=sqlite3.OperationalError("busy")):
            result = await self.first.dispatch_due_dm_pushes(NOW)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(self.target.send.await_count, 2)
