"""Simulate a private calendar change after the nightly card is built."""

import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import TimetableBotClient
from calendar_service import save_calendar_ranges
from db import CooldownManager, TimetableDB
from profile_guard import editor_context
from schedule_engine import build_user_schedule_payload
from tests.test_dispatch_and_maintenance import NOW


class ReminderReview(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="weekly-x", name="School", calendar_mode="weekly", cycle_length=5)
        self.db.upsert_user("701", school_key="weekly-x", cycle_days={"2": [{"period": 1, "subject": "ENG"}]})
        self.db.update_user_dm_push("701", enabled=True, push_time="21:00")
        self.client = TimetableBotClient(db=self.db, cooldowns=CooldownManager())
        self.addAsyncCleanup(self.client.close)
        self.receiver = SimpleNamespace(send=AsyncMock())
        self.client.get_user = lambda uid: self.receiver

    def change_holiday(self, closed):
        user = self.db.get_user("701")
        cfg = self.db.get_school(user["school_key"])["offline_config"]
        holiday = {"start": "2026-12-08", "end": "2026-12-08", "label": "Break"}
        saved = save_calendar_ranges(self.db, "701", (editor_context(user), cfg),
                                     [holiday] if closed else [], [], [])
        if not saved or self.db.get_user("701") != user:
            raise RuntimeError("Expected a school-only edit")

    async def edit_during_delivery(self, closed):
        def build(*args, **kwargs):
            result = build_user_schedule_payload(*args, **kwargs)
            self.change_holiday(closed)
            return result

        with patch("bot.build_user_schedule_payload", side_effect=build):
            first = await self.client.dispatch_due_dm_pushes(NOW)
        self.assertEqual(first["errors"], 0)
        actual, _ = build_user_schedule_payload(self.db, "701", mode="tomorrow", now_dt=NOW)
        self.assertEqual(actual["info"]["is_holiday"], closed)
        receipt = self.db.get_user("701")["dm_last_pushed_date"]
        await self.client.dispatch_due_dm_pushes(NOW + timedelta(minutes=1))
        return receipt

    async def test_holiday_added_during_delivery_cancels_stale_card(self):
        await self.edit_during_delivery(True)
        self.assertEqual(self.receiver.send.await_count, 0)

    async def test_holiday_removed_during_delivery_does_not_consume_tonight(self):
        self.change_holiday(True)
        receipt = await self.edit_during_delivery(False)
        self.assertEqual(self.receiver.send.await_count, 1, f"Receipt after first tick: {receipt}")

    async def test_edit_during_recipient_lookup_leaves_the_slot_open(self):
        async def change_before_send(uid):
            self.change_holiday(True)
            return self.receiver

        self.client.get_user = lambda uid: None
        self.client.fetch_user = change_before_send
        await self.client.dispatch_due_dm_pushes(NOW)
        self.receiver.send.assert_not_awaited()
        self.assertFalse(self.db.get_user("701")["dm_last_pushed_date"])

    async def test_stale_skip_is_rejected_inside_receipt_transaction(self):
        from notification_service import record_unsent_dm
        from profile_guard import calendar_revision

        self.change_holiday(True)
        profile = self.db.get_user("701")
        revision = calendar_revision(self.db, profile["school_key"])
        self.change_holiday(False)
        self.assertFalse(record_unsent_dm(self.db, profile, "2026-12-07", disable=False,
                                         expected_calendar=revision))
        self.assertFalse(self.db.get_user("701")["dm_last_pushed_date"])
