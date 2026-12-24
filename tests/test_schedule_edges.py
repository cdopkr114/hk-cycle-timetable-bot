"""Calendar import through query regressions with synthetic school data."""

import asyncio
import json
import unittest
from datetime import date, datetime, timedelta

from calendar_parser import validate_calendar_json_with_weekday_crosscheck
from class_sync_service import export_class_pack_json, import_class_pack_json, publish_class_from_manager
from db import CooldownManager, TimetableDB
from schedule_engine import (
    build_user_schedule_payload,
    compute_offline_cycle_day,
    compute_odd_even_day,
    compute_weekly_day,
    expand_date_ranges,
    find_next_school_day,
    get_day_info,
    parse_date_ranges_text,
)
from tests.test_b2c2b_sync import _MockInter
from ui_class_admin import ClassCalibrationModal
from ui_setup import CalibrationModal


def calendar(**values):
    return validate_calendar_json_with_weekday_crosscheck(json.dumps({
        "school_name": "Test Academy", "academic_year": "2026-27", **values,
    }))


class CalendarBoundaries(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)

    def test_explicit_odd_even_dates_survive_adoption_and_pack(self):
        result = calendar(calendar_mode="odd_even", cycle_days={"2026-09-07": "A", "2026-09-14": "A"})
        self.assertTrue(result["ok"])
        draft = result["draft"]
        snap = self.db.create_calendar_snapshot(**{k: draft[k] for k in (
            "school_name", "academic_year", "calendar_payload", "calendar_mode", "cycle_length",
        )})
        self.db.adopt_calendar_snapshot("mgr", snap["snapshot_id"])
        self.db.upsert_user("mgr", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
        cls = publish_class_from_manager(self.db, "mgr")["class"]
        pack = export_class_pack_json(self.db, cls["class_id"], "mgr")
        import_class_pack_json(self.db, "new", pack)
        for uid in ("mgr", "new"):
            data, _ = build_user_schedule_payload(self.db, uid, custom="2026-09-14")
            self.assertEqual(data["info"]["cycle_day"], 1)

    def test_fixed_week_slot_matches_real_weekday_even_for_numeric_strings(self):
        for mode, value in (("weekly", 2), ("odd_even", "7"), ("odd_even", "Day 3")):
            with self.subTest(mode=mode, value=value):
                self.assertFalse(calendar(calendar_mode=mode, cycle_days={"2026-09-07": value})["ok"])
        self.assertFalse(calendar(calendar_mode="odd_even", cycle_days={"2026-09-06": 1})["ok"])
        self.assertTrue(calendar(calendar_mode="weekly", cycle_days={"2026-09-07": 1})["ok"])

    def test_explicit_days_honor_holiday_setting_without_anchor(self):
        result = calendar(cycle_days={"2026-10-01": 4}, use_hk_holidays=False)
        self.assertTrue(result["ok"])
        payload = result["draft"]["calendar_payload"]
        info = get_day_info({"school": {"calendar_mode": "snapshot"},
                             "offline_config": payload["offline_config"]}, "2026-10-01", payload)
        self.assertEqual(info["cycle_day"], 4)

    def test_full_valid_suspension_range_and_long_break_on_anchor(self):
        dates = parse_date_ranges_text("2026-07-01..2026-08-31", strict=True)
        self.assertEqual(len(expand_date_ranges(dates)), 62)
        cfg = {"anchor_date": "2026-07-01", "anchor_day": 4, "holidays": dates}
        self.assertEqual(compute_offline_cycle_day(date(2026, 9, 1), cfg)[0], 4)
        self.assertEqual(compute_offline_cycle_day(date(2026, 6, 30), cfg)[0], 3)

    def test_future_calibration_does_not_change_past_cycle_length(self):
        cfg = {"anchor_date": "2026-09-01", "anchor_day": 6, "cycle_length": 6}
        cal = {"anchor_date": "2026-09-04", "anchor_day": 6, "cycle_length": 7}
        self.assertEqual(compute_offline_cycle_day(date(2026, 9, 2), cfg, cal)[0], 1)
        self.assertEqual(compute_offline_cycle_day(date(2026, 9, 7), cfg, cal)[0], 7)

    def test_school_cycle_length_is_used_if_missing_in_offline_config(self):
        config = {"school": {"calendar_mode": "offline", "cycle_length": 7},
                  "offline_config": {"anchor_date": "2026-09-01", "anchor_day": 6}}
        self.assertEqual(get_day_info(config, "2026-09-02", {})["cycle_day"], 7)

    def test_term_start_end_and_ongoing_courses_with_old_anchors(self):
        cfg = {"anchor_date": "2025-01-06", "anchor_day": 1, "anchor_week": "A",
               "cycle_length": 5, "use_hk_holidays": False, "term_end": "2026-12-10"}
        for calc in (compute_offline_cycle_day, compute_odd_even_day, compute_weekly_day):
            self.assertIsNotNone(calc(date(2026, 12, 7), cfg)[0])
            self.assertIsNone(calc(date(2026, 12, 11), cfg)[0])
        cfg["term_start"] = "2026-12-09"
        self.assertIsNone(compute_weekly_day(date(2026, 12, 8), cfg)[0])

    def test_2025_holidays_do_not_advance_the_cycle(self):
        for day in ("2025-01-01", "2025-01-30", "2025-04-04", "2025-04-18",
                    "2025-04-21", "2025-05-01", "2025-05-05", "2025-07-01"):
            self.assertIsNone(compute_weekly_day(date.fromisoformat(day), {})[0], day)

    def test_maximum_date_lookahead_and_bad_cutoff_do_not_break_queries(self):
        info = find_next_school_day({}, datetime(9999, 12, 31, 23), {})
        self.assertTrue(info["not_found"])
        config = {"school": {"calendar_mode": "weekly"},
                  "bell_schedule": {"regular": {"dismissal_hm": [99, 99]}}}
        self.assertEqual(find_next_school_day(config, datetime(2026, 9, 1, 21), {})["delta_days"], 1)

    def test_directory_calibration_uses_real_timetable_length_and_short_classes_stay_short(self):
        async def interact():
            for src in ("ics_events", "web_calendar"):
                self.db.upsert_school(school_key=src, name="Directory", calendar_mode="offline",
                                      cycle_length=6, offline_config={"directory_source": src})
                self.db.upsert_user("me", school_key=src, cycle_days={"7": [{"period": 1, "subject": "ENG"}]})
                modal = CalibrationModal(self.db, "me")
                modal.actual_day._value = "Day 7"
                modal.anchor_date._value = "2026-09-01"
                await modal.on_submit(_MockInter("me"))
                self.assertEqual((self.db.get_user("me")["calibration"] or {}).get("cycle_length"), 7)
            self.db.upsert_school(school_key="four", name="Short Cycle", calendar_mode="offline", cycle_length=4)
            self.db.upsert_user("mgr", school_key="four", cycle_days={"4": [{"period": 1, "subject": "ENG"}]})
            cls = publish_class_from_manager(self.db, "mgr")["class"]
            modal = ClassCalibrationModal(self.db, CooldownManager(), "mgr", cls["class_id"])
            modal.actual_input._value = "Day 4"
            modal.anchor_date._value = "2026-09-01"
            await modal.on_submit(_MockInter("mgr"))
            self.assertEqual(self.db.get_user("mgr")["calibration"]["cycle_length"], 4)

        asyncio.run(interact())
