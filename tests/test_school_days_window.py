"""Count expensive operations instead of setting timing thresholds on shared CI runners."""
from datetime import date, datetime, timedelta
from unittest import TestCase
from unittest.mock import patch

import school_days
from schedule_engine import _build_payload_with_cal, get_day_info, get_tz, find_next_school_day


class SchoolDayWindowTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 9, 7, 21, tzinfo=get_tz())
        self.cfg = {"school": {"calendar_mode": "offline", "cycle_length": 6},
                    "offline_config": {"use_hk_holidays": False, "anchor_date": "2026-09-01", "anchor_day": 1}}
        self.cal = {"cycle_days": {"2026-09-12": 6}, "event_ranges": [
            {"start": "2026-09-03", "end": "2026-09-04", "summary": "Closed", "tags": ["holiday"]},
            {"start": "2026-09-08", "end": "2026-09-12", "summary": "Half", "tags": ["compressed"]},
        ]}

    def test_long_closure_compiles_once_and_does_not_cache_between_requests(self):
        self.cfg["offline_config"]["holidays"] = [{"start": "2026-09-01", "end": "2026-12-01"}]
        with patch("school_days._compile_calendar", wraps=school_days._compile_calendar) as compile_calendar:
            self.assertTrue(find_next_school_day(self.cfg, self.now, self.cal)["not_found"])
            compile_calendar.assert_called_once()
            self.cfg["offline_config"]["holidays"] = []
            self.assertFalse(find_next_school_day(self.cfg, self.now, self.cal)["not_found"])
            self.assertEqual(compile_calendar.call_count, 2)

    def test_week_matches_independent_days_across_modes_and_calibration(self):
        for mode in ("offline", "weekly", "snapshot", "hybrid", "odd_even", "ics"):
            self.cfg["school"]["calendar_mode"] = mode
            for calibration in (None, {"suspended_dates": ["2026-09-08"], "anchor_date": "2026-09-10", "anchor_day": 4}):
                self.cfg["calibration"] = calibration
                for shift in range(7):
                    first = self.now.date() + timedelta(days=shift)
                    expected = [get_day_info(self.cfg, first + timedelta(days=i), self.cal) for i in range(7)]
                    week = _build_payload_with_cal(self.cfg, self.cal, custom="week:" + first.isoformat(), now_dt=self.now)
                    self.assertEqual(week["days"], expected, (mode, calibration, shift))

    def test_every_cycle_length_and_weekday_mask_respects_closed_intervals(self):
        start = date(2026, 9, 1)
        for length in range(2, 15):
            self.cfg["school"]["cycle_length"] = length
            for mask in ([0, 1, 2, 3, 4], [1, 3, 5], list(range(7))):
                self.cfg["offline_config"]["school_weekdays"] = mask
                day = 1
                for i in range(40):
                    d = start + timedelta(days=i)
                    open_day = d.weekday() in mask and i not in (2, 3)
                    info = get_day_info(self.cfg, d, self.cal)
                    self.assertEqual(info["cycle_day"], day if open_day else None)
                    if open_day:
                        day = day % length + 1
