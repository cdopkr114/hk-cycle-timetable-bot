"""Partial and multi-day timetable clocks must survive the real backup reader."""
import json
import unittest

from db import TimetableDB
from schedule_engine import build_user_schedule_payload
from tests.test_dispatch_and_maintenance import NOW
from tests.test_pdf_integrity import sheet
from timetable_parser import parse_ai_json_timetable, parse_timetable_tables
from ui_setup import apply_template_to_user
from ui_setup_editors import build_user_backup_json


class BellRoundTripTests(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="s", calendar_mode="weekly", cycle_length=5)

    def restore(self, result):
        self.assertTrue(result["ok"], result["error"])
        user, _ = apply_template_to_user(self.db, "first", result["template"], school_key="s")
        parsed = parse_ai_json_timetable(build_user_backup_json(user), strict_periods=True)
        self.assertTrue(parsed["ok"], parsed["error"])
        apply_template_to_user(self.db, "copy", parsed["template"], school_key="s")
        return parsed["template"]["bell_schedule"]["regular"]

    def times(self, mode):
        card, _ = build_user_schedule_payload(self.db, "copy", mode=mode, now_dt=NOW)
        return [row["time"] for row in card["info"]["lessons"]]

    def test_partial_json_times_take_priority_over_overlapping_presets(self):
        grid = {"1": [{"period": 1, "subject": "ENG", "time": "09:00-09:45"},
                      {"period": 5, "subject": "PE"}]}
        reg = self.restore(parse_ai_json_timetable(json.dumps({"grid": grid}), strict_periods=True))
        self.assertNotIn("2", reg["periods"])
        self.assertEqual(self.times("today"), ["09:00-09:45", "12:05-12:50"])
        self.assertEqual(reg["dismissal_hm"], [15, 35])

    def test_early_period_three_does_not_inherit_a_later_period_two(self):
        grid = {"1": [{"period": 3, "subject": "ENG", "time": "08:40-09:25"},
                      {"period": 5, "subject": "PE"}]}
        reg = self.restore(parse_ai_json_timetable(json.dumps({"grid": grid}), strict_periods=True))
        self.assertNotIn("1", reg["periods"])
        self.assertNotIn("2", reg["periods"])
        self.assertEqual(self.times("today")[0], "08:40-09:25")

    def test_partial_pdf_bell_survives_strict_json_restore(self):
        rows = sheet(range(1, 4), ("P1 09:00-09:45", "P5"))
        self.restore(parse_timetable_tables([rows], strict_periods=True))
        self.assertEqual(self.times("today")[0], "09:00-09:45")

    def test_split_pdf_does_not_replace_day_specific_times_with_presets(self):
        page_a = sheet(range(1, 4), ("P1 08:00-08:45", "P2 09:00-09:45"))
        page_b = sheet(range(4, 7), ("P1 08:15-09:00", "P2 09:15-10:00"))
        reg = self.restore(parse_timetable_tables([page_a, page_b], strict_periods=True))
        self.assertNotIn("1", reg["periods"])
        self.assertEqual(self.times("today"), ["08:00-08:45", "09:00-09:45"])
        self.assertEqual(self.db.get_user("copy")["cycle_days"]["4"][1]["time"], "09:15-10:00")

    def test_different_days_do_not_produce_an_impossible_global_clock(self):
        grid = {"1": [{"period": 1, "subject": "MATH", "time": "09:00-09:45"}],
                "2": [{"period": 2, "subject": "CHIN", "time": "09:30-10:15"}]}
        self.restore(parse_ai_json_timetable(json.dumps({"grid": grid}), strict_periods=True))
        self.assertEqual(self.times("today"), ["09:00-09:45"])
        self.assertEqual(self.times("tomorrow"), ["09:30-10:15"])
