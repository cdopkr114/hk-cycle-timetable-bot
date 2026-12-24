"""Regression cases for recurring school events in iCalendar files."""

import os
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

from ics_utils import _classify_event_tags, _expand_rrule_dates, parse_ics_events


def parse(*entries, start="2026-09-01"):
    ics = "BEGIN:VCALENDAR\n" + "".join(f"BEGIN:VEVENT\n{e}\nEND:VEVENT\n" for e in entries) + "END:VCALENDAR"
    with patch.dict(os.environ, {"TIMEZONE": "Asia/Hong_Kong"}):
        return parse_ics_events(ics, min_date_iso=start)


class RecurrenceTests(unittest.TestCase):
    def test_daily_has_current_and_future_occurrences_after_400_day_lookback(self):
        today = datetime.now().date()
        start = (today - timedelta(days=600)).strftime("%Y%m%d")
        events = parse(f"DTSTART;VALUE=DATE:{start}\nRRULE:FREQ=DAILY\nSUMMARY:Assembly", start=None)
        self.assertIn((today + timedelta(days=7)).isoformat(), {e["start"] for e in events})

    def test_weekly_uses_source_weekday_before_converting_to_hong_kong(self):
        events = parse("DTSTART:20260907T180000Z\nRRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=3\n"
                       "EXDATE:20260914T180000Z\nSUMMARY:Evening Class")
        self.assertEqual([x["start"] for x in events], ["2026-09-08", "2026-09-22"])

    def test_weekly_preserves_wall_clock_across_daylight_saving_transition(self):
        events = parse("DTSTART;TZID=America/New_York:20261026T113000\n"
                       "RRULE:FREQ=WEEKLY;COUNT=3;BYDAY=MO\nSUMMARY:Session")
        self.assertEqual([x["start"] for x in events], ["2026-10-26", "2026-11-03", "2026-11-10"])

    def test_overlapping_multiday_occurrences_and_rdates(self):
        events = parse("DTSTART;VALUE=DATE:20260803\nRRULE:FREQ=WEEKLY;COUNT=5\nDURATION:P3D\nSUMMARY:Exam",
                       "DTSTART;VALUE=DATE:20260701\nRDATE;VALUE=DATE:20260830\nDURATION:P3D\nSUMMARY:Camp")
        self.assertEqual([(e["start"], e["end"]) for e in events],
                         [("2026-08-30", "2026-09-01"), ("2026-08-31", "2026-09-02")])

    def test_month_filters_set_positions_and_count(self):
        for rule, expected in (
            ("FREQ=DAILY;BYMONTH=10;BYMONTHDAY=1,-1;COUNT=2", ["2026-10-01", "2026-10-31"]),
            ("FREQ=WEEKLY;BYMONTH=10;BYDAY=TH;COUNT=2", ["2026-10-01", "2026-10-08"]),
            ("FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;COUNT=2", ["2026-09-30", "2026-10-30"]),
            ("FREQ=YEARLY;BYMONTHDAY=2;COUNT=3", ["2026-09-02", "2026-10-02", "2026-11-02"]),
        ):
            with self.subTest(rule=rule):
                occ = _expand_rrule_dates(date(2026, 9, 1), rule, date(2026, 9, 1), date(2027, 12, 31))
                self.assertEqual([d.isoformat() for d in occ], expected)

    def test_superseded_and_cancelled_versions_do_not_duplicate_events(self):
        master = "UID:activity\nSEQUENCE:1\nDTSTART:20260907\nSUMMARY:Exam"
        cancel = "UID:activity\nSEQUENCE:2\nSTATUS:CANCELLED"
        self.assertEqual(parse(cancel, master), [])
        changed = "UID:activity\nSEQUENCE:2\nDTSTART:20260908\nSUMMARY:Trip"
        self.assertEqual([e["summary"] for e in parse(changed, master)], ["Trip"])

    def test_date_boundaries_and_malformed_entries_do_not_break_good_events(self):
        self.assertEqual(parse("DTSTART:99991231T240000Z\nSUMMARY:Invalid", start="9999-12-31"), [])
        self.assertEqual(_expand_rrule_dates(date.min, "FREQ=WEEKLY;WKST=SU;COUNT=2", date.min,
                                             date(1, 1, 30)), [date.min, date(1, 1, 8)])
        self.assertEqual([e["summary"] for e in parse("DTSTART:20260907junk\nSUMMARY:Bad",
                                                      "DTSTART:20260907\nSUMMARY:Good")], ["Good"])

    def test_short_school_breaks_do_not_cancel_the_whole_school_day(self):
        for summary in ("Lunch Break", "Recess Break", "Afternoon Break"):
            self.assertNotIn("holiday", _classify_event_tags(summary))
        for summary in ("Summer Break", "Staff Development Day", "School Closed", "Classes Suspended"):
            self.assertIn("holiday", _classify_event_tags(summary))
