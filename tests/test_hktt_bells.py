"""Reproduce differences between imported lesson times and the times actually displayed."""

import json
import unittest

from db import TimetableDB
from schedule_engine import build_user_schedule_payload
from tests.test_dispatch_and_maintenance import NOW
from timetable_parser import parse_ai_json_timetable
from timetable_service import apply_template_to_user


def parse(grid, **fields):
    return parse_ai_json_timetable(json.dumps({"grid": grid, **fields}), strict_periods=True)


class TimeReview(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="s", calendar_mode="weekly", cycle_length=5)

    def install(self, uid, grid):
        result = parse(grid)
        self.assertTrue(result["ok"], result["error"])
        apply_template_to_user(self.db, uid, result["template"], school_key="s")

    def read(self, uid, mode="today"):
        card, _ = build_user_schedule_payload(self.db, uid, mode=mode, now_dt=NOW.replace(hour=9, minute=36))
        return [lesson["time"] for lesson in card["info"]["lessons"]]

    def test_existing_default_bell_does_not_override_new_per_day_times(self):
        self.install("existing", {"1": [{"period": 1, "subject": "ICT"}]})
        replacement = {
            "1": [{"period": 1, "subject": "MATH", "time": "08:15-09:00"}],
            "2": [{"period": 1, "subject": "ENG", "time": "08:25-09:10"}],
        }
        for uid in ("new", "existing"):
            self.install(uid, replacement)

        def both(uid):
            return self.read(uid) + self.read(uid, "tomorrow")

        self.assertEqual(both("new"), ["08:15-09:00", "08:25-09:10"])
        self.assertEqual(both("existing"), both("new"))

    def test_preset_period_two_does_not_start_during_period_one(self):
        self.install("new", {
            "1": [{"period": 1, "subject": "ENG", "time": "09:00-09:45"}, {"period": 2, "subject": "ICT"}],
            "2": [{"period": 1, "subject": "ENG", "time": "09:05-09:50"}, {"period": 2, "subject": "ICT"}],
        })
        first, second = self.read("new")
        self.assertEqual(first, "09:00-09:45")
        self.assertEqual(second, "")
        self.assertEqual(self.read("new", "tomorrow"), ["09:05-09:50", ""])

    def test_invalid_explicit_bell_cannot_silently_become_a_preset(self):
        parsed = parse({"1": [{"period": 1, "subject": "ENG"}]}, bell={"1": "09:00-09:90"})
        self.assertFalse(parsed["ok"])
        self.assertIn("第 1 節", parsed["error"])

    def test_strict_nested_compressed_bell_rejects_bad_range(self):
        result = parse({"1": [{"period": 1, "subject": "ENG"}]}, bell_schedule={
            "regular": {"periods": {"1": "08:00-08:45"}},
            "compressed": {"periods": {"1": "09:00-09:90"}},
        })
        self.assertFalse(result["ok"])

    def test_compatible_preset_can_fill_missing_next_period(self):
        self.install("new", {
            "1": [{"period": 1, "subject": "ENG", "time": "08:00-08:45"}, {"period": 2, "subject": "ICT"}],
            "2": [{"period": 1, "subject": "ENG", "time": "08:10-08:55"}, {"period": 2, "subject": "ICT"}],
        })
        self.assertEqual(self.read("new"), ["08:00-08:45", "09:30-10:15"])
