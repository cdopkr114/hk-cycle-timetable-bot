"""Small policy tests independent of the Discord client."""

import unittest
from datetime import datetime

from db import TimetableDB
from notification_service import DeliverySlot, ReminderSettings, delivery_decision
from profile_guard import StaleProfileError


class NotificationPolicyTests(unittest.TestCase):
    def test_partial_import_and_explicit_empty_day_differ(self):
        profile = {"cycle_days": {"1": [{"subject": "PE"}], "2": []}}
        self.assertEqual(delivery_decision({"kind": "single", "info": {"cycle_day": 2}}, profile), "skip")
        self.assertEqual(delivery_decision({"kind": "single", "info": {"cycle_day": 3}}, profile), "send")
        failed = {"kind": "single", "has_live_ics": True, "info": {"live_ok": False}}
        self.assertEqual(delivery_decision(failed, profile), "retry")

    def test_old_slot_remains_ineligible_after_a_time_change(self):
        slot = DeliverySlot("21:00", "2026-09-10")
        profile = {"dm_push_enabled": True, "dm_push_time": "21:30", "dm_last_pushed_date": ""}
        self.assertFalse(slot.still_due(profile))

    def test_settings_are_consumed_after_a_successful_save(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        panel = ReminderSettings.from_user(db.upsert_user("user", language="en"))
        def clock():
            return datetime(2026, 9, 10, 22, 30)
        _, skip = panel.save(db, "user", clock, enabled=True, chosen="21:00")
        self.assertTrue(skip)
        self.assertEqual(db.get_user("user")["dm_last_pushed_date"], "2026-09-10")
        with self.assertRaises(StaleProfileError):
            panel.save(db, "user", clock, enabled=False)
