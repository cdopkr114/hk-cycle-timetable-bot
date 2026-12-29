"""Late DM cards must describe the day seen by recipients, even after midnight."""
import unittest
from datetime import timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import TimetableBotClient
from db import CooldownManager, TimetableDB
from tests.test_dispatch_and_maintenance import NOW
from tests.test_r4_engine_sync_packs import _ics_feed


class DeliveryDateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="school", calendar_mode="weekly", cycle_length=5)
        self.db.upsert_user(100, school_key="school", language="en",
                            cycle_days={"2": [{"period": 1, "subject": "CHEM"}]})
        self.db.update_user_dm_push(100, enabled=True, push_time="23:55")
        self.client = TimetableBotClient(db=self.db, cooldowns=CooldownManager())
        self.addAsyncCleanup(self.client.close)
        self.receiver = SimpleNamespace(send=AsyncMock())
        self.client.get_user = lambda uid: self.receiver
        self.late = (NOW + timedelta(days=1)).replace(hour=0, minute=5)

    async def test_catch_up_after_midnight_uses_today_but_credits_yesterdays_slot(self):
        await self.client.dispatch_due_dm_pushes(self.late.astimezone(timezone.utc))
        await self.client.dispatch_due_dm_pushes(self.late)
        self.receiver.send.assert_awaited_once()
        msg = self.receiver.send.await_args.kwargs
        self.assertIn("Today", msg["content"])
        self.assertIn("Today", str(msg["embed"].to_dict()))
        self.assertNotIn("Tomorrow", str(msg["embed"].to_dict()))
        self.assertIn("2026-12-08", msg["embed"].footer.text)
        self.assertEqual(self.db.get_user(100)["dm_last_pushed_date"], "2026-12-07")

    async def test_on_time_english_reminder_still_says_tomorrow(self):
        await self.client.dispatch_due_dm_pushes(NOW.replace(hour=23, minute=56))
        msg = self.receiver.send.await_args.kwargs
        self.assertIn("Tomorrow", msg["content"])
        self.assertIn("Tomorrow", str(msg["embed"].to_dict()))

    async def test_crossing_midnight_during_lookup_defers_card_to_next_tick(self):
        self.client.get_user = lambda uid: None
        self.client.fetch_user = AsyncMock(return_value=self.receiver)
        with patch("bot.get_local_now", side_effect=[NOW.replace(hour=23, minute=59), self.late]):
            await self.client.dispatch_due_dm_pushes()
        self.receiver.send.assert_not_awaited()
        await self.client.dispatch_due_dm_pushes(self.late)
        self.assertIn("Today", self.receiver.send.await_args.kwargs["content"])

    async def test_transient_cycle_fetch_failure_does_not_consume_slot(self):
        self.db.upsert_school(school_key="school", calendar_mode="ics",
                              cycle_ics_url="https://example.org/c.ics")
        responses = [OSError("temporary"), _ics_feed(("20261208", "Day 2"))]
        # Advance the retry clock and the simulated dispatch clock together.
        with patch("schedule_engine.safe_fetch_text", side_effect=responses) as fetch, \
                patch("refresh_policy.monotonic", return_value=0) as clock:
            await self.client.dispatch_due_dm_pushes(self.late)
            self.receiver.send.assert_not_awaited()
            clock.return_value = 59
            await self.client.dispatch_due_dm_pushes(self.late + timedelta(seconds=59))
            self.receiver.send.assert_not_awaited()
            fetch.assert_called_once()
            clock.return_value = 60
            await self.client.dispatch_due_dm_pushes(self.late + timedelta(minutes=1))
            self.assertEqual(fetch.call_count, 2)
        self.receiver.send.assert_awaited_once()
        self.assertIn("CHEM", str(self.receiver.send.await_args.kwargs["embed"].to_dict()))

    async def test_real_rest_day_from_working_feed_still_consumes_slot(self):
        self.db.upsert_school(school_key="school", calendar_mode="ics",
                              cycle_ics_url="https://example.org/c.ics")
        with patch("schedule_engine.safe_fetch_text", return_value=_ics_feed(("20261209", "Day 2"))):
            await self.client.dispatch_due_dm_pushes(self.late)
        self.receiver.send.assert_not_awaited()
        self.assertEqual(self.db.get_user(100)["dm_last_pushed_date"], "2026-12-07")
