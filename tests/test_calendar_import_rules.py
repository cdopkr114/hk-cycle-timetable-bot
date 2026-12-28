"""Public calendar-import results, including the order of preview diagnostics."""

import json
import unittest

from calendar_parser import validate_calendar_json_with_weekday_crosscheck


def validate(**fields):
    return validate_calendar_json_with_weekday_crosscheck(json.dumps({
        "school_name": "Example School", "academic_year": "2026-27", **fields,
    }))


class CalendarImportRules(unittest.TestCase):
    def test_inferred_length_is_used_for_anchor_but_explicit_limit_wins(self):
        fields = dict(cycle_days={"2026-09-02": "Day XIV"}, anchor_date="2026/9/2")
        result = validate(**fields)
        self.assertTrue(result["ok"], result["error"])
        draft = result["draft"]
        self.assertEqual(draft["cycle_length"], 14)
        self.assertEqual(draft["calendar_payload"]["offline_config"]["anchor_day"], 14)
        limited = validate(**fields, cycle_length=7)
        self.assertFalse(limited["ok"])
        self.assertIn("1–7", limited["error"])

    def test_odd_even_uses_first_date_and_counts_unique_weekdays(self):
        result = validate(
            calendar_mode="odd_even",
            cycle_days={"2026-09-09": "A Wed", "2026/9/1": {"day": "B2", "week": "B", "weekday": "Tue"}},
            weekday_checks=[{"date": "2026-09-01", "weekday": "周二"}],
        )
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual(result["checked_weekdays"], 2)
        payload = result["draft"]["calendar_payload"]
        self.assertEqual(payload["cycle_days"], {"2026-09-01": 7, "2026-09-09": 3})
        config = payload["offline_config"]
        self.assertEqual((config["anchor_date"], config["anchor_week"]), ("2026-09-01", "B"))

    def test_range_cycle_and_manual_checks_keep_all_mismatches_but_preview_only_five(self):
        result = validate(
            holidays=[{"date": "2026-09-01", "weekday": "Thu"}],
            cycle_days={"2026-09-02": {"day": 3, "weekday": "Tue"}},
            weekday_checks=[{"date": "2026-09-03", "weekday": "Tue"} for _ in range(4)],
        )
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["mismatches"]), 6)
        self.assertIn("holidays[0]", result["mismatches"][0])
        self.assertIn("cycle_days[2026-09-02]", result["mismatches"][1])
        self.assertIn("weekday_checks[2]", result["error"])
        self.assertNotIn("weekday_checks[3]", result["error"])

    def test_overlapping_holidays_count_each_cycle_day_once_including_both_boundaries(self):
        result = validate(
            holidays=[{"start": "2026-09-02", "end": "2026-09-04"},
                      {"start": "2026-09-01", "end": "2026-09-02"}],
            cycle_days={f"2026-09-0{i}": i for i in range(1, 6)},
            events=[{"date": "2026-09-05", "label": "Open Day"}],
        )
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual(len(result["warnings"]), 2)
        self.assertIn("4 個循環日與假期重疊", result["warnings"][1])
        self.assertIn("2026-09-01", result["warnings"][1])
        self.assertEqual(result["draft"]["summary"]["events"], 1)

    def test_conflicting_date_aliases_precede_anchor_and_weekday_errors(self):
        result = validate(cycle_days={"2026/9/1": 1, "2026-09-01": 2}, anchor_day=3, weekday_checks="Tue")
        self.assertEqual(result, {
            "ok": False, "mismatches": [], "warnings": [],
            "error": "`cycle_days` 內 `2026-09-01` 出現衝突的重複定義（1 vs 2）。",
        })
