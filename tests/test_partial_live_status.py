"""Partial bells allow live highlights only where the timing is known."""
import unittest

from schedule_engine import _build_payload_with_cal, compute_live_lesson_status
from tests.test_dispatch_and_maintenance import NOW


class PartialLiveStatusTests(unittest.TestCase):
    def status(self, times, hour, minute):
        lessons = [{"period": i, "subject": f"CODE{i}", "time": t}
                   for i, t in enumerate(times, 1)]
        return compute_live_lesson_status(lessons, NOW.date().isoformat(),
                                          NOW.replace(hour=hour, minute=minute))

    def test_unknown_last_period_does_not_count_as_finished(self):
        self.assertIsNone(self.status(["08:00-08:45", ""], 10, 0))

    def test_partial_day_card_avoids_claiming_classes_finished_or_in_session(self):
        config = {"school": {"calendar_mode": "weekly"}, "language": "en",
                  "cycle_days": {"1": [{"period": 1, "subject": "ENG", "time": "08:00-08:45"},
                                       {"period": 5, "subject": "PE"}]}}
        card = _build_payload_with_cal(config, {}, now_dt=NOW.replace(hour=10))
        self.assertEqual(card["relative_label"], "Today")
        self.assertIsNone(card["live_status"])

    def test_unknown_first_period_blocks_false_before_school_countdown(self):
        self.assertIsNone(self.status(["", "09:00-09:45"], 8, 10))

    def test_unknown_middle_lesson_is_not_skipped_in_next_lesson_banner(self):
        status = self.status(["08:00-08:45", "", "10:00-10:45"], 8, 30)
        self.assertEqual(status["active_period"], 1)
        self.assertIsNone(status["next_period"])
        self.assertNotIn("CODE3", status["banner"])

    def test_untimed_lesson_in_gap_blocks_next_lesson_countdown(self):
        self.assertIsNone(self.status(["08:00-08:45", "", "10:00-10:45"], 9, 0))

    def test_later_known_lessons_still_have_live_status(self):
        times = ["", "09:00-09:45", "10:00-10:45"]
        self.assertEqual(self.status(times, 9, 30)["next_period"], 3)
        self.assertEqual(self.status(times, 9, 50)["state"], "upcoming")
        self.assertEqual(self.status(times, 11, 0)["state"], "finished")
