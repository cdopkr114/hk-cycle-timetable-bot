"""Simulate gateway, shutdown, and Discord delivery races without a connection."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import discord

from bot import TimetableBotClient
from db import CooldownManager, TimetableDB

NOW = datetime(2026, 12, 7, 21, 5, tzinfo=timezone(timedelta(hours=8)))


class ClientLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.client = TimetableBotClient(db=self.db, cooldowns=CooldownManager())
        self.addAsyncCleanup(self.client.close)
        self.blocker = asyncio.Event()
        self.client.periodic_ics_refresh_loop = self.blocker.wait
        self.client.nightly_dm_push_loop = self.blocker.wait
        self.client.tree.sync = AsyncMock()

    async def test_every_registered_command_respects_channel_restrictions(self):
        self.client.allowed_channel_ids = {11}
        commands = self.client.tree.get_commands()
        self.assertEqual([cmd.name for cmd in commands], ["setup", "timetable", "calibrate", "share", "class"])
        for command in commands:
            with self.subTest(command=command.name):
                interaction = SimpleNamespace(
                    user=SimpleNamespace(id=12), guild=object(), channel_id=22,
                    locale=discord.Locale.american_english, response=AsyncMock(),
                )
                await command.callback(interaction)
                interaction.response.send_message.assert_awaited_once_with(
                    "Timetable commands are not enabled in this channel.", ephemeral=True,
                )
                interaction.response.defer.assert_not_awaited()
                interaction.guild = None
                self.assertTrue(self.client._is_channel_allowed(interaction))

    async def test_parallel_setup_registers_once_and_reconnect_repairs_only_dead_loop(self):
        async def sync():
            await asyncio.sleep(0)
        self.client.tree.sync.side_effect = sync
        await asyncio.gather(self.client.setup_hook(), self.client.setup_hook())
        self.client.tree.sync.assert_awaited_once()
        bg, dm = self.client._bg_task, self.client._dm_task
        dm.cancel()
        await asyncio.gather(dm, return_exceptions=True)
        await self.client.on_ready()
        self.assertIsNot(self.client._dm_task, dm)
        self.assertIs(self.client._bg_task, bg)
        replacement = self.client._dm_task
        await self.client.on_ready()
        self.assertIs(self.client._dm_task, replacement)
        bg.cancel()
        await asyncio.gather(bg, return_exceptions=True)
        await self.client.on_resumed()
        self.assertIsNot(self.client._bg_task, bg)
        self.assertIs(self.client._dm_task, replacement)
        self.client.tree.sync.assert_awaited_once()

    async def test_close_while_sync_is_pending_does_not_leave_workers(self):
        entered = asyncio.Event()
        async def sync():
            entered.set()
            await self.blocker.wait()
        self.client.tree.sync.side_effect = sync
        setup = asyncio.create_task(self.client.setup_hook())
        await asyncio.wait_for(entered.wait(), 2)
        await self.client.close()
        self.blocker.set()
        await setup
        await self.client.on_ready()
        self.assertIsNone(self.client._bg_task)
        self.assertIsNone(self.client._dm_task)

    async def test_concurrent_close_waits_for_worker_cleanup(self):
        entered = asyncio.Event()
        finished = asyncio.Event()
        async def slow_worker():
            try:
                entered.set()
                await self.blocker.wait()
            finally:
                for _ in range(8):
                    await asyncio.sleep(0)
                finished.set()
        self.client.periodic_ics_refresh_loop = slow_worker
        await self.client.setup_hook()
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.gather(self.client.close(), self.client.close())
        self.assertTrue(finished.is_set())
        self.assertTrue(self.client._dm_task.done())

    def prepare_dm(self):
        self.db.upsert_school(school_key="s", calendar_mode="weekly", cycle_length=5)
        self.db.upsert_user(10, school_key="s", cycle_days={"2": [{"period": 1, "subject": "ENG"}]})
        self.db.update_user_dm_push(10, enabled=True, push_time="21:00")
        self.client.get_user = lambda uid: None

    async def test_stale_forbidden_cannot_disable_rescheduled_push(self):
        self.prepare_dm()
        async def fetch(uid):
            self.db.update_user_dm_push(uid, enabled=True, push_time="22:00")
            raise discord.Forbidden(SimpleNamespace(status=403, reason="test"), "test")
        self.client.fetch_user = fetch
        result = await self.client.dispatch_due_dm_pushes(NOW)
        self.assertTrue(self.db.get_user(10)["dm_push_enabled"])
        self.assertEqual(result["forbidden_disabled"], 0)

    async def test_schedule_change_during_quiet_skip_does_not_consume_new_slot(self):
        self.prepare_dm()
        def changed(*args, **kwargs):
            self.db.update_user_dm_push(10, enabled=True, push_time="22:00")
            return {"kind": "single", "info": {"cycle_day": None}}, {}
        with patch("bot.build_user_schedule_payload", changed):
            await self.client.dispatch_due_dm_pushes(NOW)
        self.assertEqual(len(self.db.list_due_dm_push_users("2026-12-07", "22:01")), 1)
