"""Round 6 Ultra audit regression tests: Batch 3 (timetable_parser H2-19..33)."""

from __future__ import annotations

import json
import unittest

from timetable_parser import (
    _parse_lesson_cell,
    _strip_code_fences,
    match_elective_choices,
    parse_ai_json_timetable,
    parse_period_and_time,
    parse_timetable_tables,
)


class Round6UltraParserTests(unittest.TestCase):
    def test_h2_19_transposed_short_continuation_page_preserved(self) -> None:
        # Page 1: landscape transposed Days 1..3; Page 2: landscape transposed Days 4..5
        p1 = [
            ["Day", "P1 08:30-09:15", "P2 09:30-10:15", "P3 10:20-11:05"],
            ["Day 1", "CHIN", "ENG", "MATH"],
            ["Day 2", "ENG", "MATH", "CS"],
            ["Day 3", "MATH", "CHIN", "ICT"],
        ]
        p2 = [
            ["Day", "P1 08:30-09:15", "P2 09:30-10:15", "P3 10:20-11:05"],
            ["Day 4", "CHEM", "CHIS", "ENG"],
            ["Day 5", "PE", "PE", "CHIN"],
        ]
        res = parse_timetable_tables([p1, p2])
        self.assertTrue(res["ok"], res.get("error"))
        self.assertEqual(sorted(res["template"]["grid"].keys(), key=int), ["1", "2", "3", "4", "5"])

    def test_h2_20_merged_week_b_before_week_a_header_respected(self) -> None:
        tbl = [
            ["Period", "Week B", None, None, None, None, "Week A", None, None, None, None],
            ["", "Mon", "Tue", "Wed", "Thu", "Fri", "Mon", "Tue", "Wed", "Thu", "Fri"],
            ["P1 08:30-09:15", "CHEM", "BIO", "PHY", "ICT", "PE", "CHIN", "ENG", "MATH", "CS", "CHIS"],
            ["P2 09:30-10:15", "CHEM", "BIO", "PHY", "ICT", "PE", "CHIN", "ENG", "MATH", "CS", "CHIS"],
        ]
        res = parse_timetable_tables([tbl])
        self.assertTrue(res["ok"], res.get("error"))
        grid = res["template"]["grid"]
        self.assertEqual(grid["6"][0]["subject"], "CHEM")  # Week B Mon -> 6
        self.assertEqual(grid["1"][0]["subject"], "CHIN")  # Week A Mon -> 1

    def test_h2_21_22_23_double_period_invalid_period_and_colon_prefix(self) -> None:
        self.assertEqual(parse_period_and_time("P3:09:30-10:15"), (3, "09:30-10:15"))
        self.assertEqual(parse_period_and_time("1:08:30-09:15"), (1, "08:30-09:15"))

        # P3-4 double period should advance next unnumbered period to P5 (not P4)
        tbl = [
            ["Period", "Day 1", "Day 2", "Day 3"],
            ["P1 08:30-09:15", "CHIN", "ENG", "MATH"],
            ["P2 09:30-10:15", "ENG", "MATH", "CHIN"],
            ["P3-4 10:20-11:50", "CHEM", "PHY", "BIO"],
            ["12:00-12:45", "ICT", "CS", "CHIS"],
        ]
        res = parse_timetable_tables([tbl])
        self.assertTrue(res["ok"], res.get("error"))
        periods_d1 = [item["period"] for item in res["template"]["grid"]["1"]]
        self.assertEqual(periods_d1, [1, 2, 3, 5])

        # Invalid explicit period P17 rejected in strict mode
        tbl_bad = [
            ["Period", "Day 1", "Day 2", "Day 3"],
            ["P1 08:30-09:15", "CHIN", "ENG", "MATH"],
            ["P2 09:30-10:15", "ENG", "MATH", "CHIN"],
            ["P17 13:15-14:00", "ICT", "CS", "CHIS"],
        ]
        res_bad = parse_timetable_tables([tbl_bad], strict_periods=True)
        self.assertFalse(res_bad["ok"])

    def test_h2_24_25_single_row_legend_and_bracket_legend_not_split(self) -> None:
        main_tbl = [
            ["Period", "Day 1", "Day 2", "Day 3"],
            ["P1 08:30-09:15", "Elective 1", "ENG", "MATH"],
            ["P2 09:30-10:15", "CHIN", "Elective 1", "MATH"],
        ]
        single_row_legend = [["Elective 1: CHEM (T01 / C.LAB), PHY (T02 / P.LAB)"]]
        res = parse_timetable_tables([main_tbl, single_row_legend])
        self.assertTrue(res["ok"], res.get("error"))
        self.assertIn("Elective 1", res["template"]["elective_groups"])
        subjs = [o["subject"] for o in res["template"]["elective_groups"]["Elective 1"]]
        self.assertEqual(subjs, ["CHEM", "PHY"])

        bracket_legend = [
            ["Elective 1", "Elective 2"],
            ["CHEM [T05 / C.LAB]", "ICT [T03 / R402]"],
        ]
        res2 = parse_timetable_tables([main_tbl, bracket_legend])
        self.assertTrue(res2["ok"], res2.get("error"))
        self.assertEqual(res2["template"]["elective_groups"]["Elective 1"][0]["subject"], "CHEM")

    def test_h2_26_27_normal_subject_room_shorthand_and_spaced_slash_pairs(self) -> None:
        cell = _parse_lesson_cell("CHEM: R302", elective_group_keys=set())
        self.assertIsNotNone(cell)
        self.assertEqual(cell["subject"], "CHEM")
        self.assertEqual(cell["room"], "R302")

        split1 = _parse_lesson_cell("CHEM\nT02 / T09\nR301 / R501", elective_group_keys=set())
        self.assertEqual(split1["teacher"], "T02/T09")
        self.assertEqual(split1["room"], "R301/R501")

        split2 = _parse_lesson_cell("ENG\nR301 / R501\nT02 / T09", elective_group_keys=set())
        self.assertEqual(split2["teacher"], "T02/T09")
        self.assertEqual(split2["room"], "R301/R501")

    def test_h2_28_elective_match_never_switches_to_different_subject_option_id(self) -> None:
        old_user = {
            "raw_class_template": {
                "elective_groups": {
                    "Elective 1": [
                        {"option_id": "CHEM#1", "subject": "CHEM#1", "teacher": "T1", "room": "L1"},
                    ]
                },
                "selected_electives": {"Elective 1": "CHEM#1"},
            }
        }
        new_groups = {
            "Elective 1": [
                {"subject": "CHEM", "teacher": "T2", "room": "L2"},
                {"subject": "CHEM", "teacher": "T3", "room": "L3"},
                {"subject": "CHEM#1", "teacher": "T9", "room": "L9"},
            ]
        }
        chosen = match_elective_choices(new_groups, old_user)
        # Should pick the unique matching subject 'CHEM#1' (option_id may be CHEM#1 or CHEM#1#1), NOT plain CHEM
        self.assertIn("CHEM#1", chosen["Elective 1"])

    def test_h2_29_30_31_32_33_bell_conflicts_partial_bell_json_keys_and_fences(self) -> None:
        # H2-29: cross-day conflicting period times drop global override so each day keeps its own time
        j29 = {
            "class_name": "4A",
            "grid": {
                "1": [{"period": 1, "subject": "CHIN", "time": "08:00-08:45"}, {"period": 2, "subject": "ENG", "time": "09:00-09:45"}],
                "2": [{"period": 1, "subject": "MATH", "time": "09:00-09:45"}, {"period": 2, "subject": "CS", "time": "10:00-10:45"}],
            },
        }
        r29 = parse_ai_json_timetable(json.dumps(j29))
        self.assertTrue(r29["ok"])
        self.assertFalse(r29["template"]["bell_from_source"])

        # H2-30: partial bell (only P1 timed out of 5 periods) does NOT set dismissal_hm to 08:45
        j30 = {
            "class_name": "4A",
            "grid": {
                "1": [
                    {"period": 1, "subject": "CHIN", "time": "08:00-08:45"},
                    {"period": 2, "subject": "ENG"},
                    {"period": 3, "subject": "MATH"},
                    {"period": 4, "subject": "ICT"},
                    {"period": 5, "subject": "CHEM"},
                ],
            },
        }
        r30 = parse_ai_json_timetable(json.dumps(j30))
        self.assertTrue(r30["ok"])
        self.assertFalse(r30["template"]["bell_from_source"])
        self.assertNotEqual(r30["template"]["bell_schedule"]["regular"]["dismissal_hm"], [8, 45])

        # H2-31: duplicate normalized period keys (1 vs P1) and overlapping times rejected in strict mode
        j31_dup = {
            "class_name": "4A",
            "bell": {"1": "08:00-08:45", "P1": "08:30-09:15"},
            "grid": {"1": [{"period": 1, "subject": "CHIN"}]},
        }
        self.assertFalse(parse_ai_json_timetable(json.dumps(j31_dup), strict_periods=True)["ok"])

        j31_ov = {
            "class_name": "4A",
            "bell": {"1": "08:00-08:45", "2": "08:30-09:15"},
            "grid": {"1": [{"period": 1, "subject": "CHIN"}]},
        }
        self.assertFalse(parse_ai_json_timetable(json.dumps(j31_ov), strict_periods=True)["ok"])

        # H2-32: strict JSON day keys reject partial range/activity strings
        for bad_k in ("Day 1-3", "Day 1/Day 2", "Sports Day 2"):
            j32 = {"class_name": "4A", "grid": {bad_k: [{"period": 1, "subject": "CHIN"}]}}
            self.assertFalse(parse_ai_json_timetable(json.dumps(j32))["ok"], f"Should reject {bad_k}")

        # H2-33: code fence inside a valid JSON note does NOT hijack outer JSON document
        j33 = {
            "class_name": "4A",
            "grid": {"1": [{"period": 1, "subject": "ICT", "note": "Example:\n```json\n{}\n```"}]},
        }
        raw33 = json.dumps(j33)
        self.assertEqual(_strip_code_fences(raw33), raw33)
        self.assertTrue(parse_ai_json_timetable(raw33)["ok"])


if __name__ == "__main__":
    unittest.main()
