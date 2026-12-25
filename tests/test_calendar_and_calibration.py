import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from db import TimetableDB
from hk_holidays import get_default_bell_schedule
from schedule_engine import (
    build_user_schedule_payload,
    compute_offline_cycle_day,
    discover_school_ics,
    expand_date_ranges,
    get_day_info,
    parse_date_ranges_text,
    parse_flexible_date,
    parse_ics_events,
)
from ssrf_guard import SafeFetchResult


class TestCalendarAndCalibration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = TimetableDB(Path(self.tmpdir.name) / "cal.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmpdir.cleanup()

    def test_parse_ics_events_folded_all_day_and_utc_z(self) -> None:
        sample_ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART;VALUE=DATE:20261207\r\n"
            "DTEND;VALUE=DATE:20261209\r\n"
            "SUMMARY:Compressed Timetable \r\n"
            " (Learning Week)\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART:20261209T170000Z\r\n"
            "DTEND:20261209T180000Z\r\n"
            "SUMMARY:Day 4\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\n"
            "STATUS:CANCELLED\r\n"
            "DTSTART;VALUE=DATE:20261215\r\n"
            "SUMMARY:Day 7\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        events = parse_ics_events(sample_ics)
        self.assertEqual(len(events), 2)
        # All-day DTEND 20261209 is exclusive -> closed interval ends 2026-12-08
        self.assertEqual(events[0]["start"], "2026-12-07")
        self.assertEqual(events[0]["end"], "2026-12-08")
        self.assertEqual(events[0]["summary"], "Compressed Timetable (Learning Week)")
        # 2026-12-09 17:00 UTC is 2026-12-10 01:00 HKT
        self.assertEqual(events[1]["start"], "2026-12-10")

    def test_offline_cycle_forward_backward_weekends_and_hk_holidays(self) -> None:
        # 2026-12-24 (Thu) = Day 5, 2026-12-25..26 = Christmas HK Holidays, 2026-12-27 = Sun -> next school day 2026-12-28 (Mon) = Day 6
        offline_cfg = {
            "cycle_length": 6,
            "anchor_date": "2026-12-24",
            "anchor_day": 5,
            "use_hk_holidays": True,
            "school_weekdays": [0, 1, 2, 3, 4],
            "holidays": parse_date_ranges_text("2026-12-31 School Holiday"),
            "exams": [],
            "compressed": parse_date_ranges_text("2026-12-28 Compressed Schedule"),
        }
        d_hol, ev_hol, tags_hol = compute_offline_cycle_day(date(2026, 12, 25), offline_cfg)
        self.assertIsNone(d_hol)
        self.assertIn("holiday", tags_hol)
        self.assertTrue(any("Christmas" in e for e in ev_hol))

        d_mon, ev_mon, tags_mon = compute_offline_cycle_day(date(2026, 12, 28), offline_cfg)
        self.assertEqual(d_mon, 6)
        self.assertIn("compressed", tags_mon)

        d_tue, _, _ = compute_offline_cycle_day(date(2026, 12, 29), offline_cfg)
        self.assertEqual(d_tue, 1)

        # Backward calculation: 2026-12-23 (Wed) should be Day 4
        d_prev, _, _ = compute_offline_cycle_day(date(2026, 12, 23), offline_cfg)
        self.assertEqual(d_prev, 4)

    def test_typhoon_calibration_overrides_ics_and_resets_cleanly(self) -> None:
        self.db.upsert_school(
            school_key="mock-ics-school",
            name="Mock College",
            short_name="MC",
            calendar_mode="ics",
            cycle_ics_url="https://calendar.google.com/calendar/ical/mock/public/basic.ics",
            cycle_length=6,
        )
        self.db.update_school_cache(
            "mock-ics-school",
            cycle_days={
                "2026-10-12": 1,
                "2026-10-13": 2,
                "2026-10-14": 3,
                "2026-10-15": 4,
            },
            event_ranges=[
                {"start": "2026-10-14", "end": "2026-10-14", "summary": "Compressed Day", "tags": ["compressed"]}
            ],
            synced_at_ts=9999999999.0,
            synced_at_local="2026-10-11 08:00 HKT",
        )
        bell = get_default_bell_schedule("hk_7p")
        self.db.upsert_user(
            "u_typhoon",
            school_key="mock-ics-school",
            class_name="4A",
            bell_schedule=bell,
            cycle_days={
                "1": [{"period": 1, "subject": "CHIN", "teacher": "T01", "room": "R301"}],
                "2": [{"period": 1, "subject": "ENG", "teacher": "T02", "room": "R301"}],
                "3": [{"period": 1, "subject": "MATH", "teacher": "T03", "room": "R301"}],
            },
        )

        # Suppose typhoon hit on Oct 13 and school shifts Oct 14 to Day 2 instead of Day 3
        self.db.update_user_calibration(
            "u_typhoon",
            {
                "anchor_date": "2026-10-14",
                "anchor_day": 2,
                "cycle_length": 6,
                "suspended_dates": ["2026-10-13"],
            },
        )

        hkt = timezone(timedelta(hours=8))
        payload, cfg = build_user_schedule_payload(
            self.db,
            "u_typhoon",
            mode="today",
            now_dt=datetime(2026, 10, 14, 7, 30, tzinfo=hkt),
        )
        self.assertEqual(payload["info"]["cycle_day"], 2)
        self.assertTrue(payload["info"]["calibration_applied"])
        # Compressed timetable from .ics event is still applied!
        self.assertTrue(payload["info"]["is_compressed"])
        self.assertEqual(payload["info"]["lessons"][0]["time"], "08:15-08:50")

        # Next school day check after dismissal (13:00 on compressed day -> jumps to Oct 15 Day 3)
        next_payload, _ = build_user_schedule_payload(
            self.db,
            "u_typhoon",
            mode="next_school",
            now_dt=datetime(2026, 10, 14, 13, 0, tzinfo=hkt),
        )
        self.assertEqual(next_payload["info"]["date"], "2026-10-15")
        self.assertEqual(next_payload["info"]["cycle_day"], 3)

        # Reset calibration -> Oct 14 returns to official .ics Day 3
        self.db.update_user_calibration("u_typhoon", None)
        reset_payload, _ = build_user_schedule_payload(
            self.db,
            "u_typhoon",
            mode="today",
            now_dt=datetime(2026, 10, 14, 7, 30, tzinfo=hkt),
        )
        self.assertEqual(reset_payload["info"]["cycle_day"], 3)
        self.assertFalse(reset_payload["info"]["calibration_applied"])

    def test_discover_school_ics_with_mocked_same_origin_js(self) -> None:
        html_page = (
            "<html><head><title>Sample School Calendar</title>"
            "<script src='/js/cal.js'></script></head><body><div id='calendar'></div></body></html>"
        )
        js_text = (
            "var a = 'sample_cycle@group.calendar.google.com';\n"
            "var b = 'sample_events@group.calendar.google.com';"
        )
        cycle_ics = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART;VALUE=DATE:20261207\nSUMMARY:Day 1\nEND:VEVENT\nEND:VCALENDAR"
        events_ics = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART;VALUE=DATE:20261218\nSUMMARY:Christmas Celebration\nEND:VEVENT\nEND:VCALENDAR"

        def fake_fetch(url: str, **kwargs):
            if url == "https://sample.edu.hk/calendar/":
                return SafeFetchResult(url, 200, "text/html", html_page)
            if url == "https://sample.edu.hk/js/cal.js":
                return SafeFetchResult(url, 200, "application/javascript", js_text)
            if "sample_cycle" in url:
                return SafeFetchResult(url, 200, "text/calendar", cycle_ics)
            if "sample_events" in url:
                return SafeFetchResult(url, 200, "text/calendar", events_ics)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch("schedule_engine.safe_fetch_text", side_effect=fake_fetch):
            res = discover_school_ics("https://sample.edu.hk/calendar/")
            self.assertEqual(res["name_hint"], "Sample School Calendar")
            self.assertIn("sample_cycle", res["cycle_ics_url"])
            self.assertIn("sample_events", res["events_ics_url"])
            self.assertEqual(res["cycle_days_count"], 1)
            self.assertEqual(res["events_count"], 1)

    def test_flexible_non_padded_dates_and_range_expansion(self) -> None:
        self.assertEqual(parse_flexible_date("2026-9-2"), date(2026, 9, 2))
        self.assertEqual(parse_flexible_date("2026/9/2"), date(2026, 9, 2))
        ranges = parse_date_ranges_text("2026-9-2..2026-9-4 Typhoon, 2026/9/5 Holiday", strict=True)
        self.assertEqual(len(ranges), 2)
        self.assertEqual(
            expand_date_ranges(ranges),
            ["2026-09-02", "2026-09-03", "2026-09-04", "2026-09-05"],
        )
        with self.assertRaises(ValueError):
            parse_date_ranges_text("09-02 MissingYear", strict=True)

    def test_weekend_anchor_advances_to_monday_without_skipping_day(self) -> None:
        # 2026-12-06 is Sunday: setting Sunday = Day 1 should make Monday 2026-12-07 = Day 1 (not Day 2!)
        offline_cfg = {
            "cycle_length": 6,
            "anchor_date": "2026-12-06",
            "anchor_day": 1,
            "use_hk_holidays": True,
            "school_weekdays": [0, 1, 2, 3, 4],
            "holidays": [],
            "exams": [],
            "compressed": [],
        }
        d_sun, _, _ = compute_offline_cycle_day(date(2026, 12, 6), offline_cfg)
        self.assertIsNone(d_sun)
        d_mon, _, _ = compute_offline_cycle_day(date(2026, 12, 7), offline_cfg)
        self.assertEqual(d_mon, 1)
        d_tue, _, _ = compute_offline_cycle_day(date(2026, 12, 8), offline_cfg)
        self.assertEqual(d_tue, 2)
        d_prev_fri, _, _ = compute_offline_cycle_day(date(2026, 12, 4), offline_cfg)
        self.assertEqual(d_prev_fri, 6)

    def test_utc_midnight_dtend_treated_as_exclusive_single_day_hkt(self) -> None:
        # 2026-12-06T16:00:00Z == 2026-12-07 00:00:00 HKT
        # 2026-12-07T16:00:00Z == 2026-12-08 00:00:00 HKT (exclusive midnight boundary!)
        ics_midnight = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART:20261206T160000Z\r\n"
            "DTEND:20261207T160000Z\r\n"
            "SUMMARY:Staff Development Day\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        evs = parse_ics_events(ics_midnight)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["start"], "2026-12-07")
        self.assertEqual(evs[0]["end"], "2026-12-07")

    def test_discover_school_ics_preserves_events_feed_even_when_scanned_first_with_sports_day(self) -> None:
        html_page = (
            "<html><head><title>Dual Feed School</title></head><body>"
            "<iframe src='https://calendar.google.com/calendar/embed?src=events_cal@group.calendar.google.com"
            "&src=cycle_cal@group.calendar.google.com'></iframe></body></html>"
        )
        events_ics = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261105\nSUMMARY:Sports Day 1\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261106\nSUMMARY:Day after Sports Day\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261110\nSUMMARY:Compressed Timetable\nEND:VEVENT\n"
            "END:VCALENDAR"
        )
        cycle_ics = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261102\nSUMMARY:Day 1\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261103\nSUMMARY:Day 2\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261104\nSUMMARY:Day 3\nEND:VEVENT\n"
            "END:VCALENDAR"
        )

        def fake_fetch(url: str, **kwargs):
            if url == "https://dual.edu.hk/cal/":
                return SafeFetchResult(url, 200, "text/html", html_page)
            if "events_cal" in url:
                return SafeFetchResult(url, 200, "text/calendar", events_ics)
            if "cycle_cal" in url:
                return SafeFetchResult(url, 200, "text/calendar", cycle_ics)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch("schedule_engine.safe_fetch_text", side_effect=fake_fetch):
            res = discover_school_ics("https://dual.edu.hk/cal/")
            self.assertIn("cycle_cal", res["cycle_ics_url"])
            self.assertIn("events_cal", res["events_ics_url"])
            self.assertEqual(res["cycle_days_count"], 3)
            self.assertEqual(res["events_count"], 3)
            self.assertNotIn("2026-11-05", res["cycle_days"])

    def test_discover_www_google_embed_homepage_1hop_and_term_day1_exclusion(self) -> None:
        home_html = (
            "<html><head><title>Legacy College</title></head>"
            "<body><nav><a href='https://eclass.legacy.edu.hk'>eClass</a>"
            "<a href='/school-calendar'>School Calendar</a></nav></body></html>"
        )
        cal_html = (
            "<html><head><title>Legacy College Calendar</title></head><body>"
            "<iframe src='https://www.google.com/calendar/embed?"
            "src=calendar@legacy.edu.hk&amp;src=cycle_feed@group.calendar.google.com'></iframe>"
            "</body></html>"
        )
        events_ics = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260901\nSUMMARY:Term 1 - Students' Day 1\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20270104\nSUMMARY:Term 2 - Day 1\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20270412\nSUMMARY:Term 3 - Day 1\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261001\nSUMMARY:National Day\nEND:VEVENT\n"
            "END:VCALENDAR"
        )
        cycle_ics = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260902\nSUMMARY:Day 1\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260903\nSUMMARY:Day 2\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260904\nSUMMARY:Day 3\nEND:VEVENT\n"
            "END:VCALENDAR"
        )

        def fake_fetch(url: str, **kwargs):
            if url == "https://legacy.edu.hk/":
                return SafeFetchResult(url, 200, "text/html", home_html)
            if url == "https://legacy.edu.hk/school-calendar":
                return SafeFetchResult(url, 200, "text/html", cal_html)
            if "calendar%40legacy.edu.hk" in url:
                return SafeFetchResult(url, 200, "text/calendar", events_ics)
            if "cycle_feed" in url:
                return SafeFetchResult(url, 200, "text/calendar", cycle_ics)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch("schedule_engine.safe_fetch_text", side_effect=fake_fetch):
            res = discover_school_ics("https://legacy.edu.hk/")
            self.assertIn("cycle_feed", res["cycle_ics_url"])
            self.assertIn("calendar%40legacy.edu.hk", res["events_ics_url"])
            self.assertEqual(res["cycle_days_count"], 3)
            self.assertEqual(res["events_count"], 4)
            self.assertNotIn("2027-01-04", res["cycle_days"])

    def test_events_only_google_calendar_reports_event_count_gracefully(self) -> None:
        cal_html = (
            "<html><body><iframe src='https://www.google.com/calendar/embed?src=ev@only.edu.hk'></iframe></body></html>"
        )
        events_only_ics = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260901\nSUMMARY:Term 1 - Day 1\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261001\nSUMMARY:National Day\nEND:VEVENT\n"
            "END:VCALENDAR"
        )

        def fake_fetch(url: str, **kwargs):
            if url == "https://only.edu.hk/cal":
                return SafeFetchResult(url, 200, "text/html", cal_html)
            if "ev%40only.edu.hk" in url:
                return SafeFetchResult(url, 200, "text/calendar", events_only_ics)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch("schedule_engine.safe_fetch_text", side_effect=fake_fetch):
            with self.assertRaises(ValueError) as ctx:
                discover_school_ics("https://only.edu.hk/cal")
            self.assertIn("已成功讀取貴校公開日曆", str(ctx.exception))

    def test_discover_follows_same_origin_js_document_write_iframe_calendar(self) -> None:
        home_html = (
            "<html><head><title>Iframe School</title></head><body>"
            "<script>var ts = Date.now();"
            "document.write('<iframe src=\"calendar.htm?rnd=' + ts + '\" width=\"300\"></iframe>');"
            "</script></body></html>"
        )
        cal_iframe_html = (
            "<html><body>"
            "<iframe src=\"https://calendar.google.com/calendar/embed?"
            "src=iframe_cycle%40group.calendar.google.com&ctz=Asia%2FHong_Kong\"></iframe>"
            "</body></html>"
        )
        cycle_ics = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260902\nSUMMARY:Day 1\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260903\nSUMMARY:Day 2\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260904\nSUMMARY:Day 3\nEND:VEVENT\n"
            "END:VCALENDAR"
        )

        def fake_fetch(url: str, **kwargs):
            if url == "https://iframe-school.edu.hk":
                return SafeFetchResult(url, 200, "text/html", home_html)
            if url == "https://iframe-school.edu.hk/calendar.htm":
                return SafeFetchResult(url, 200, "text/html", cal_iframe_html)
            if "iframe_cycle" in url:
                return SafeFetchResult(url, 200, "text/calendar", cycle_ics)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch("schedule_engine.safe_fetch_text", side_effect=fake_fetch):
            res = discover_school_ics("https://iframe-school.edu.hk")
            self.assertIn("iframe_cycle", res["cycle_ics_url"])
            self.assertEqual(res["cycle_days_count"], 3)
            self.assertEqual(res["cycle_length"], 3)

    def test_discover_bare_domain_auto_https_www_dns_fallback_and_title_cleanup(self) -> None:
        from ssrf_guard import SSRFBlockedError

        home_html = (
            "<html><head><title>Home | Example Catholic Secondary School 示例中學</title></head><body>"
            "<iframe src='https://calendar.google.com/calendar/embed?src=www_cycle%40group.calendar.google.com'></iframe>"
            "</body></html>"
        )
        cycle_ics = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260902\nSUMMARY:Day 1\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260903\nSUMMARY:Day 2\nEND:VEVENT\n"
            "END:VCALENDAR"
        )
        seen_validated: list[str] = []

        def fake_validate(u: str, **kw):
            seen_validated.append(u)
            if u == "https://nowww-apex.edu.hk":
                raise SSRFBlockedError("無法解析網域 `nowww-apex.edu.hk`，請檢查網址是否正確。")
            if u == "https://private-target.edu.hk":
                raise SSRFBlockedError("已封鎖私有/內網 IP。")
            return u

        def fake_fetch(url: str, **kwargs):
            if url == "https://www.nowww-apex.edu.hk":
                return SafeFetchResult(url, 200, "text/html", home_html)
            if "www_cycle" in url:
                return SafeFetchResult(url, 200, "text/calendar", cycle_ics)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("schedule_engine.validate_public_https_url", side_effect=fake_validate), \
             patch("schedule_engine.safe_fetch_text", side_effect=fake_fetch):
            # 1. Bare apex domain (no https://, no www.) falls back safely to https://www.<host>
            res = discover_school_ics("nowww-apex.edu.hk")
            self.assertEqual(res["cycle_days_count"], 2)
            self.assertEqual(res["name_hint"], "Example Catholic Secondary School 示例中學")
            self.assertIn("https://nowww-apex.edu.hk", seen_validated)
            self.assertIn("https://www.nowww-apex.edu.hk", seen_validated)

            # 2. Private IP SSRF block NEVER falls back to www.
            seen_validated.clear()
            with self.assertRaises(SSRFBlockedError):
                discover_school_ics("https://private-target.edu.hk")
            self.assertEqual(seen_validated, ["https://private-target.edu.hk"])

    def test_roman_and_letter_cycle_day_formats_parsed_accurately(self) -> None:
        ics_roman = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260902\nSUMMARY:1-I\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260903\nSUMMARY:1-IV\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260904\nSUMMARY:1-VI\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260907\nSUMMARY:Day B\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260908\nSUMMARY:Term II\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260909\nSUMMARY:Form IV Orientation\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260910\nSUMMARY:Exam I\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260911\nSUMMARY:Day II of Sports Day\nEND:VEVENT\n"
            "END:VCALENDAR"
        )
        evs = parse_ics_events(ics_roman)
        from schedule_engine import _extract_cycle_days_from_events

        cy = _extract_cycle_days_from_events(evs)
        self.assertEqual(cy["2026-09-02"], 1)
        self.assertEqual(cy["2026-09-03"], 4)
        self.assertEqual(cy["2026-09-04"], 6)
        self.assertEqual(cy["2026-09-07"], 2)
        for bad_d in ("2026-09-08", "2026-09-09", "2026-09-10", "2026-09-11"):
            self.assertNotIn(bad_d, cy)

    def test_script_filtering_subpage_js_scan_and_pdf_web_calendar_guidance(self) -> None:
        from schedule_engine import _filter_promising_script_urls

        noisy_html = (
            "<html><head>"
            "<script src='/wp-includes/js/jquery/jquery.min.js'></script>"
            "<script src='/assets/bootstrap.bundle.min.js'></script>"
            "<script src='/wp-content/plugins/contact-form/form.js'></script>"
            "<script src='/assets/js/custom-calendar.js'></script>"
            "<script src='/assets/js/theme-main.js'></script>"
            "</head><body></body></html>"
        )
        picked = _filter_promising_script_urls("https://demo-school.edu.hk/", noisy_html, limit=4)
        self.assertEqual(
            picked,
            [
                "https://demo-school.edu.hk/assets/js/custom-calendar.js",
                "https://demo-school.edu.hk/assets/js/theme-main.js",
            ],
        )

        # 1. Subpage JS scan discovers Google Calendar ID placed only on /school-calendar subpage
        subjs_home = "<html><body><a href='/school-calendar'>School Calendar</a></body></html>"
        subjs_cal = "<html><head><title>SubJS College</title><script src='/js/cal-init.js'></script></head><body></body></html>"
        subjs_code = "googleCalendarId: 'subjs_cycle@group.calendar.google.com'"
        cycle_ics = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260902\nSUMMARY:Day 1\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260903\nSUMMARY:Day 2\nEND:VEVENT\n"
            "END:VCALENDAR"
        )

        def fake_fetch_subjs(url: str, **kwargs):
            if url == "https://subjs.edu.hk":
                return SafeFetchResult(url, 200, "text/html", subjs_home)
            if url == "https://subjs.edu.hk/school-calendar":
                return SafeFetchResult(url, 200, "text/html", subjs_cal)
            if url == "https://subjs.edu.hk/js/cal-init.js":
                return SafeFetchResult(url, 200, "application/javascript", subjs_code)
            if "subjs_cycle" in url:
                return SafeFetchResult(url, 200, "text/calendar", cycle_ics)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch("schedule_engine.safe_fetch_text", side_effect=fake_fetch_subjs):
            res = discover_school_ics("https://subjs.edu.hk")
            self.assertEqual(res["cycle_days_count"], 2)
            self.assertIn("subjs_cycle", res["cycle_ics_url"])

        # 2. PDF-only school calendar reports the calendar PDF link cleanly while skipping admission PDFs
        pdf_home = (
            "<html><body>"
            "<a href='/files/S1-DP-Admission-2027.pdf'>中一自行分配學位日程</a>"
            "<a href='/school-calendar'>校曆表</a>"
            "</body></html>"
        )
        pdf_sub = (
            "<html><body>"
            "<a href='/files/2026-2027-School-Calendar-Student.pdf'>2026-2027 學生校曆表</a>"
            "</body></html>"
        )

        def fake_fetch_pdf(url: str, **kwargs):
            if url == "https://pdfcal.edu.hk":
                return SafeFetchResult(url, 200, "text/html", pdf_home)
            if url == "https://pdfcal.edu.hk/school-calendar":
                return SafeFetchResult(url, 200, "text/html", pdf_sub)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch("schedule_engine.safe_fetch_text", side_effect=fake_fetch_pdf):
            with self.assertRaises(ValueError) as ctx:
                discover_school_ics("https://pdfcal.edu.hk")
            msg = str(ctx.exception)
            self.assertTrue(msg.startswith("已找到貴校官網的 PDF 校曆"))
            self.assertIn("2026-2027-School-Calendar-Student.pdf", msg)
            self.assertNotIn("S1-DP-Admission", msg)

        # 3. Web-rendered calendar subpage with neither .ics nor PDF gives helpful subpage notice
        web_home = "<html><body><a href='/school-calendar'>School Calendar</a></body></html>"
        web_sub = "<html><body><div id='dynamic-calendar'></div></body></html>"

        def fake_fetch_web(url: str, **kwargs):
            if url == "https://webcal-demo.edu.hk":
                return SafeFetchResult(url, 200, "text/html", web_home)
            if url == "https://webcal-demo.edu.hk/school-calendar":
                return SafeFetchResult(url, 200, "text/html", web_sub)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch("schedule_engine.safe_fetch_text", side_effect=fake_fetch_web):
            with self.assertRaises(ValueError) as ctx:
                discover_school_ics("https://webcal-demo.edu.hk")
            msg = str(ctx.exception)
            self.assertTrue(msg.startswith("已找到貴校校曆網頁"))
            self.assertIn("https://webcal-demo.edu.hk/school-calendar", msg)

    def test_typhoon_suspended_dates_honored_on_ics_and_snapshot_schools(self) -> None:
        cal_data = {
            "cycle_days": {
                "2026-09-01": 1,
                "2026-09-02": 2,
                "2026-09-03": 3,
            },
            "event_ranges": [],
            "synced_at_local": "2026-09-02 07:00 HKT",
            "live_ok": True,
        }
        calibration = {
            "anchor_date": "2026-09-03",
            "anchor_day": 2,
            "cycle_length": 6,
            "suspended_dates": ["2026-09-02"],
        }
        for mode in ("ics", "snapshot"):
            cfg = {
                "school": {"calendar_mode": mode, "cycle_length": 6},
                "offline_config": {},
                "calibration": calibration,
                "cycle_days": {"1": [{"period": 1, "subject": "ENG"}], "2": [{"period": 1, "subject": "MATH"}]},
                "bell_schedule": get_default_bell_schedule("hk_7p"),
            }
            d_before = get_day_info(cfg, "2026-09-01", cal=cal_data)
            self.assertEqual(d_before["cycle_day"], 1)
            self.assertFalse(d_before["calibration_applied"])

            d_typhoon = get_day_info(cfg, "2026-09-02", cal=cal_data)
            self.assertIsNone(d_typhoon["cycle_day"])
            self.assertTrue(d_typhoon["is_holiday"])
            self.assertTrue(d_typhoon["calibration_applied"])
            self.assertTrue(any("颱風" in ev for ev in d_typhoon["events"]))

            d_resume = get_day_info(cfg, "2026-09-03", cal=cal_data)
            self.assertEqual(d_resume["cycle_day"], 2)
            self.assertTrue(d_resume["calibration_applied"])

    def test_compressed_day_without_compressed_bell_falls_back_to_regular_times_and_cutoff(self) -> None:
        from schedule_engine import find_next_school_day
        from timetable_parser import build_bell_schedule_from_periods
        from ui_embeds import build_timetable_embed

        # Bell schedule with regular periods only (compressed == {})
        bell_reg_only = build_bell_schedule_from_periods(
            {"1": "08:15-09:00", "6": "14:00-15:35"},
            None,
        )
        cal_data = {
            "cycle_days": {"2026-12-07": 1, "2026-12-08": 2},
            "event_ranges": [
                {"start": "2026-12-07", "end": "2026-12-07", "summary": "Compressed Timetable", "tags": ["compressed"]}
            ],
            "synced_at_local": "2026-12-07 08:00 HKT",
            "live_ok": True,
        }
        cfg = {
            "school": {"calendar_mode": "ics", "cycle_length": 6},
            "cycle_days": {
                "1": [
                    {"period": 1, "subject": "ENG"},
                    {"period": 6, "subject": "MATH"},
                ],
                "2": [{"period": 1, "subject": "CHIN"}],
            },
            "bell_schedule": bell_reg_only,
        }
        info = get_day_info(cfg, "2026-12-07", cal=cal_data)
        self.assertTrue(info["is_compressed"])
        self.assertEqual(info["lessons"][0]["time"], "08:15-09:00")
        self.assertEqual(info["lessons"][1]["time"], "14:00-15:35")

        # At 13:30 HKT (after 12:50 but before 15:35 regular dismissal), next_school stays on today!
        hkt = timezone(timedelta(hours=8))
        nxt = find_next_school_day(cfg, now_dt=datetime(2026, 12, 7, 13, 30, tzinfo=hkt), cal=cal_data)
        self.assertEqual(nxt["delta_days"], 0)
        self.assertEqual(nxt["info"]["date"], "2026-12-07")

        emb = build_timetable_embed({"kind": "single", "heading_prefix": "📅 今天", "relative_label": "今天", "info": info}, cfg)
        self.assertTrue(any("暫按常規鐘點" in f.name for f in emb.fields))

    def test_live_lesson_status_highlight_and_2027_2028_holidays_and_9p_alignment(self) -> None:
        from hk_holidays import BELL_PRESETS, HK_PUBLIC_HOLIDAYS
        from schedule_engine import compute_live_lesson_status
        from ui_embeds import build_timetable_embed

        # 1. 2027-2028 HK statutory holidays included & hk_9p compressed dismissal matches Period 9 end
        holiday_starts = {h["start"] for h in HK_PUBLIC_HOLIDAYS}
        self.assertIn("2027-09-16", holiday_starts)
        self.assertIn("2028-01-26", holiday_starts)
        self.assertIn("2028-04-14", holiday_starts)
        p9 = BELL_PRESETS["hk_9p"]
        self.assertEqual(p9["compressed"]["dismissal_hm"], [12, 57])
        self.assertIn("12:57", p9["label"])
        self.assertTrue(p9["compressed"]["periods"]["9"].endswith("12:57"))

        # 2. Live lesson status during recess (upcoming), during class (ongoing), after school, and other day
        hkt = timezone(timedelta(hours=8))
        lessons = [
            {"period": 1, "time": "08:30-09:15", "subject": "ENG", "teacher": "T01", "room": "R301"},
            {"period": 2, "time": "09:30-10:15", "subject": "CHEM", "teacher": "T05", "room": "C.LAB"},
        ]
        st_recess = compute_live_lesson_status(
            lessons, "2026-12-07", datetime(2026, 12, 7, 9, 20, tzinfo=hkt), homeroom="R301"
        )
        self.assertIsNotNone(st_recess)
        self.assertEqual(st_recess["state"], "upcoming")
        self.assertEqual(st_recess["next_period"], 2)
        self.assertEqual(st_recess["wait_min"], 10)
        self.assertIn("C.LAB", st_recess["banner"])

        st_class = compute_live_lesson_status(
            lessons, "2026-12-07", datetime(2026, 12, 7, 9, 40, tzinfo=hkt), homeroom="R301"
        )
        self.assertEqual(st_class["state"], "ongoing")
        self.assertEqual(st_class["active_period"], 2)
        self.assertEqual(st_class["remaining_min"], 35)

        st_done = compute_live_lesson_status(
            lessons, "2026-12-07", datetime(2026, 12, 7, 16, 0, tzinfo=hkt), homeroom="R301"
        )
        self.assertEqual(st_done["state"], "finished")

        self.assertIsNone(
            compute_live_lesson_status(lessons, "2026-12-08", datetime(2026, 12, 7, 9, 20, tzinfo=hkt))
        )

        # Embed renders banner, ▶️/⏭️ row prefix, and ISO date in footer for persistent ◀️/▶️ stepping
        emb = build_timetable_embed(
            {
                "kind": "single",
                "heading_prefix": "📅 今天",
                "relative_label": "今天",
                "live_status": st_class,
                "info": {
                    "date": "2026-12-07",
                    "weekday": "週一",
                    "cycle_day": 1,
                    "calibration_applied": False,
                    "is_compressed": False,
                    "is_exam": False,
                    "is_holiday": False,
                    "is_weekend": False,
                    "events": [],
                    "lessons": lessons,
                    "tip": "",
                    "synced_at_local": "2026-12-07 08:00 HKT",
                },
            },
            {"student": {"homeroom": "R301"}, "bell_schedule": get_default_bell_schedule("hk_7p")},
        )
        self.assertIn("現正上課", emb.description or "")
        self.assertIn("▶️ `P2", emb.fields[0].value)
        self.assertIn("📅 2026-12-07", emb.footer.text or "")

    def test_expanded_subject_codes_fuzzy_lookup_and_smart_day_reminders(self) -> None:
        from hk_holidays import (
            DEFAULT_SUBJECTS,
            build_auto_day_reminders,
            is_pe_subject,
            lookup_subject_meta,
        )

        # 1. Expanded HK subject catalog & fuzzy/suffix/Chinese matching
        self.assertGreaterEqual(len(DEFAULT_SUBJECTS), 100)
        self.assertEqual(lookup_subject_meta("HE")["emoji"], "🍳")
        self.assertEqual(lookup_subject_meta("STEAM")["emoji"], "🤖")
        self.assertEqual(lookup_subject_meta("DRAMA")["emoji"], "🎭")
        self.assertEqual(lookup_subject_meta("HMSC")["emoji"], "🩺")
        self.assertEqual(lookup_subject_meta("CHEM(1)")["emoji"], "🧪")
        self.assertEqual(lookup_subject_meta("P.E.")["emoji"], "👕")
        self.assertEqual(lookup_subject_meta("視藝")["emoji"], "🎨")
        self.assertEqual(lookup_subject_meta("家政")["emoji"], "🍳")
        self.assertTrue(is_pe_subject("P.E."))
        self.assertTrue(is_pe_subject("SWIM"))
        self.assertTrue(is_pe_subject("體育"))
        self.assertFalse(is_pe_subject("ENG"))

        # 2. Smart auto reminders for Swim, Lab, VA, HE, Music, D&T, ICT computer room (capped at 3 lines)
        rem_lab_art = build_auto_day_reminders(
            [
                {"period": 1, "subject": "CHEM(1)", "room": "C.LAB"},
                {"period": 2, "subject": "VA", "room": "ART RM"},
                {"period": 3, "subject": "MUS", "room": "MUS RM"},
                {"period": 4, "subject": "HE", "room": "HE RM"},
            ]
        )
        self.assertIn("科學實驗課", rem_lab_art)
        self.assertIn("C.LAB", rem_lab_art)
        self.assertIn("視藝課", rem_lab_art)
        self.assertLessEqual(len(rem_lab_art.splitlines()), 3)

        rem_swim_ict = build_auto_day_reminders(
            [
                {"period": 1, "subject": "SWIM", "room": "POOL"},
                {"period": 2, "subject": "ICT", "room": "MMLC"},
            ]
        )
        self.assertIn("游泳課", rem_swim_ict)
        self.assertIn("電腦室課堂", rem_swim_ict)

        # 3. get_day_info dynamically falls back to smart reminders even when day_tips is empty
        cal_data = {"cycle_days": {"2026-12-07": 1}, "event_ranges": [], "synced_at_local": "ok", "live_ok": True}
        cfg = {
            "school": {"calendar_mode": "ics", "cycle_length": 6},
            "cycle_days": {"1": [{"period": 1, "subject": "DAT", "room": "DT RM"}]},
            "day_tips": {},
            "bell_schedule": get_default_bell_schedule("hk_7p"),
        }
        info = get_day_info(cfg, "2026-12-07", cal=cal_data)
        self.assertIn("設計與科技", info["tip"])

    def test_wave7_wave8_ics_i18n_calendar_and_engine_regressions(self) -> None:
        from calendar_parser import validate_calendar_json_with_weekday_crosscheck
        from i18n import normalize_lang, to_zh_hans
        from ics_utils import _build_event_ranges, _extract_cycle_days_from_events, parse_ics_events
        from schedule_engine import compact_lesson_chain, parse_flexible_date

        # ICS: RRULE + EXDATE + DURATION + strong_dates priority
        ics_txt = "\r\n".join(
            [
                "BEGIN:VCALENDAR",
                "VERSION:2.0",
                "BEGIN:VEVENT",
                "UID:ev-rrule-1",
                "DTSTART;VALUE=DATE:20260901",
                "DURATION:P1D",
                "RRULE:FREQ=DAILY;COUNT=4",
                "EXDATE;VALUE=DATE:20260903",
                "SUMMARY:Day 1",
                "END:VEVENT",
                "BEGIN:VEVENT",
                "UID:ev-fallback",
                "DTSTART;VALUE=DATE:20260901",
                "DTEND;VALUE=DATE:20260902",
                "SUMMARY:School Event",
                "END:VEVENT",
                "END:VCALENDAR",
            ]
        )
        events = parse_ics_events(ics_txt, min_date_iso="2026-08-01")
        cycle_map = _extract_cycle_days_from_events(events)
        ev_ranges = _build_event_ranges(events)
        self.assertEqual(cycle_map.get("2026-09-01"), 1)
        self.assertEqual(cycle_map.get("2026-09-02"), 1)
        self.assertNotIn("2026-09-03", cycle_map)
        self.assertEqual(cycle_map.get("2026-09-04"), 1)
        self.assertTrue(len(ev_ranges) >= 1)

        # i18n protections & zh-chs normalization
        self.assertEqual(normalize_lang("zh-chs"), "zh-Hans")
        self.assertEqual(normalize_lang("简体中文"), "zh-Hans")
        self.assertIn("著名", to_zh_hans("著名的作者與著作"))
        self.assertIn("回复", to_zh_hans("回覆訊息"))

        # calendar_parser strict cycle_length & odd_even Day A rejection
        self.assertFalse(
            validate_calendar_json_with_weekday_crosscheck(
                '{"school_name":"EX","academic_year":"2026-27","calendar_mode":"offline","cycle_length":0}'
            )["ok"]
        )
        self.assertFalse(
            validate_calendar_json_with_weekday_crosscheck(
                '{"school_name":"EX","academic_year":"2026-27","calendar_mode":"offline","cycle_length":false}'
            )["ok"]
        )
        self.assertFalse(
            validate_calendar_json_with_weekday_crosscheck(
                '{"school_name":"EX","academic_year":"2026-27","calendar_mode":"odd_even","cycle_days":{"2026-09-01":"Day A"}}'
            )["ok"]
        )

        # schedule_engine dot dates & non-consecutive compact_lesson_chain
        self.assertEqual(parse_flexible_date("2026.9.2").isoformat(), "2026-09-02")
        chain = compact_lesson_chain(
            [
                {"period": 1, "subject": "PE", "room": "GYM"},
                {"period": 3, "subject": "PE", "room": "GYM"},
            ],
            {},
        )
        self.assertNotIn("×2", chain)
        self.assertEqual(chain.count("PE"), 2)

        # MM-DD Dec query for '07-05' maps to upcoming July 2027 (not past July 2026)
        from schedule_engine import build_user_schedule_payload
        from db import TimetableDB
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            tdb = TimetableDB(f"{tmpdir}/test.db")
            try:
                tdb.upsert_school(
                    school_key="mmdd-sch",
                    name="MMDD School",
                    short_name="MS",
                    calendar_mode="weekly",
                    cycle_length=5,
                )
                tdb.upsert_user("u_mmdd", school_key="mmdd-sch", class_name="P4A", cycle_days={"1": [{"period": 1, "subject": "CHIN"}]})
                hkt = timezone(timedelta(hours=8))
                p_dec, _ = build_user_schedule_payload(
                    tdb, "u_mmdd", mode="next_school", custom="07-05", now_dt=datetime(2026, 12, 14, 10, 0, tzinfo=hkt)
                )
                self.assertEqual(p_dec["info"]["date"], "2027-07-05")
            finally:
                tdb.close()

    def test_wave9_ics_rrule_vtimezone_demo_key_range_dates_and_bounds(self) -> None:
        from ics_utils import (
            _MULTI_CYCLE_RANGE_RE,
            _expand_rrule_dates,
            _parse_ics_duration_days,
            _resolve_source_tz,
            make_school_key,
            parse_ics_events,
        )
        from calendar_parser import validate_calendar_json_with_weekday_crosscheck
        from schedule_engine import compute_live_lesson_status, parse_date_ranges_text
        from i18n import localize_event_text, to_zh_hans

        # 1. Reserved prefix check blocks bare 'demo' slug
        self.assertTrue(make_school_key("https://demo.香港/").startswith("sch-demo-"))

        # 2. _MULTI_CYCLE_RANGE_RE does not falsely drop assembly time / floor labels
        self.assertIsNone(_MULTI_CYCLE_RANGE_RE.search("Day 1 - 8:30 Assembly"))
        self.assertIsNone(_MULTI_CYCLE_RANGE_RE.search("Day 3 - 4/F Hall"))
        self.assertIsNotNone(_MULTI_CYCLE_RANGE_RE.search("Day 1 - 3"))

        # 3. Duration supports +P3D and cross-midnight timed spans
        self.assertEqual(_parse_ics_duration_days("+P3D", is_all_day=True), 3)
        self.assertEqual(_parse_ics_duration_days("PT4H", is_all_day=False, start_time_sec=22 * 3600), 2)
        self.assertEqual(_parse_ics_duration_days("P1D", is_all_day=False, start_time_sec=9 * 3600), 2)

        # 4. IANA ZoneInfo takes precedence over static VTIMEZONE offset map
        tz_ny = _resolve_source_tz("America/New_York", {"AMERICA/NEW_YORK": timezone(timedelta(hours=12))})
        self.assertEqual(str(tz_ny), "America/New_York")

        # 5. RRULE: MONTHLY with huge interval (divmod fast), BYDAY=1FR, WEEKLY WKST=SU, DAILY BYDAY, RDATE & THISANDFUTURE
        m_dates = _expand_rrule_dates(date(2026, 9, 1), "FREQ=MONTHLY;INTERVAL=12000", date(2026, 9, 1), date(2026, 12, 31))
        self.assertEqual(m_dates, [date(2026, 9, 1)])
        fri_dates = _expand_rrule_dates(date(2026, 9, 1), "FREQ=MONTHLY;BYDAY=1FR", date(2026, 9, 1), date(2026, 10, 31))
        self.assertEqual(fri_dates, [date(2026, 9, 4), date(2026, 10, 2)])
        wk_dates = _expand_rrule_dates(date(2026, 9, 6), "FREQ=WEEKLY;INTERVAL=2;WKST=SU;BYDAY=SU,MO", date(2026, 9, 1), date(2026, 9, 30))
        self.assertIn(date(2026, 9, 7), wk_dates)
        self.assertNotIn(date(2026, 9, 14), wk_dates)
        # COUNT before win_start does not clamp at 400
        cnt_dates = _expand_rrule_dates(date(2025, 1, 1), "FREQ=DAILY;COUNT=420", date(2026, 2, 1), date(2026, 3, 1))
        self.assertTrue(cnt_dates)

        # 6. parse_ics_events handles RDATE & RECURRENCE-ID;RANGE=THISANDFUTURE
        ics_txt = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:u1\r\nDTSTART;VALUE=DATE:20260901\r\nRRULE:FREQ=DAILY;COUNT=5\r\n"
            "RDATE;VALUE=DATE:20260910\r\nSUMMARY:Master\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:u1\r\nRECURRENCE-ID;VALUE=DATE;RANGE=THISANDFUTURE:20260903\r\n"
            "DTSTART;VALUE=DATE:20260903\r\nSUMMARY:Updated\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        parsed_ev = parse_ics_events(ics_txt, min_date_iso="2026-09-01")
        self.assertEqual(
            [(e["start"], e["summary"]) for e in parsed_ev],
            [
                ("2026-09-01", "Master"),
                ("2026-09-02", "Master"),
                ("2026-09-03", "Updated"),
                ("2026-09-04", "Updated"),
                ("2026-09-05", "Updated"),
                ("2026-09-10", "Updated"),
            ],
        )

        # 7. parse_date_ranges_text strict mode catches '2026-12-21, 12-25'
        with self.assertRaises(ValueError):
            parse_date_ranges_text("2026-12-21, 12-25", strict=True)

        # 8. calendar_parser rejects 9999-00 / 0000-01 and survives 9999-12-31 holiday end
        self.assertFalse(validate_calendar_json_with_weekday_crosscheck('{"school_name":"EX","academic_year":"9999-00","holidays":["2026-09-01"]}')["ok"])
        self.assertFalse(validate_calendar_json_with_weekday_crosscheck('{"school_name":"EX","academic_year":"0000-01","holidays":["2026-09-01"]}')["ok"])
        ok_max = validate_calendar_json_with_weekday_crosscheck('{"school_name":"EX","academic_year":"2026-27","holidays":[{"start":"9999-12-30","end":"9999-12-31","label":"Max"}]}')
        self.assertTrue(ok_max["ok"], ok_max.get("error"))

        # 9. compute_live_lesson_status returns 'before' within 90 min before Period 1
        hkt = timezone(timedelta(hours=8))
        ls = compute_live_lesson_status(
            [{"period": 1, "time": "08:30-09:15", "subject": "ENG", "room": "R301"}],
            "2026-12-07",
            datetime(2026, 12, 7, 8, 0, tzinfo=hkt),
        )
        self.assertEqual(ls["state"], "before")

        # 10. i18n fixes: venue-only parens & 下拉表格 & 佈/佔
        self.assertEqual(localize_event_text("中四級考試 (Hall)", "en"), "中四級考試 (Hall)")
        self.assertEqual(to_zh_hans("下拉表格"), "下拉表格")
        self.assertIn("布", to_zh_hans("發佈"))
        self.assertIn("占", to_zh_hans("佔用"))


if __name__ == "__main__":
    unittest.main()
