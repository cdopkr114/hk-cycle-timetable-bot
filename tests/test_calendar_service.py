"""Calendar transactions can be tested without initializing a Discord view."""

import unittest
from unittest.mock import patch

from calendar_service import bind_local_calendar, publish_snapshot
from db import TimetableDB
from profile_guard import StaleProfileError, timetable_revision


class CalendarServiceTests(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.user = self.db.upsert_user("42", class_name="1A")
        self.revision = timetable_revision(self.user)

    def test_replaced_profile_rejects_an_old_calendar_form_before_creating_a_school(self):
        self.db.upsert_user("42", class_name="2A")
        with patch.object(self.db, "upsert_school", wraps=self.db.upsert_school) as write:
            with self.assertRaises(StaleProfileError):
                bind_local_calendar(self.db, "42", self.revision, name="Test", mode="weekly",
                                    cycle_length=5, holidays=[], use_hk_holidays=True)
        write.assert_not_called()
        self.assertEqual(self.db.get_user("42")["class_name"], "2A")

    def test_adoption_failure_rolls_back_publication(self):
        draft = dict(school_name="Example", academic_year="2026-27", cycle_length=6,
                     calendar_mode="snapshot", calendar_payload={"cycle_days": {"2026-09-01": 1}})
        with patch.object(self.db, "adopt_calendar_snapshot", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "could not be applied"):
                publish_snapshot(self.db, "42", self.revision, draft)
        self.assertEqual(self.db.count_calendar_snapshots(), 0)
        self.assertEqual(self.db.get_user("42"), self.user)
