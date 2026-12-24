"""Offline regression fixtures for split and ambiguous school timetable PDFs."""
import unittest

from tests.test_timetable_parser import _build_single_page_pdf
from timetable_parser import parse_timetable_pdf, parse_timetable_tables


def ruled_pdf(*tables):
    """Build real ruled tables in memory with no student records or external files."""
    ops = []
    top = 780
    for table in tables:
        width = 90 * len(table[0])
        for i, row in enumerate(table):
            y = top - 28 * i
            ops.append(f"40 {y} m {40 + width} {y} l S")
            for j, value in enumerate(row):
                ops.append(f"BT /F1 9 Tf {45 + 90*j} {y - 18} Td ({value}) Tj ET")
        bottom = top - 28 * len(table)
        ops.append(f"40 {bottom} m {40 + width} {bottom} l S")
        for i in range(len(table[0]) + 1):
            x = 40 + 90 * i
            ops.append(f"{x} {top} m {x} {bottom} l S")
        top = bottom - 50
    return _build_single_page_pdf(ops)


def sheet(days, labels=("08:00-08:40", "08:40-09:20")):
    return [["Time", *(f"Day {d}" for d in days)]] + [
        [label, *(f"S{d}{p}" for d in days)] for p, label in enumerate(labels, 1)
    ]


class PDFIntegrityTests(unittest.TestCase):
    def template(self, *tables):
        result = parse_timetable_tables(list(tables))
        self.assertTrue(result["ok"], result["error"])
        return result["template"]

    def test_horizontal_split_restarts_numbering_and_keeps_short_last_page(self):
        for count in (1, 2, 3, 4):
            for times in (True, False):
                with self.subTest(count=count, times=times):
                    pages = [sheet(range(1, 5)), sheet(range(5, 5 + count))]
                    if not times:
                        pages = [[row[1:] for row in table] for table in pages]
                    tpl = self.template(*pages)
                    self.assertEqual(tpl["cycle_length"], 4 + count)
                    self.assertEqual([x["period"] for x in tpl["grid"]["5"]], [1, 2])
                    self.assertEqual(tpl["grid"]["5"][1]["subject"], "S52")
                    if times:
                        self.assertEqual(len(tpl["bell_schedule"]["regular"]["periods"]), 2)

    def test_vertical_continuation_does_not_restart_or_stitch_across_pages(self):
        top = sheet(range(1, 4))
        bottom = sheet(range(1, 4), ("09:30-10:10", "10:10-10:50"))
        bottom.insert(1, ["", "T99", "T99", "T99"])
        day = self.template(top, bottom)["grid"]["1"]
        self.assertEqual([x["period"] for x in day], [1, 2, 3, 4])
        self.assertEqual(day[1]["teacher"], "")

    def test_empty_trailing_day_does_not_shorten_cycle(self):
        rows = sheet(range(1, 5))
        for row in rows[1:]:
            row[-1] = None
        self.assertEqual(self.template(rows)["cycle_length"], 4)

    def test_repeated_timed_page_does_not_duplicate_lessons(self):
        page = sheet(range(1, 4))
        self.assertEqual(len(self.template(page, page)["grid"]["1"]), 2)

    def test_transposed_short_day_rows(self):
        rows = sheet(range(1, 5), ("P1", "P2"))
        self.assertEqual(self.template([list(r) for r in zip(*rows)])["cycle_length"], 4)

    def test_repeated_header_and_blank_time_slot_keep_period_positions(self):
        rows = sheet(range(1, 4), ("08:00-08:40", "08:40-09:20", "09:30-10:10"))
        rows[2][1:] = [None] * 3
        rows.insert(3, rows[0])
        day = self.template(rows)["grid"]["1"]
        self.assertEqual([x["period"] for x in day], [1, 3])

    def test_conflicting_day_columns_cannot_silently_overwrite(self):
        result = parse_timetable_tables([sheet((1, 2, 3, 3))])
        self.assertFalse(result["ok"])
        self.assertFalse(result["template"])

    def test_even_week_first_not_mislabeled_as_odd(self):
        rows = sheet(range(1, 7))
        rows[0][1:] = ["Even Mon", "Even Tue", "Even Wed", "Odd Mon", "Odd Tue", "Odd Wed"]
        grid = self.template(rows)["grid"]
        self.assertEqual(grid["6"][0]["subject"], "S11")
        self.assertEqual(grid["1"][0]["subject"], "S41")

    def test_duplicate_lesson_conflict_surfaces_warning_in_legacy_mode(self):
        rows = sheet(range(1, 4), ("P1", "P2", "P2", "P3", "P4", "P5"))
        result = parse_timetable_tables([rows])
        self.assertTrue(result["ok"])
        self.assertTrue(any("Day 1" in w and "P2" in w for w in result["warnings"]))
        self.assertNotEqual(result["confidence"], "high")

    def test_pdf_upload_rejects_conflicts_but_accepts_exact_duplicates(self):
        rows = sheet(range(1, 4), ("P1", "P2", "P2"))
        result = parse_timetable_tables([rows], strict_periods=True)
        self.assertFalse(result["ok"])
        self.assertIn("Day 1", result["error"])
        self.assertIn("P2", result["error"])
        rows[2] = rows[3]
        self.assertTrue(parse_timetable_tables([rows], strict_periods=True)["ok"])


    def test_real_pdf_extracts_split_tables_and_stops_before_conflicting_import(self):
        pdf = ruled_pdf(sheet(range(1, 5)), sheet((5, 6)))
        result = parse_timetable_pdf(pdf)
        self.assertTrue(result["ok"], result["error"])
        self.assertEqual(result["template"]["grid"]["6"][1]["subject"], "S62")
        self.assertEqual(result["template"]["grid"]["5"][0]["period"], 1)
        conflict = ruled_pdf(sheet(range(1, 5), ("P1", "P2", "P2")))
        rejected = parse_timetable_pdf(conflict)
        self.assertFalse(rejected["ok"])
        self.assertFalse(rejected["template"])
        self.assertIn("Day 1 P2", rejected["error"])
