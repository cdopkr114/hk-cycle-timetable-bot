"""Revisions, range updates, exclusions and expansion limits on the same calendar."""

import unittest
from unittest.mock import patch

from ics_utils import parse_ics_events


def calendar(*entries):
    return "BEGIN:VCALENDAR\n" + "".join(
        f"BEGIN:VEVENT\nUID:class\n{entry}\nEND:VEVENT\n" for entry in entries
    ) + "END:VCALENDAR"


class SeriesUpdateTests(unittest.TestCase):
    def test_out_of_order_rules_and_one_off_exceptions(self):
        raw = calendar(
            "RECURRENCE-ID;RANGE=THISANDFUTURE:20260909\nSTATUS:CANCELLED",
            "DTSTART:20260901\nRRULE:FREQ=DAILY;COUNT=12\nDURATION:P2D\nSUMMARY:Original",
            "RECURRENCE-ID;RANGE=THISANDFUTURE:20260906\nDTSTART:20260908\nDURATION:P1D\nSUMMARY:Late",
            "RECURRENCE-ID:20260904\nSTATUS:CANCELLED",
            "RECURRENCE-ID;RANGE=THISANDFUTURE:20260903\nDTSTART:20260904\nSUMMARY:Moved",
        )
        events = parse_ics_events(raw, "2026-09-01")
        self.assertEqual([(e["start"][-2:], e["end"][-2:], e["summary"]) for e in events], [
            ("01", "02", "Original"), ("02", "03", "Original"),
            ("04", "05", "Moved"), ("06", "07", "Moved"),
            ("08", "08", "Late"), ("09", "09", "Late"), ("10", "10", "Late"),
        ])

    def test_only_newer_override_survives_master_cancellation(self):
        raw = calendar(
            "SEQUENCE:2\nSTATUS:CANCELLED",
            "SEQUENCE:2\nRECURRENCE-ID:20260901\nDTSTART:20260902\nSUMMARY:Old",
            "SEQUENCE:3\nRECURRENCE-ID:20260903\nDTSTART:20260904\nSUMMARY:New",
        )
        self.assertEqual(parse_ics_events(raw, "2026-09-01"), [
            {"start": "2026-09-04", "end": "2026-09-04", "summary": "New"},
        ])

    def test_bad_override_does_not_hide_valid_instance_or_change_warning_order(self):
        raw = calendar(
            "DTSTART:20260901\nRRULE:FREQ=HOURLY\nSUMMARY:Original",
            "RECURRENCE-ID:bad\nDTSTART:20260903\nSUMMARY:Broken",
            "RECURRENCE-ID:20260901\nDTSTART:invalid\nSUMMARY:Moved",
        )
        warnings = []
        events = parse_ics_events(raw, "2026-09-01", incomplete_rules=warnings)
        self.assertEqual([e["summary"] for e in events], ["Original"])
        self.assertEqual(len(warnings), 2)
        self.assertIn("RECURRENCE-ID", warnings[0])
        self.assertIn("HOURLY", warnings[1])

    def test_event_and_expanded_text_limits_remain_global(self):
        raw = calendar("DTSTART:20260901\nRRULE:FREQ=DAILY;COUNT=2\nSUMMARY:ABC",
                       "RECURRENCE-ID:20260902\nDTSTART:20260904\nSUMMARY:DEF")
        with patch("ics_utils._MAX_FEED_EVENTS", 1):
            with self.assertRaisesRegex(ValueError, "Too many VEVENT"):
                parse_ics_events(raw, "2026-09-01")
        with patch("ics_utils._MAX_EXPANDED_TEXT", 5):
            with self.assertRaisesRegex(ValueError, "expansion limits"):
                parse_ics_events(raw, "2026-09-01")
