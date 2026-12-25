"""Round 4 audit regression tests: ICS recurrence/DST/EXDATE/RDATE/THISANDFUTURE, calendar parser, SSRF, subjects & bot_ctl."""

from __future__ import annotations

import json
import os
import subprocess
import time
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from calendar_parser import _sanitize_cal_source_url, validate_calendar_json_with_weekday_crosscheck
from hk_holidays import build_auto_day_reminders, normalize_subject_code_base
from ics_utils import _expand_rrule_dates, parse_ics_events
from schedule_engine import get_day_info
from ssrf_guard import FetchBlockedError, _read_bounded_with_deadline, detect_blocked_page


class IcsCalendarSsrfOpsTests(unittest.TestCase):
    def test_a03_explicit_cycle_length_rejects_out_of_range_cycle_day(self) -> None:
        raw = json.dumps(
            {
                "school_name": "Example School",
                "academic_year": "2026-27",
                "calendar_mode": "cycle",
                "cycle_length": 6,
                "anchor_date": "2026-09-07",
                "anchor_day": 1,
                "cycle_days": {"2026-09-30": 7},
            }
        )
        res = validate_calendar_json_with_weekday_crosscheck(raw)
        self.assertFalse(res["ok"])
        self.assertIn("1–6", res["error"])

        # Omitted cycle_length still infers from cycle_days
        inferred = validate_calendar_json_with_weekday_crosscheck(
            json.dumps(
                {
                    "school_name": "Example School",
                    "academic_year": "2026-27",
                    "calendar_mode": "cycle",
                    "cycle_days": {"2026-09-30": 7},
                }
            )
        )
        self.assertTrue(inferred["ok"], inferred.get("error"))
        self.assertEqual(inferred["draft"]["cycle_length"], 7)

    def test_a04_thisandfuture_reschedule_shifts_future_and_cancel_truncates(self) -> None:
        ics_resched = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:weekly\r\nDTSTART;VALUE=DATE:20260907\r\n"
            "RRULE:FREQ=WEEKLY;COUNT=4\r\nSUMMARY:Meeting\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:weekly\r\nRECURRENCE-ID;VALUE=DATE;RANGE=THISANDFUTURE:20260914\r\n"
            "DTSTART;VALUE=DATE:20260915\r\nSUMMARY:Moved Meeting\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        evs = parse_ics_events(ics_resched, "2026-09-01")
        self.assertEqual(
            [(e["start"], e["summary"]) for e in evs],
            [
                ("2026-09-07", "Meeting"),
                ("2026-09-15", "Moved Meeting"),
                ("2026-09-22", "Moved Meeting"),
                ("2026-09-29", "Moved Meeting"),
            ],
        )

        ics_cancel = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:weekly-c\r\nDTSTART;VALUE=DATE:20260907\r\n"
            "RRULE:FREQ=WEEKLY;COUNT=4\r\nSUMMARY:Meeting\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:weekly-c\r\nRECURRENCE-ID;VALUE=DATE;RANGE=THISANDFUTURE:20260914\r\n"
            "STATUS:CANCELLED\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        cancelled = parse_ics_events(ics_cancel, "2026-09-01")
        self.assertEqual([(e["start"], e["summary"]) for e in cancelled], [("2026-09-07", "Meeting")])

    def test_a05_rrule_supports_byweekno_byyearday_and_rejects_unsupported_keys(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:annual-test\r\nDTSTART;VALUE=DATE:20260105\r\n"
            "RRULE:FREQ=YEARLY;BYWEEKNO=2;BYDAY=MO;COUNT=2\r\nSUMMARY:Examination\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        evs = parse_ics_events(ics, "2026-01-01")
        self.assertEqual([e["start"] for e in evs], ["2026-01-05", "2027-01-11"])

        yd = _expand_rrule_dates(date(2026, 1, 1), "FREQ=YEARLY;BYYEARDAY=1,-1;COUNT=3", date(2026, 1, 1), date(2027, 12, 31))
        self.assertEqual([d.isoformat() for d in yd], ["2026-01-01", "2026-12-31", "2027-01-01"])

        with self.assertRaises(ValueError):
            _expand_rrule_dates(date(2026, 1, 1), "FREQ=DAILY;BYHOUR=9;COUNT=2", date(2026, 1, 1), date(2026, 1, 10))

    def test_a06_timed_exdate_does_not_drop_other_same_day_instance(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:sessions\r\nDTSTART:20260907T090000\r\n"
            "RDATE:20260907T140000\r\nEXDATE:20260907T090000\r\nSUMMARY:Workshop\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        with patch.dict(os.environ, {"TIMEZONE": "Asia/Hong_Kong"}):
            evs = parse_ics_events(ics, "2026-09-01")
        self.assertEqual([(e["start"], e["summary"]) for e in evs], [("2026-09-07", "Workshop")])

    def test_a07_rdate_preserves_cross_midnight_time_and_period_span(self) -> None:
        ics_timed = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:camp\r\nDTSTART:20260901T090000\r\n"
            "DURATION:PT2H\r\nRDATE:20260902T230000\r\nSUMMARY:Camp\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        ics_period = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:camp2\r\nDTSTART:20260901T090000\r\n"
            "DURATION:PT2H\r\nRDATE;VALUE=PERIOD:20260902T090000/20260904T100000\r\nSUMMARY:Camp\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        with patch.dict(os.environ, {"TIMEZONE": "Asia/Hong_Kong"}):
            evs1 = parse_ics_events(ics_timed, "2026-09-01")
            evs2 = parse_ics_events(ics_period, "2026-09-01")
        self.assertEqual([(e["start"], e["end"]) for e in evs1], [("2026-09-01", "2026-09-01"), ("2026-09-02", "2026-09-03")])
        self.assertEqual([(e["start"], e["end"]) for e in evs2], [("2026-09-01", "2026-09-01"), ("2026-09-02", "2026-09-04")])

    def test_a08_dst_gap_occurrence_is_skipped_without_consuming_count(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:dst-gap\r\nDTSTART;TZID=America/New_York:20270307T023000\r\n"
            "RRULE:FREQ=WEEKLY;COUNT=2\r\nSUMMARY:Session\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        with patch.dict(os.environ, {"TIMEZONE": "Asia/Hong_Kong"}):
            evs = parse_ics_events(ics, "2027-03-01")
        self.assertEqual([e["start"] for e in evs], ["2027-03-07", "2027-03-21"])

    def test_a09_duration_p1d_respects_source_tz_calendar_day_across_dst_fallback(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:dst-dur\r\nDTSTART;TZID=America/New_York:20261031T113000\r\n"
            "DURATION:P1D\r\nSUMMARY:Camp\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        with patch.dict(os.environ, {"TIMEZONE": "Asia/Hong_Kong"}):
            evs = parse_ics_events(ics, "2026-10-01")
        self.assertEqual([(e["start"], e["end"]) for e in evs], [("2026-10-31", "2026-11-02")])

    def test_a10_explicit_saturday_cycle_day_in_snapshot_is_preserved(self) -> None:
        raw = json.dumps(
            {
                "school_name": "Example",
                "academic_year": "2026-27",
                "cycle_length": 6,
                "cycle_days": {"2026-09-05": {"day": 3, "weekday": "Sat"}},
            }
        )
        parsed = validate_calendar_json_with_weekday_crosscheck(raw)
        self.assertTrue(parsed["ok"], parsed.get("error"))
        payload = parsed["draft"]["calendar_payload"]
        cfg = {
            "school": {"calendar_mode": "snapshot", "cycle_length": 6},
            "offline_config": payload["offline_config"],
            "cycle_days": {"3": [{"period": 1, "subject": "ENG"}]},
        }
        info = get_day_info(cfg, date(2026, 9, 5), cal={"cycle_days": payload["cycle_days"], "event_ranges": []})
        self.assertEqual(info["cycle_day"], 3)

    def test_a11_anchor_date_without_anchor_day_rejected_even_with_other_cycle_days(self) -> None:
        raw = json.dumps(
            {
                "school_name": "Example",
                "academic_year": "2026-27",
                "anchor_date": "2026-09-07",
                "cycle_days": {"2026-09-08": 2},
            }
        )
        res = validate_calendar_json_with_weekday_crosscheck(raw)
        self.assertFalse(res["ok"])
        self.assertIn("anchor_day", res["error"])

    def test_a12_source_url_not_silently_truncated_at_300_chars(self) -> None:
        prefix = "https://example.org/c.pdf?key=" + "x" * 270
        url_a = prefix + "A"
        url_b = prefix + "B"
        self.assertEqual(len(url_a), 301)
        self.assertNotEqual(_sanitize_cal_source_url(url_a), _sanitize_cal_source_url(url_b))
        too_long = "https://example.org/c.pdf?key=" + "x" * 380
        res = validate_calendar_json_with_weekday_crosscheck(
            json.dumps(
                {
                    "school_name": "Example",
                    "academic_year": "2026-27",
                    "calendar_mode": "weekly",
                    "source_url": too_long,
                }
            )
        )
        self.assertFalse(res["ok"])
        self.assertIn("400", res["error"])

    def test_a15_truncated_uncompressed_http_body_raises_fetch_blocked_error(self) -> None:
        class _TruncatedResponse:
            def __init__(self) -> None:
                self.length = 100
                self._sent = False

            def read1(self, n: int) -> bytes:
                if not self._sent:
                    self._sent = True
                    self.length -= 13
                    return b"<html>partial"
                return b""

        with self.assertRaises(FetchBlockedError):
            _read_bounded_with_deadline(_TruncatedResponse(), 1024, time.monotonic() + 5.0, raise_on_limit=True)

    def test_a16_short_public_homepage_with_eclass_link_and_script_not_login_wall(self) -> None:
        body = (
            "<html><title>Example Secondary School</title>"
            "<a href='/eclass'>Student Login</a>"
            "<script src='/main.js'></script></html>"
        )
        self.assertIsNone(detect_blocked_page(body, 200))

    def test_a17_m1_m2_and_swimming_subject_normalization_and_reminders(self) -> None:
        self.assertEqual(normalize_subject_code_base("數學延伸(M1)"), "M1")
        self.assertEqual(normalize_subject_code_base("數學延伸(M2)"), "M2")
        self.assertEqual(normalize_subject_code_base("體育（游泳）"), "SWIM")
        rem = build_auto_day_reminders([{"period": 1, "subject": "體育（游泳）"}])
        self.assertIn("泳衣", rem)

    def test_a18_bot_ctl_survives_cdpath_when_invoked_relatively(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        parent_dir = repo_root.parent
        rel_script = f"{repo_root.name}/bot_ctl.sh"
        env = dict(os.environ)
        env["CDPATH"] = str(parent_dir)
        proc = subprocess.run(
            ["bash", rel_script, "unknown-subcmd"],
            cwd=str(parent_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        # Should fail cleanly with Usage (exit 1), NOT bash cd error on newline-corrupted APP_DIR
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Usage:", proc.stdout + proc.stderr)
        self.assertNotIn("No such file or directory", proc.stderr)


if __name__ == "__main__":
    unittest.main()
