import unittest

from db import TimetableDB
from tests.test_b2c2b_sync import _MockInter
from timetable_service import apply_template_to_user
from ui_setup import ElectivePickerView
from _ui_timetable_import import _json_error
from timetable_parser import parse_ai_json_timetable


class ReviewChoices(unittest.IsolatedAsyncioTestCase):
    async def test_unseen_choices_stay_pending(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        choices = {f"E{i}": [{"subject": "CHEM"}, {"subject": "ART"}] for i in range(1, 6)}
        t = {"elective_groups": choices, "grid": {"1": [
            {"period": i, "subject": f"E{i}"} for i in range(1, 6)]}}
        apply_template_to_user(db, "a", t)
        picker = ElectivePickerView(db, "a", t)
        self.assertTrue(picker.confirm_btn.disabled)
        await picker.confirm_btn.callback(_MockInter("a"))
        self.assertTrue(db.get_user("a")["raw_class_template"]["electives_pending"])
        picker.selected["E1"] = "ART"
        x = _MockInter("a")
        await picker.next_btn.callback(x)
        review = x.response.edits[-1]["embed"].description
        self.assertIn("E1 · ART", review)
        self.assertIn("E5 · CHEM", review)
        self.assertFalse(picker.confirm_btn.disabled)
        await picker.confirm_btn.callback(_MockInter("a"))
        self.assertEqual(db.get_user("a")["cycle_days"]["1"][0]["subject"], "ART")

    def test_calendar_and_duplicate_period_get_specific_recovery(self):
        cal = parse_ai_json_timetable('{"school_name":"A","holidays":[]}')
        dup = parse_ai_json_timetable('{"grid":{"1":[{"period":2,"subject":"A"},{"period":2,"subject":"B"}]}}')
        self.assertIn("Paste Cal JSON", _json_error(cal, "en"))
        self.assertNotIn("貼課表 JSON", _json_error(cal, "zh-Hant"))
        self.assertIn("Day 1, period 2", _json_error(dup, "en"))
