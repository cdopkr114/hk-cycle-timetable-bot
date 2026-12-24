"""Validation and round trips for manually edited, AI-generated and exported files."""

import json
import unittest

from calendar_parser import _sanitize_cal_source_url, validate_calendar_json_with_weekday_crosscheck
from class_sync_service import export_class_pack_json, import_class_pack_json, strip_personal_template_fields
from db import TimetableDB
from timetable_parser import normalize_time_range, parse_ai_json_timetable, parse_bell_periods_text

GRID = {"1": [{"period": 1, "subject": "MATH"}]}
CAL = {"school_name": "Example", "academic_year": "2026-27", "holidays": ["2026-09-10"]}


class ImportValidationTests(unittest.TestCase):
    def test_bad_values_are_rejected_before_render_or_storage(self):
        for parse, seed in (
            (parse_ai_json_timetable, {"grid": GRID}),
            (validate_calendar_json_with_weekday_crosscheck, CAL),
        ):
            for malformed in ("NaN", "-Infinity", "1e9999", r'"\ud800"', "9"*5000, "["*1400 + "]"*1400):
                with self.subTest(parse=parse.__name__, value=malformed[:10]):
                    raw = json.dumps(seed)[:-1] + ', "extra":' + malformed + '}'
                    self.assertFalse(parse(raw)["ok"])

    def test_duplicate_json_keys_and_duplicate_periods_never_drop_lessons(self):
        raw = '{"grid":{"1":[{"subject":"ENG"}],"1":[{"subject":"MATH"}]}}'
        self.assertFalse(parse_ai_json_timetable(raw)["ok"])
        legacy = '{"cycle_days":{"1":[{"period":1,"subject":"ENG"},{"period":1,"subject":"MATH"}]}}'
        self.assertTrue(parse_ai_json_timetable(legacy)["warnings"])
        self.assertFalse(parse_ai_json_timetable(legacy, strict_periods=True)["ok"])
        self.assertFalse(parse_ai_json_timetable(
            '{"grid":{"1":[{"period":"P2","subject":"MATH"},{"period":2,"subject":"ENG"}]}}'
        )["ok"])
        raw = json.dumps(CAL)[:-1] + ',"cycle_days":{"2026-09-11":1,"2026-09-11":3}}'
        self.assertFalse(validate_calendar_json_with_weekday_crosscheck(raw)["ok"])

    def test_extremely_long_numbers_inside_strings_do_not_raise(self):
        digits = "9" * 5000
        for grid in ({digits: GRID["1"]}, {"1": [{"subject": "ENG", "period": digits}]}):
            self.assertFalse(parse_ai_json_timetable(json.dumps({"grid": grid}))["ok"])

    def test_malformed_compressed_periods_cannot_reach_renderer(self):
        for periods in (["bad"], "08:00", {"1": "garbage"}):
            raw = {"grid": GRID, "bell_schedule": {
                "regular": {"periods": {"1": "08:00-08:45"}, "morning_label": [1], "dismissal_hm": [25, 99]},
                "compressed": {"periods": periods, "sections": [{"periods": 3}]},
            }}
            result = parse_ai_json_timetable(json.dumps(raw))
            self.assertTrue(result["ok"])
            bell = result["template"]["bell_schedule"]
            self.assertEqual(bell["compressed"], {})
            self.assertIsInstance(bell["regular"]["morning_label"], str)
            self.assertEqual(bell["regular"]["dismissal_hm"], [8, 45])

    def test_invalid_source_ports_are_never_published(self):
        for url in ("https://example.org:abc/cal", "https://example.org:65536/calendar"):
            self.assertEqual(_sanitize_cal_source_url(url), "")
        self.assertEqual(_sanitize_cal_source_url("https://example.org/calendar"), "https://example.org/calendar")

    def test_bell_prefix_and_nonsequential_periods(self):
        periods = parse_bell_periods_text("P3:09:30-10:00\nP1:08:00-08:30\n10:05-11:00")
        self.assertEqual(periods, {"3": "09:30-10:00", "1": "08:00-08:30", "4": "10:05-11:00"})
        with self.assertRaises(ValueError):
            parse_bell_periods_text("P1 08:00-08:45\nP1 09:00-09:45")
        with self.assertRaises(ValueError):
            parse_bell_periods_text("08:00-08:45\n08:40-09:20")

    def test_time_range_boundaries(self):
        self.assertEqual(normalize_time_range("12:10 - 1:00 am"), "00:10-01:00")
        self.assertEqual(normalize_time_range("12:10 - 1:00 pm"), "12:10-13:00")
        self.assertEqual(normalize_time_range("11:30 am - 12:20 pm"), "11:30-12:20")
        self.assertEqual(normalize_time_range("07:15-08:000"), "")

    def test_shared_template_excludes_profile_fields_even_from_legacy_rows(self):
        raw = {"grid": GRID, "cycle_length": 5, "school": {"student": "personal"},
               "discord_user_id": "personal", "personal_notes": "personal"}
        self.assertNotIn("personal", json.dumps(strip_personal_template_fields({"raw_class_template": raw})))

    def test_class_pack_preserves_static_weekly_events_and_excludes_private_data(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        db.upsert_school(school_key="s", name="Example", short_name="EX", calendar_mode="weekly", cycle_length=5)
        events = [{"start": "2026-09-10", "end": "2026-09-10", "summary": "Camp", "tags": []}]
        db.update_school_cache("s", cycle_days={}, event_ranges=events, synced_at_ts=1, synced_at_local="static")
        cls = db.create_managed_class("a", school_key="s", school_name="Example", class_name="4A", homeroom="R1",
                                      template={"grid": GRID, "cycle_length": 5, "student": {"name": "personal"}})
        exported = export_class_pack_json(db, cls["class_id"], "a")
        self.assertNotIn("personal", exported)
        imported = import_class_pack_json(db, "b", exported)
        self.assertEqual(events, db.get_school(imported["school_key"])["cache_events"])
