"""Regression cases for continuation headers, period labels and lesson metadata."""
import unittest

from tests.test_pdf_integrity import ruled_pdf, sheet
from timetable_parser import _parse_lesson_cell, parse_timetable_pdf, parse_timetable_tables


class PdfSlotIntegrityTests(unittest.TestCase):
    def test_short_final_week_b_panel_keeps_merged_header(self):
        main = sheet(range(1, 6), ("P1", "P2"))
        main[0][1:] = ["Mon", "Tue", "Wed", "Thu", "Fri"]
        for count in (1, 2):
            with self.subTest(count=count):
                tail = [row[:count+1] for row in [
                    ["Period", "Week B", ""], ["", "Mon", "Tue"],
                    ["P1", "ICT", "PE"], ["P2", "CHEM", "BIO"],
                ]]
                parsed = parse_timetable_pdf(ruled_pdf(main, tail))
                self.assertTrue(parsed["ok"], parsed["error"])
                template = parsed["template"]
                self.assertEqual(template["cycle_length"], 5 + count)
                self.assertEqual(template["grid"]["6"][0]["subject"], "ICT")
                self.assertEqual(template["grid"][str(5 + count)][1]["subject"], ["CHEM", "BIO"][count-1])

    def test_chinese_period_numbers_have_a_separate_limit_from_day_numbers(self):
        page = sheet(range(1, 4), ("第一節", "第十四節", "第十五節", "第十六节"))
        result = parse_timetable_tables([page], strict_periods=True)
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual([x["period"] for x in result["template"]["grid"]["1"]], [1, 14, 15, 16])

    def test_out_of_range_chinese_period_does_not_match_a_valid_prefix(self):
        for label in ("第十七節", "第二十節", "第十五至十七節", "第十六至十五節"):
            with self.subTest(label=label):
                page = sheet(range(1, 4), ("P1", label))
                result = parse_timetable_tables([page], strict_periods=True)
                self.assertFalse(result["ok"])
                self.assertFalse(result["template"])

    def test_chinese_double_period_advances_the_next_unnumbered_lesson(self):
        # A double period is one combined lesson, just like P13-14.
        page = sheet(range(1, 4), ("P1", "第十三至十四節 13:00-14:30", "14:35-15:20"))
        result = parse_timetable_tables([page], strict_periods=True)
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual([x["period"] for x in result["template"]["grid"]["1"]], [1, 13, 15])

    def test_mixed_slash_pairs_do_not_merge_teacher_and_room(self):
        for cell, teacher, room in [
            ("CHEM (T02 / C.LAB)", "T02", "C.LAB"),
            ("CHEM\nT02 / R301", "T02", "R301"),
            ("CHEM\nR301/T02", "T02", "R301"),
            ("CHEM\nT02/T09 / R301/R501", "T02/T09", "R301/R501"),
            ("CHEM\nT02/T09\nR301/R501", "T02/T09", "R301/R501"),
        ]:
            with self.subTest(cell=cell):
                parsed = _parse_lesson_cell(cell, elective_group_keys=set())
                self.assertEqual((parsed["teacher"], parsed["room"]), (teacher, room))
