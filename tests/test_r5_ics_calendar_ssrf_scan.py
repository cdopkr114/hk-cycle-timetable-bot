"""Round 5 regression tests: NIC-01..NIC-11 (ICS, calendar parser, SSRF, directory scanner)."""

from __future__ import annotations

import json
import os
import unittest
from datetime import date
from unittest.mock import patch

from calendar_parser import validate_calendar_json_with_weekday_crosscheck
from db import TimetableDB
from ics_utils import (
    _classify_event_tags,
    _expand_rrule_dates,
    _extract_candidate_ics_urls,
    make_school_key,
    parse_ics_events,
)
from scan_hk_schools import _host_is_opted_out, _probe_one, _save_discovered_school
from schedule_engine import get_day_info
from ssrf_guard import FetchBlockedError, safe_fetch_text


class Round5IcsCalendarSsrfScanTests(unittest.TestCase):
    def test_nic01_boundary_timestamps_and_huge_duration_do_not_raise_overflow(self) -> None:
        samples = [
            "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:1\r\nDTSTART:99991231T200000Z\r\nSUMMARY:Max\r\nEND:VEVENT\r\nEND:VCALENDAR",
            "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:2\r\nDTSTART:00010101T000000\r\nSUMMARY:Min\r\nEND:VEVENT\r\nEND:VCALENDAR",
            "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:3\r\nDTSTART;TZID=America/New_York:20260901T200000\r\nDURATION:P999999999W\r\nSUMMARY:LongW\r\nEND:VEVENT\r\nEND:VCALENDAR",
            "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:4\r\nDTSTART:99900101T200000Z\r\nDURATION:PT999999999S\r\nSUMMARY:LongS\r\nEND:VEVENT\r\nEND:VCALENDAR",
        ]
        with patch.dict(os.environ, {"TIMEZONE": "Asia/Hong_Kong"}):
            for raw in samples:
                evs = parse_ics_events(raw, "2026-09-01")
                self.assertIsInstance(evs, list)

    def test_nic02_leading_slash_tzid_resolves_real_iana_zone(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:tz1\r\n"
            "DTSTART;TZID=/freeassociation.sourceforge.net/Tzfile/America/New_York:20260901T210000\r\n"
            "SUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        with patch.dict(os.environ, {"TIMEZONE": "Asia/Hong_Kong"}):
            evs = parse_ics_events(ics, "2026-09-01")
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["start"], "2026-09-02")

    def test_nic03_yearly_byweekno_without_byday_inherits_dtstart_weekday(self) -> None:
        got = _expand_rrule_dates(
            date(2026, 1, 1), "FREQ=YEARLY;BYWEEKNO=20;COUNT=2", date(2026, 1, 1), date(2027, 12, 31)
        )
        self.assertEqual(got, [date(2026, 5, 14), date(2027, 5, 20)])

    def test_nic04_mid_autumn_festival_not_misclassified_as_full_day_holiday(self) -> None:
        self.assertNotIn("holiday", _classify_event_tags("Mid-Autumn Festival"))
        self.assertNotIn("holiday", _classify_event_tags("Mid-Autumn Festival Early Dismissal"))
        self.assertIn("holiday", _classify_event_tags("The day following Mid-Autumn Festival"))
        self.assertIn("holiday", _classify_event_tags("Day after Mid-Autumn Festival"))
        self.assertIn("holiday", _classify_event_tags("中秋節翌日"))

        info = get_day_info(
            {"school": {"calendar_mode": "ics", "cycle_length": 6}, "cycle_days": {"3": [{"period": 1, "subject": "CHIN"}]}},
            date(2026, 9, 25),
            {
                "cycle_days": {"2026-09-25": 3},
                "event_ranges": [{"start": "2026-09-25", "end": "2026-09-25", "summary": "Mid-Autumn Festival", "tags": _classify_event_tags("Mid-Autumn Festival")}],
            },
        )
        self.assertEqual(info["cycle_day"], 3)
        self.assertFalse(info["is_holiday"])

    def test_nic05_thisandfuture_quoted_range_and_without_dtstart_preserve_anchor(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:taf-q\r\nDTSTART;VALUE=DATE:20260902\r\n"
            "RRULE:FREQ=DAILY;COUNT=3\r\nSUMMARY:Old\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:taf-q\r\nRECURRENCE-ID;VALUE=DATE;RANGE=\"THISANDFUTURE\":20260903\r\n"
            "SUMMARY:New\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        evs = parse_ics_events(ics, "2026-09-01")
        self.assertEqual(
            [(e["start"], e["summary"]) for e in evs],
            [("2026-09-02", "Old"), ("2026-09-03", "New"), ("2026-09-04", "New")],
        )

    def test_nic06_extract_candidate_ics_urls_stops_at_html_encoded_quotes(self) -> None:
        html_snippet = (
            '<div data-cfg="{&quot;ics&quot;:&quot;https://school.edu.hk/cal.ics&quot;,&quot;k&quot;:1}"></div>'
            '<div data-g="{&quot;u&quot;:&quot;https://calendar.google.com/calendar/embed?src=abc%40group.calendar.google.com&quot;}"></div>'
        )
        urls = _extract_candidate_ics_urls("https://school.edu.hk/", html_snippet, validator=lambda u, **kw: u)
        self.assertIn("https://school.edu.hk/cal.ics", urls)
        self.assertIn("https://calendar.google.com/calendar/ical/abc%40group.calendar.google.com/public/basic.ics", urls)
        for u in urls:
            self.assertNotIn('"', u)
            self.assertNotIn("}", u)

    def test_nic07_calendar_parser_odd_even_rejects_day_b_and_wrong_weekday_slot(self) -> None:
        res_day_b = validate_calendar_json_with_weekday_crosscheck(
            json.dumps(
                {
                    "school_name": "OE School",
                    "academic_year": "2026-27",
                    "calendar_mode": "odd_even",
                    "anchor_date": "2026-09-07",
                    "anchor_day": "Day B",
                }
            )
        )
        self.assertFalse(res_day_b["ok"])

        res_bad_slot = validate_calendar_json_with_weekday_crosscheck(
            json.dumps(
                {
                    "school_name": "OE School",
                    "academic_year": "2026-27",
                    "calendar_mode": "odd_even",
                    "anchor_date": "2026-09-07",  # Monday -> slot 1 or 6 only
                    "anchor_day": 3,
                }
            )
        )
        self.assertFalse(res_bad_slot["ok"])

        res_ok = validate_calendar_json_with_weekday_crosscheck(
            json.dumps(
                {
                    "school_name": "OE School",
                    "academic_year": "2026-27",
                    "calendar_mode": "odd_even",
                    "anchor_date": "2026-09-07",
                    "anchor_day": 6,
                }
            )
        )
        self.assertTrue(res_ok["ok"], res_ok.get("error"))
        self.assertEqual(res_ok["draft"]["calendar_payload"]["offline_config"]["anchor_week"], "B")

    def test_nic08_probe_one_downgrade_pairs_url_with_own_events_only(self) -> None:
        mock_info = {
            "source_type": "ics_cycle",
            "school_key": make_school_key("https://school.edu.hk/stray.ics"),
            "name_hint": "Stray",
            "calendar_page_url": "https://school.edu.hk/cal",
            "cycle_ics_url": "https://school.edu.hk/stray.ics",
            "events_ics_url": "https://calendar.google.com/calendar/ical/en.hong_kong%23holiday%40group.v.calendar.google.com/public/basic.ics",
            "cycle_days_count": 2,
            "cycle_days": {"2026-09-01": 1, "2026-09-02": 2},
            "inline_event_ranges": [],
            "external_events": [{"start": "2026-10-01", "end": "2026-10-01", "summary": "National Day", "tags": ["holiday"]}],
            "event_ranges": [{"start": "2026-10-01", "end": "2026-10-01", "summary": "National Day", "tags": ["holiday"]}],
        }
        with patch("scan_hk_schools.discover_school_ics", return_value=mock_info):
            out = _probe_one({"url": "https://school.edu.hk", "host": "school.edu.hk", "level": "SECONDARY"}, min_cycle_days=5)
        self.assertEqual(out["status"], "ics_events_only")
        self.assertEqual(out["info"]["events_ics_url"], mock_info["events_ics_url"])
        self.assertEqual([e["summary"] for e in out["info"]["event_ranges"]], ["National Day"])

    def test_nic09_resolve_directory_school_key_finds_existing_site_on_shared_collision(self) -> None:
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        shared_url = "https://shared.edu.hk/common.ics"
        shared_key = make_school_key(shared_url)
        db.upsert_school(
            school_key=shared_key, name="School A", short_name="SA",
            calendar_mode="offline", events_ics_url=shared_url,
            offline_config={"directory_source": "ics_events", "directory_site": make_school_key("https://schoola.edu.hk")},
        )
        site_b_key = make_school_key("https://schoolb.edu.hk")
        cal_b_key = make_school_key("https://schoolb.edu.hk/calendar")
        db.upsert_school(
            school_key=cal_b_key, name="School B", short_name="SB",
            calendar_mode="ics", cycle_ics_url="https://schoolb.edu.hk/cycle.ics",
            offline_config={"directory_source": "ics_cycle", "directory_site": site_b_key},
        )
        entry_b = {"name": "School B", "short_name": "SB", "url": "https://schoolb.edu.hk", "host": "schoolb.edu.hk", "level": "SECONDARY"}
        info_b = {
            "school_key": shared_key,
            "calendar_page_url": "https://schoolb.edu.hk/cal",
            "cycle_ics_url": "",
            "events_ics_url": shared_url,
            "event_ranges": [{"start": "2026-10-01", "end": "2026-10-01", "summary": "Holiday", "tags": ["holiday"]}],
        }
        res = _save_discovered_school(db, "ics_events_only", entry_b, info_b)
        self.assertIsNone(res)
        self.assertEqual(len(db.search_directory_schools("School B")), 1)
        self.assertEqual(db.get_school(cal_b_key)["calendar_mode"], "ics")

    def test_nic10_opt_out_idna_normalization_blocks_fullwidth_dots(self) -> None:
        opt = {"school.edu.hk"}
        u = "https://school\u3002edu\u3002hk/cal.ics"
        self.assertTrue(_host_is_opted_out(u, opt))
        # Even a naive callback that ignores IDNA is still blocked after validate_public_https_url normalizes host
        with patch("ssrf_guard.validate_public_https_url", return_value="https://school.edu.hk/cal.ics"):
            with self.assertRaises(FetchBlockedError):
                safe_fetch_text(u, is_excluded=lambda target: "school.edu.hk" in target)

    def test_nic11_make_school_key_reserves_usr_prefix(self) -> None:
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        sk = make_school_key("https://usr.edu.hk/cal.ics")
        self.assertTrue(sk.startswith("sch-"), sk)
        db.upsert_school(
            school_key=sk, name="USR Secondary", short_name="USR",
            calendar_mode="ics", cycle_ics_url="https://usr.edu.hk/cal.ics",
            offline_config={"directory_source": "ics_cycle"},
        )
        self.assertEqual(db.count_directory_schools()["total"], 1)
        self.assertEqual(len(db.search_directory_schools("USR")), 1)


if __name__ == "__main__":
    unittest.main()
