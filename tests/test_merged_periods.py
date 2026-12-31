"""Exercise physical merged cells through pdfplumber, import and live status."""
from datetime import datetime
import unittest
from zoneinfo import ZoneInfo

from db import TimetableDB
from schedule_engine import build_user_schedule_payload
from tests.test_timetable_parser import _build_single_page_pdf
from timetable_parser import parse_timetable_pdf
from timetable_service import apply_template_to_user


def timetable(landscape=False, merged=True):
    """Day 1 has one tall PE cell. Day 2 has PE followed by a real empty period."""
    times = ("08:15-08:55", "08:55-09:35", "09:55-10:35", "10:35-11:15",
             "11:30-12:10", "13:25-14:05", "14:05-14:45")
    courses = ("ENG", "CHIN", "ICT", "HIST", "BIO", "CHEM", "MATH")
    ops = []

    def point(day, period):
        x, y = (period, day) if landscape else (day, period)
        return 24 + 68*x, 780 - 40*y

    def rule(d1, p1, d2, p2):
        x, y = point(d1,p1)
        u, v = point(d2,p2)
        ops.append(f"{x} {y} m {u} {v} l S")

    for d in range(8):
        rule(d, 0, d, 8)
    for p in range(9):
        if p == 4 and merged:
            rule(0, p, 1, p)
            rule(2, p, 7, p)
        else:
            rule(0, p, 7, p)
    for p in range(8):
        for d in range(7):
            if d == 0:
                value = "Period" if not p else f"P{p} {times[p-1]}"
            elif p == 0:
                value = f"Day {d}"
            elif d in (1, 2) and p in (3, 4):
                value = "PE" if p == 3 else ""
            else:
                value = courses[(p+d-2) % 7]
            x,y = point(d,p)
            ops.append(f"BT /F1 8 Tf {x+5} {y-23} Td ({value}) Tj ET")
    return _build_single_page_pdf(ops)


class MergedPeriodTests(unittest.TestCase):
    def test_both_orientations_keep_second_pe_lesson_and_its_own_time(self):
        for landscape in (False, True):
            with self.subTest(landscape=landscape):
                result = parse_timetable_pdf(timetable(landscape))
                self.assertTrue(result["ok"], result["error"])
                grid = result["template"]["grid"]
                self.assertEqual([(x["period"],x["time"]) for x in grid["1"] if x["subject"] == "PE"],
                                 [(3, "09:55-10:35"), (4, "10:35-11:15")])
                self.assertEqual([x["period"] for x in grid["2"]], [1,2,3,5,6,7])
                db = TimetableDB(":memory:")
                self.addCleanup(db.close)
                db.upsert_school(school_key="s", calendar_mode="offline", cycle_length=6,
                                 offline_config={"anchor_date":"2026-12-07","anchor_day":1})
                apply_template_to_user(db, "42", result["template"], school_key="s")
                now = datetime(2026,12,7,10,50,tzinfo=ZoneInfo("Asia/Hong_Kong"))
                card, _ = build_user_schedule_payload(db, "42", mode="today", now_dt=now)
                self.assertEqual(card["live_status"]["active_period"], 4)
                self.assertEqual(card["live_status"]["remaining_min"], 25)

    def test_empty_bordered_cell_never_inherits_a_lesson(self):
        for landscape in (False, True):
            result = parse_timetable_pdf(timetable(landscape, merged=False))
            self.assertTrue(result["ok"], result["error"])
            self.assertNotIn(4, [x["period"] for x in result["template"]["grid"]["1"]])
