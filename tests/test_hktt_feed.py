"""Simulated ICS feeds go through the public schedule and reminder paths."""

import unittest
from unittest.mock import patch

from db import TimetableDB
from notification_service import delivery_decision
from schedule_engine import build_user_schedule_payload
from tests.test_r4_engine_sync_packs import _ics_feed


class FeedReview(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="s", calendar_mode="ics", cycle_ics_url="https://example.org/c.ics")
        self.profile = self.db.upsert_user(100, school_key="s", cycle_days={
            "3": [{"period": 1, "subject": "ENG"}],
            "4": [{"period": 1, "subject": "MATH"}],
        })

    def lookup(self, *titles):
        # A second valid day keeps the feed usable even if one marker is missed.
        feed = _ics_feed(*[("20270104", title) for title in titles], ("20270105", "Day 4"))
        with patch("schedule_engine.safe_fetch_text", return_value=feed):
            payload, _ = build_user_schedule_payload(self.db, 100, custom="2027-01-04")
        self.assertTrue(payload["info"]["live_ok"])
        return payload

    def assert_teaching_day(self, title):
        card = self.lookup("Day 3", title)
        info = card["info"]
        self.assertEqual(self.db.get_school("s")["cache_cycle_days"]["2027-01-04"], 3)
        self.assertEqual((info["cycle_day"], info["is_holiday"], info["is_exam"],
                          delivery_decision(card, self.profile)), (3, False, False, "send"), title)

    def test_return_to_school(self):
        self.assert_teaching_day("聖誕假期後復課")

    def test_international_is_not_national(self):
        self.assert_teaching_day("International Day of Peace")

    def test_dental_check_does_not_cancel_normal_lessons(self):
        self.assert_teaching_day("S1 Dental Examination (normal lessons)")

    def test_chinese_compressed_day_without_space(self):
        card = self.lookup("Day 3壓縮時間表")
        self.assertTrue(card["info"]["is_compressed"])
        self.assertEqual(card["info"]["cycle_day"], 3)

    def test_real_holidays_and_exam_still_cancel_a_cycle_day(self):
        from ics_utils import _classify_event_tags
        for title in ("National Day", "School Holidays", "聖誕假期"):
            self.assertIn("holiday", _classify_event_tags(title))
        self.assertIn("exam", _classify_event_tags("Term Exam (no normal lessons)"))

    def test_adjacent_text_still_rejects_ranges_and_out_of_bounds_days(self):
        from ics_utils import _extract_cycle_days_from_events
        for title in ("Day 15壓縮時間表", "Day 3-4壓縮時間表", "Day 3abc"):
            event = {"summary": title, "start": "2027-01-04", "end": "2027-01-04"}
            self.assertEqual(_extract_cycle_days_from_events([event]), {}, title)
