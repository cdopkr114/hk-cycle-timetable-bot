"""Calendar reproductions. Run with python -m unittest tests.test_hktt_calendar -v."""

import json
import unittest

from calendar_parser import validate_calendar_json_with_weekday_crosscheck
from calendar_service import publish_snapshot, save_calendar_ranges
from db import TimetableDB
from profile_guard import editor_context, timetable_revision
from schedule_engine import build_user_schedule_payload


def validate(mode, **fields):
    return validate_calendar_json_with_weekday_crosscheck(json.dumps({
        "school_name": "Example School", "academic_year": "2026-27", "calendar_mode": mode,
        "weekday_checks": [{"date": "2026-09-07", "weekday": "Mon"}], **fields,
    }))


class CalendarReview(unittest.TestCase):
    def test_saving_unchanged_dates_preserves_imported_special_events(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        events = [
            {"date": "2026-09-07", "label": "School Holiday"},
            {"date": "2026-09-08", "label": "Compressed Timetable"},
            {"date": "2026-09-09", "label": "First Term Exam"},
            {"date": "2026-09-10", "label": "Music Day"},
        ]
        result = validate("weekly", special_events=events)
        self.assertTrue(result["ok"], result["error"])
        publish_snapshot(db, "student", timetable_revision(None), result["draft"])
        user = db.upsert_user("student", cycle_days={
            str(i): [{"period": 1, "subject": "ENG"}] for i in range(1, 6)
        })

        def read_week():
            payload, _ = build_user_schedule_payload(db, "student", custom="week:2026-09-07")
            return [(d["cycle_day"], d["is_compressed"], d["events"]) for d in payload["days"][:4]]

        before = read_week()
        self.assertEqual([row[0] for row in before], [None, 2, None, 4])
        self.assertTrue(before[1][1])
        cfg = db.get_school(user["school_key"])["offline_config"]
        self.assertTrue(save_calendar_ranges(db, "student", (editor_context(user), cfg),
                                             cfg["holidays"], cfg["exams"], cfg["compressed"]))
        self.assertEqual(read_week(), before)

    def test_two_week_parities_on_the_same_week_need_a_diagnostic(self):
        result = validate("odd_even", cycle_days={"2026-09-07": "A Mon", "2026-09-08": "B Tue"})
        self.assertFalse(result["ok"])
        self.assertIn("Week A", result["error"])

    def test_tuesday_cannot_silently_change_mondays_explicit_week_anchor(self):
        result = validate("odd_even", anchor_date="2026-09-07", anchor_week="A",
                          cycle_days={"2026-09-08": "B Tue"})
        self.assertFalse(result["ok"])
        self.assertIn("Week B", result["error"])

    def test_adjacent_weeks_can_have_different_parity(self):
        result = validate("odd_even", anchor_date="2026-09-07", anchor_week="A",
                          cycle_days={"2026-09-15": "B Tue"})
        self.assertTrue(result["ok"], result["error"])

    def test_manual_removal_preserves_an_independent_event_even_if_it_matches(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        event = {"date": "2026-09-07", "label": "School Holiday"}
        result = validate("weekly", special_events=[event], holidays=[event, {
            "date": "2026-09-08", "label": "School Holiday",
        }])
        self.assertTrue(result["ok"], result["error"])
        publish_snapshot(db, "student", timetable_revision(None), result["draft"])
        for keep in (1, 0):
            user = db.get_user("student")
            cfg = db.get_school(user["school_key"])["offline_config"]
            self.assertTrue(save_calendar_ranges(db, "student", (editor_context(user), cfg),
                                                 cfg["holidays"][:keep], [], []))
            week, _ = build_user_schedule_payload(db, "student", custom="week:2026-09-07")
            self.assertTrue(week["days"][0]["is_holiday"])
            self.assertFalse(week["days"][1]["is_holiday"])
