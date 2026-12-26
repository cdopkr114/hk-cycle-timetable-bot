"""Partial regular times must not dismiss students while another lesson remains."""
import unittest

from db import CooldownManager, TimetableDB
from schedule_engine import build_user_schedule_payload
from tests.test_b2c2b_sync import _MockInter
from tests.test_dispatch_and_maintenance import NOW
from ui_setup_editors import CustomBellModal


class ManualBellTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="s", calendar_mode="weekly", cycle_length=5)
        self.db.upsert_user(701, school_key="s", language="en", cycle_days={
            "1": [{"period": 1, "subject": "ENG"}, {"period": 5, "subject": "MATH"}],
            "2": [{"period": 1, "subject": "BIO"}],
        })

    async def change_bell(self, regular):
        modal = CustomBellModal(self.db, CooldownManager(), "701")
        modal.regular_input._value = regular
        modal.compressed_input._value = "08:00-08:25"
        await modal.on_submit(_MockInter("701"))
        return self.db.get_user(701)["bell_schedule"]

    def current_card(self, hour):
        return build_user_schedule_payload(self.db, "701", now_dt=NOW.replace(hour=hour))[0]

    async def test_editing_one_clock_does_not_make_school_end_at_0845(self):
        bell = await self.change_bell("08:00-08:45")
        self.assertEqual(self.current_card(10)["info"]["date"], "2026-12-07")
        self.assertEqual(bell["regular"]["dismissal_hm"], [15, 35])
        self.assertNotIn("08:45 放學", bell["regular"]["morning_label"])
        self.assertEqual(bell["compressed"]["dismissal_hm"], [8, 25])

    async def test_partial_edit_keeps_previous_custom_cutoff(self):
        await self.change_bell("P1 08:15-09:00\nP5 13:15-14:00")
        bell = await self.change_bell("P1 08:00-08:45")
        self.assertEqual(bell["regular"]["dismissal_hm"], [14, 0])
        self.assertEqual(self.current_card(13)["info"]["date"], "2026-12-07")
        self.assertEqual(self.current_card(14)["info"]["date"], "2026-12-08")

    async def test_complete_short_day_uses_its_actual_final_bell(self):
        bell = await self.change_bell("P1 08:00-08:45\nP5 11:00-11:45")
        self.assertEqual(bell["regular"]["dismissal_hm"], [11, 45])
        self.assertEqual(self.current_card(12)["info"]["date"], "2026-12-08")

    async def test_late_day_specific_lesson_outlasts_regular_cutoff(self):
        self.db.upsert_user(701, cycle_days={
            "1": [{"period": 10, "subject": "ICT", "time": "16:00-16:45"}],
            "2": [{"period": 1, "subject": "BIO"}],
        })
        card = self.current_card(16)
        self.assertEqual(card["info"]["date"], "2026-12-07")
        self.assertEqual(card["live_status"]["active_period"], 10)
        self.assertEqual(self.current_card(17)["info"]["date"], "2026-12-08")
