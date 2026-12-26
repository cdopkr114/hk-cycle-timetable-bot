"""Check the day returned by the engine after importing incomplete JSON clocks."""
import json
import unittest

from db import TimetableDB
from schedule_engine import build_user_schedule_payload
from tests.test_dispatch_and_maintenance import NOW
from timetable_parser import parse_ai_json_timetable
from ui_setup import apply_template_to_user


class ImportedBellTests(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="school", calendar_mode="weekly", cycle_length=5)
        self.grid = {"1": [{"period": 1, "subject": "ENG"}, {"period": 5, "subject": "PE"}]}
        self.times = {"1": "08:00-08:45"}

    def load(self, **data):
        result = parse_ai_json_timetable(json.dumps({"grid": self.grid, **data}), strict_periods=True)
        self.assertTrue(result["ok"], result["error"])
        apply_template_to_user(self.db, "701", result["template"], school_key="school")
        return result

    def query(self, **kwargs):
        return build_user_schedule_payload(self.db, "701", now_dt=NOW.replace(hour=10), **kwargs)[0]["info"]

    def test_partial_compact_bell_keeps_school_in_session_and_compressed_times(self):
        result = self.load(bell={"regular": self.times, "compressed": {"1": "08:15-08:40"}})
        self.assertEqual(self.query()["date"], "2026-12-07")
        self.assertEqual(self.query()["lessons"][0]["time"], "08:00-08:45")
        bell = result["template"]["bell_schedule"]
        self.assertEqual(bell["compressed"]["dismissal_hm"], [8, 40])
        self.assertNotIn("08:45 放學", bell["regular"]["morning_label"])
        self.assertTrue(result["warnings"])

    def test_nested_bell_does_not_infer_dismissal_from_period_one(self):
        result = self.load(bell_schedule={"regular": {"periods": self.times}})
        self.assertEqual(self.query()["date"], "2026-12-07")
        self.assertTrue(result["warnings"])

    def test_partial_bell_respects_explicit_dismissal_and_session_label(self):
        result = self.load(bell_schedule={"regular": {
            "periods": self.times, "morning_label": "Early lessons", "dismissal_hm": [12, 30]}})
        regular = result["template"]["bell_schedule"]["regular"]
        self.assertEqual(regular["dismissal_hm"], [12, 30])
        self.assertEqual(regular["morning_label"], "Early lessons")
        self.assertFalse(result["warnings"])

    def test_complete_short_school_day_does_not_gain_extra_hours(self):
        result = self.load(bell={"1": "08:00-08:45", "5": "11:00-11:45"})
        self.assertEqual(result["template"]["bell_schedule"]["regular"]["dismissal_hm"], [11, 45])
        self.assertFalse(result["warnings"])

    def test_conflicting_period_times_reach_the_card_for_each_weekday(self):
        grid = {day: [{"period": 1, "subject": "ENG", "time": t}]
                for day, t in (("1", "08:00-08:45"), ("2", "09:00-09:45"))}
        self.load(grid=grid)
        self.assertEqual(self.query(mode="today")["lessons"][0]["time"], "08:00-08:45")
        self.assertEqual(self.query(mode="tomorrow")["lessons"][0]["time"], "09:00-09:45")

    def test_partial_lesson_times_are_not_overwritten_by_the_preset(self):
        self.grid["1"][0]["time"] = "08:00-08:45"
        self.load()
        self.assertEqual(self.query()["lessons"][0]["time"], "08:00-08:45")
        self.assertEqual(self.query()["date"], "2026-12-07")
