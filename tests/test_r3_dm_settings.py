"""Simulate two settings panels and changes while Discord is responding."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter
from tests.test_dispatch_and_maintenance import NOW
from ui_setup import DmPushSettingsView


class DmSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.args = (self.db, CooldownManager(), "7")
        self.db.upsert_user("7", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
        self.db.update_user_dm_push("7", enabled=True, push_time="21:00")
        clock = patch("ui_setup.get_local_now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def select(self, value):
        inter = _MockInter("7")
        inter.data = {"values": [value]}
        return inter

    async def test_duplicate_disable_cannot_reenable_notifications(self):
        view = DmPushSettingsView(*self.args)
        await view._on_toggle(_MockInter("7"))
        await view._on_toggle(_MockInter("7"))
        self.assertFalse(self.db.get_user("7")["dm_push_enabled"])

    async def test_old_time_picker_cannot_reenable_notifications(self):
        view = DmPushSettingsView(*self.args)
        self.db.update_user_dm_push("7", enabled=False)
        await view._on_select_time(self.select("22:30"))
        self.assertFalse(self.db.get_user("7")["dm_push_enabled"])

    async def test_older_panel_does_not_overwrite_new_slot(self):
        view = DmPushSettingsView(*self.args)
        self.db.update_user_dm_push("7", enabled=True, push_time="21:30")
        await view._on_select_time(self.select("22:30"))
        self.assertEqual(self.db.get_user("7")["dm_push_time"], "21:30")

    async def test_disable_allowed_even_if_lessons_have_been_cleared(self):
        self.db.upsert_user("7", cycle_days={})
        self.assertTrue(self.db.get_user("7")["dm_push_enabled"])
        await DmPushSettingsView(*self.args)._on_toggle(_MockInter("7"))
        self.assertFalse(self.db.get_user("7")["dm_push_enabled"])

    async def test_setting_and_delivery_marker_roll_back_together(self):
        view = DmPushSettingsView(*self.args)
        with patch.object(self.db, "mark_dm_pushed", side_effect=RuntimeError("busy")):
            with self.assertRaises(RuntimeError):
                await view._on_select_time(self.select("20:00"))
        self.assertEqual(self.db.get_user("7")["dm_push_time"], "21:00")

    async def test_same_minute_reselection_does_not_cause_a_second_dm(self):
        self.db.mark_dm_pushed("7", "2026-12-07")
        with patch("ui_setup.get_local_now", return_value=NOW.replace(minute=0)):
            await DmPushSettingsView(*self.args)._on_select_time(self.select("21:00"))
        self.assertEqual(self.db.list_due_dm_push_users("2026-12-07", "21:00"), [])

    async def test_test_dm_respects_opt_out_while_preparing(self):
        inter = _MockInter("7")
        inter.followup = SimpleNamespace(send=AsyncMock())
        inter.user.send = AsyncMock()

        def build(*args, **kwargs):
            self.db.update_user_dm_push("7", enabled=False)
            return {"kind": "single"}, {}

        with patch("ui_setup.build_user_schedule_payload", side_effect=build), patch("ui_setup.build_timetable_embed"):
            await DmPushSettingsView(*self.args)._on_test_dm(inter)
        inter.user.send.assert_not_awaited()
        inter.followup.send.assert_awaited_once()

    async def test_invalid_time_is_rejected_without_writing(self):
        view = DmPushSettingsView(*self.args)
        inter = self.select("04:00")
        await view._on_select_time(inter)
        self.assertEqual(self.db.get_user("7")["dm_push_time"], "21:00")
        self.assertTrue(inter.response.sent[0]["ephemeral"])
