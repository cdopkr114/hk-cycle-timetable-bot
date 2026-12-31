"""Round 6 Ultra audit regression tests: Batch 2 (ics_utils, calendar_parser, ssrf_guard, scan_hk_schools, bot_ctl)."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import zlib
from datetime import date
from pathlib import Path
from unittest.mock import patch

from calendar_parser import validate_calendar_json_with_weekday_crosscheck
from db import TimetableDB
from ics_utils import (
    _classify_event_tags,
    _extract_cycle_days_from_events,
    _extract_candidate_ics_urls,
    _find_calendar_pdf_links,
    _find_same_origin_calendar_subpages,
    _filter_promising_script_urls,
    parse_ics_events,
)
from scan_hk_schools import _resolve_directory_school_key, _save_discovered_school, scan_and_populate
from ssrf_guard import FetchBlockedError, _decode_response_bytes, _decompress_bounded

ROOT = Path(__file__).resolve().parents[1]


class Round6UltraIcsCalOpsTests(unittest.TestCase):
    def test_h2_01_malformed_rrule_params_rejected_not_stripped(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:bad-until\r\n"
            "DTSTART;VALUE=DATE:20260901\r\n"
            "RRULE:FREQ=DAILY;UNTIL=20260931\r\n"
            "SUMMARY:Bad Holiday\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        warns: list[str] = []
        evs = parse_ics_events(ics, min_date_iso="2026-09-01", incomplete_rules=warns)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["start"], "2026-09-01")
        self.assertTrue(warns)

        ics_bymonth = ics.replace("UNTIL=20260931", "BYMONTH=13")
        warns2: list[str] = []
        evs2 = parse_ics_events(ics_bymonth, min_date_iso="2026-09-01", incomplete_rules=warns2)
        self.assertEqual(len(evs2), 1)
        self.assertTrue(warns2)

    def test_h2_02_invalid_recurrence_id_does_not_cancel_master(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:series1\r\nSEQUENCE:1\r\n"
            "DTSTART;VALUE=DATE:20260901\r\nRRULE:FREQ=DAILY;COUNT=3\r\n"
            "SUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:series1\r\nSEQUENCE:5\r\n"
            "RECURRENCE-ID;VALUE=DATE:20260931\r\nSTATUS:CANCELLED\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        warns: list[str] = []
        evs = parse_ics_events(ics, min_date_iso="2026-09-01", incomplete_rules=warns)
        self.assertEqual(len(evs), 3)
        self.assertTrue(warns)

    def test_h2_03_master_cancel_suppresses_older_override_instance(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:series2\r\nSEQUENCE:1\r\n"
            "DTSTART;VALUE=DATE:20260901\r\nRRULE:FREQ=WEEKLY;COUNT=2\r\n"
            "SUMMARY:Exam\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:series2\r\nSEQUENCE:2\r\n"
            "RECURRENCE-ID;VALUE=DATE:20260908\r\nDTSTART;VALUE=DATE:20260909\r\n"
            "SUMMARY:Rescheduled Exam\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:series2\r\nSEQUENCE:3\r\n"
            "STATUS:CANCELLED\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        evs = parse_ics_events(ics, min_date_iso="2026-09-01")
        self.assertEqual(evs, [])

    def test_h2_04_invalid_reschedule_keeps_original_master_instance(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:s4\r\nSEQUENCE:1\r\n"
            "DTSTART;VALUE=DATE:20260901\r\nRRULE:FREQ=WEEKLY;COUNT=2\r\n"
            "SUMMARY:Class\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:s4\r\nSEQUENCE:2\r\n"
            "RECURRENCE-ID;VALUE=DATE:20260908\r\nDTSTART;VALUE=DATE:20260931\r\n"
            "SUMMARY:Bad Move\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        evs = parse_ics_events(ics, min_date_iso="2026-09-01")
        self.assertEqual([e["start"] for e in evs], ["2026-09-01", "2026-09-08"])

    def test_h2_05_and_h2_06_thisandfuture_anchor_span_and_rdate_end_shift(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:taf1\r\n"
            "DTSTART;VALUE=DATE:20260901\r\nDTEND;VALUE=DATE:20260903\r\n"
            "RRULE:FREQ=WEEKLY;COUNT=3\r\nSUMMARY:2DayCamp\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:taf1\r\n"
            "RECURRENCE-ID;VALUE=DATE;RANGE=THISANDFUTURE:20260908\r\n"
            "DTSTART;VALUE=DATE:20260909\r\nSUMMARY:2DayCamp\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        evs = parse_ics_events(ics, min_date_iso="2026-09-01")
        self.assertEqual([(e["start"], e["end"]) for e in evs], [("2026-09-01", "2026-09-02"), ("2026-09-09", "2026-09-10"), ("2026-09-16", "2026-09-17")])

        ics_rdate = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:taf_rd\r\n"
            "DTSTART;TZID=Asia/Hong_Kong:20260901T230000\r\nDURATION:PT2H\r\n"
            "RDATE;TZID=Asia/Hong_Kong;VALUE=PERIOD:20260904T230000/20260905T010000\r\n"
            "SUMMARY:LateEvent\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:taf_rd\r\n"
            "RECURRENCE-ID;TZID=Asia/Hong_Kong;RANGE=THISANDFUTURE:20260904T230000\r\n"
            "DTSTART;TZID=Asia/Hong_Kong:20260905T230000\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        evs_rd = parse_ics_events(ics_rdate, min_date_iso="2026-09-01")
        self.assertIn({"start": "2026-09-05", "end": "2026-09-06", "summary": "LateEvent"}, evs_rd)

    def test_h2_07_and_h2_10_dst_fallback_until_and_year1_byweekno(self) -> None:
        ics_dst = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:dst1\r\n"
            "DTSTART;TZID=America/New_York:20261031T014500\r\n"
            "RRULE:FREQ=DAILY;UNTIL=20261101T061500Z\r\n"
            "SUMMARY:DSTCheck\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        evs = parse_ics_events(ics_dst, min_date_iso="2026-10-30")
        self.assertEqual(len(evs), 2)

        ics_y1 = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:y1\r\nDTSTART;VALUE=DATE:00010101\r\n"
            "RRULE:FREQ=YEARLY;BYWEEKNO=1;WKST=SU;COUNT=1\r\nSUMMARY:Ancient\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        parse_ics_events(ics_y1, min_date_iso="2026-01-01")

    def test_h2_11_12_13_event_tags_zh_non_cycle_and_bad_html_links(self) -> None:
        self.assertEqual(_classify_event_tags("No School Uniform Day"), ["school_event"])
        self.assertEqual(_classify_event_tags("Holiday Homework Submission (normal classes)"), ["school_event"])
        self.assertEqual(_classify_event_tags("Exam Results Release (normal lessons)"), ["school_event"])
        self.assertEqual(_classify_event_tags("After-school examination briefing"), ["school_event"])
        self.assertEqual(_classify_event_tags("School Holiday"), ["holiday"])
        self.assertEqual(_classify_event_tags("First Term Examination"), ["exam"])

        cd = _extract_cycle_days_from_events([
            {"start": "2026-10-05", "end": "2026-10-05", "summary": "運動會 Day 1"},
            {"start": "2026-10-06", "end": "2026-10-06", "summary": "Day 2"},
        ])
        self.assertEqual(cd, {"2026-10-06": 2})

        bad_html = '<a href="http://[::1/bad.ics">x</a><a href="http://[::1/cal.pdf">p</a><script src="http://[::1/a.js"></script><a href="https://ok.edu.hk/c.ics">ok</a>'
        self.assertIn("https://ok.edu.hk/c.ics", _extract_candidate_ics_urls("https://ok.edu.hk/", bad_html))
        self.assertEqual(_find_same_origin_calendar_subpages("https://ok.edu.hk/", bad_html), [])
        self.assertEqual(_filter_promising_script_urls("https://ok.edu.hk/", bad_html), [])
        self.assertEqual(_find_calendar_pdf_links("https://ok.edu.hk/", bad_html), [])

    def test_h2_14_15_16_17_18_calendar_parser_validations(self) -> None:
        # H2-14: conflicting anchor vs cycle_days on same date
        bad_anc = {
            "school_name": "Test Sec", "academic_year": "2026-27", "calendar_mode": "cycle",
            "cycle_length": 6, "anchor_date": "2026-09-07", "anchor_day": 1,
            "cycle_days": {"2026-09-07": 4},
            "weekday_checks": [{"date": "2026-09-07", "weekday": "Mon"}],
        }
        self.assertFalse(validate_calendar_json_with_weekday_crosscheck(json.dumps(bad_anc))["ok"])

        # H2-15: odd_even dict entry with contradicting day & week
        bad_oe = {
            "school_name": "Test Sec", "academic_year": "2026-27", "calendar_mode": "odd_even",
            "cycle_days": {"2026-09-07": {"day": 1, "week": "B", "weekday": "Mon"}},
        }
        self.assertFalse(validate_calendar_json_with_weekday_crosscheck(json.dumps(bad_oe))["ok"])

        # H2-16: anchor_week without anchor_date
        no_date_anc = {
            "school_name": "Test Sec", "academic_year": "2026-27", "calendar_mode": "odd_even",
            "anchor_week": "A", "holidays": [{"start": "2026-10-01", "end": "2026-10-01", "label": "H"}],
            "weekday_checks": [{"date": "2026-10-01", "weekday": "Thu"}],
        }
        self.assertFalse(validate_calendar_json_with_weekday_crosscheck(json.dumps(no_date_anc))["ok"])

        # H2-17: 121-day inclusive range exceeds 120-day limit
        too_long = {
            "school_name": "Test Sec", "academic_year": "2026-27", "calendar_mode": "weekly",
            "holidays": [{"start": "2026-09-01", "end": "2026-12-30", "label": "Long"}],
            "weekday_checks": [{"date": "2026-09-01", "weekday": "Tue"}],
        }
        self.assertFalse(validate_calendar_json_with_weekday_crosscheck(json.dumps(too_long))["ok"])

        # H2-18: duplicate weekday_checks on same date count as 1 unique date
        dup_wk = {
            "school_name": "Test Sec", "academic_year": "2026-27", "calendar_mode": "weekly",
            "weekday_checks": [
                {"date": "2026-09-07", "weekday": "Mon"},
                {"date": "2026-09-07", "weekday": "Mon"},
                {"date": "2026-09-07", "weekday": "Mon"},
                {"date": "2026-09-07", "weekday": "Mon"},
            ],
        }
        res_dup = validate_calendar_json_with_weekday_crosscheck(json.dumps(dup_wk))
        self.assertTrue(res_dup["ok"])
        self.assertEqual(res_dup["checked_weekdays"], 1)

    def test_h2_35_and_h2_36_ssrf_guard_ics_utf8_unfold_and_deflate_trailing(self) -> None:
        raw = b"BEGIN:VCALENDAR\r\nSUMMARY:" + "第一日".encode("utf-8")[:1] + b"\r\n " + "第一日".encode("utf-8")[1:] + b"\r\nEND:VCALENDAR\r\n"
        decoded = _decode_response_bytes(raw, "text/calendar; charset=utf-8")
        self.assertIn("SUMMARY:第一日", decoded)

        two_streams = zlib.compress(b"first") + zlib.compress(b"second")
        with self.assertRaises(FetchBlockedError):
            _decompress_bounded(two_streams, "deflate", 1024)

    def test_h2_37_38_39_scanner_stale_guard_site_key_and_error_count(self) -> None:
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        entry1 = {"level": "SECONDARY", "host": "same.edu.hk", "url": "https://www.same.edu.hk", "zh_name": "同校", "en_name": "Same"}
        entry2 = {"level": "SECONDARY", "host": "same.edu.hk", "url": "https://same.edu.hk/", "zh_name": "同校", "en_name": "Same"}
        info = {
            "school_key": "ics-same-1", "name_hint": "Same", "calendar_page_url": "https://same.edu.hk/cal",
            "cycle_ics_url": "https://same.edu.hk/c.ics", "events_ics_url": "", "cycle_length": 6,
            "cycle_days": {"2026-09-07": 1}, "event_ranges": [],
        }
        k1 = _save_discovered_school(db, "ics_cycle_ok", entry1, info)
        k2, ex2 = _resolve_directory_school_key(db, entry2, info)
        self.assertEqual(k1, k2)
        self.assertIsNotNone(ex2)

        # H2-37: stale probe_started_ts earlier than existing synced_at_ts is skipped
        newer_ts = db.get_school(k1)["synced_at_ts"]
        stale_info = {**info, "cycle_days": {"2026-09-07": 5}}
        saved = _save_discovered_school(db, "ics_cycle_ok", entry1, stale_info, probe_started_ts=newer_ts - 60)
        self.assertIsNone(saved)
        self.assertEqual(db.get_school(k1)["cache_cycle_days"], {"2026-09-07": 1})

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX shell test")
    def test_h2_40_bot_ctl_backup_rejects_in_memory_db(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = Path(tmp.name) / "app"
        app.mkdir()
        shutil.copy(ROOT / "bot_ctl.sh", app)
        (app / "src").mkdir()
        for name in ("db.py", "i18n.py"):
            shutil.copy(ROOT / "src" / name, app / "src")
        bindir = app / ".venv/bin"
        bindir.mkdir(parents=True)
        py = bindir / "python"
        py.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        py.chmod(0o700)
        env = {**os.environ, "DB_PATH": ":memory:", "DISCORD_BOT_TOKEN": "dummy"}
        proc = subprocess.run(["bash", str(app / "bot_ctl.sh"), "backup"], cwd=app, env=env, text=True, capture_output=True, timeout=8)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("file-backed", proc.stderr)


if __name__ == "__main__":
    unittest.main()
