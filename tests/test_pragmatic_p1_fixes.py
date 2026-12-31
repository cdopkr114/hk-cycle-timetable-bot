"""Regression tests for pragmatic P1 fixes across HK calendars, live status, PDF parsing, and Google Calendar links."""
from __future__ import annotations

import base64
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from calendar_discovery import discover_school_ics
from ics_utils import _classify_event_tags
from schedule_engine import _build_payload_with_cal, compute_offline_cycle_day
from ssrf_guard import FetchBlockedError, SafeFetchResult, validate_public_https_url
from timetable_parser import parse_timetable_tables

HKT = ZoneInfo("Asia/Hong_Kong")


class PragmaticP1FixesTests(unittest.TestCase):
    # ---------- P1-1: HK Chinese holidays, staff development, day-after & Uniform Test ----------
    def test_hk_chinese_holidays_development_days_and_uniform_tests_classified(self) -> None:
        holiday_titles = [
            "元旦",
            "一月一日",
            "The first day of January",
            "農曆年初一",
            "农历年初二",
            "耶穌受難節",
            "耶穌受難節翌日",
            "復活節星期一",
            "清明節",
            "勞動節",
            "佛誕",
            "佛誕翌日",
            "端午節",
            "香港特別行政區成立紀念日",
            "國慶日",
            "重陽節",
            "重陽節翌日",
            "聖誕節",
            "聖誕節後第一個周日",
            "教師專業發展日",
            "教職員發展日",
            "Teacher Development Day",
            "Teachers' Development Day",
            "家長日翌日",
            "陸運會翌日",
            "水運會翌日",
            "開放日翌日",
            "校慶翌日",
        ]
        for title in holiday_titles:
            with self.subTest(holiday=title):
                self.assertIn("holiday", _classify_event_tags(title))

        exam_titles = [
            "統一測驗",
            "统一测验",
            "Uniform Test",
            "S4 Uniform Tests",
            "測驗周",
        ]
        for title in exam_titles:
            with self.subTest(exam=title):
                self.assertIn("exam", _classify_event_tags(title))

        non_holiday_events = [
            "聖誕節聯歡",
            "聖誕節前夕",
            "國慶日升旗禮",
            "復活節崇拜",
            "中秋節",
            "教師專業發展日（照常上課）",
        ]
        for title in non_holiday_events:
            with self.subTest(non_holiday=title):
                self.assertNotIn("holiday", _classify_event_tags(title))

        non_exam_events = [
            "Uniform Test Timetable",
            "統一測驗時間表",
            "統一測驗（照常上課）",
        ]
        for title in non_exam_events:
            with self.subTest(non_exam=title):
                self.assertNotIn("exam", _classify_event_tags(title))

    def test_ics_events_staff_dev_and_uniform_test_pause_offline_cycle_count(self) -> None:
        off_cfg = {
            "cycle_length": 6,
            "anchor_date": "2026-09-07",  # Mon -> Day 1
            "anchor_day": 1,
            "use_hk_holidays": False,
        }
        ics_events = [
            {
                "start": "2026-09-08",
                "end": "2026-09-08",
                "summary": "教師專業發展日",
                "tags": _classify_event_tags("教師專業發展日"),
            },
            {
                "start": "2026-09-09",
                "end": "2026-09-09",
                "summary": "Uniform Test",
                "tags": _classify_event_tags("Uniform Test"),
            },
        ]
        from datetime import date

        d_dev, _, tags_dev = compute_offline_cycle_day(date(2026, 9, 8), off_cfg, ics_events=ics_events)
        d_ut, _, tags_ut = compute_offline_cycle_day(date(2026, 9, 9), off_cfg, ics_events=ics_events)
        d_next, _, _ = compute_offline_cycle_day(date(2026, 9, 10), off_cfg, ics_events=ics_events)
        self.assertIsNone(d_dev)
        self.assertIn("holiday", tags_dev)
        self.assertIsNone(d_ut)
        self.assertIn("exam", tags_ut)
        self.assertEqual(d_next, 2)

    # ---------- P1-2: Compressed day without compressed bells must not fake live countdown ----------
    def test_compressed_day_without_compressed_bells_suppresses_fake_live_status(self) -> None:
        config = {
            "language": "zh-Hant",
            "school": {
                "name": "香港示例啟明中學",
                "calendar_mode": "offline",
                "cycle_length": 6,
                "offline_config": {
                    "cycle_length": 6,
                    "anchor_date": "2026-12-07",
                    "anchor_day": 1,
                    "compressed": [{"start": "2026-12-07", "end": "2026-12-07", "label": "壓縮時間表"}],
                },
            },
            "bell_schedule": {
                "regular": {
                    "dismissal_hm": [15, 35],
                    "periods": {
                        "1": "08:30-09:15",
                        "2": "09:30-10:15",
                        "6": "14:00-14:45",
                    },
                },
                "compressed": {},
            },
            "cycle_days": {
                "1": [
                    {"period": 1, "subject": "CHIN", "room": "R301"},
                    {"period": 2, "subject": "ENG", "room": "R301"},
                    {"period": 6, "subject": "MATH", "room": "R301"},
                ]
            },
        }
        now_dt = datetime(2026, 12, 7, 14, 15, tzinfo=HKT)
        for mode in ("next_school", "today"):
            with self.subTest(mode=mode):
                payload = _build_payload_with_cal(config, {}, mode=mode, now_dt=now_dt)
                self.assertTrue(payload["info"]["is_compressed"])
                self.assertFalse(payload["info"]["compressed_times_set"])
                self.assertIsNone(payload["live_status"])
                self.assertEqual(payload["relative_label"], "今天")

        # Once real compressed bells are configured, live status resumes normally.
        config_with_cmp = {
            **config,
            "bell_schedule": {
                **config["bell_schedule"],
                "compressed": {
                    "dismissal_hm": [12, 50],
                    "periods": {
                        "1": "08:15-08:50",
                        "2": "08:50-09:25",
                        "6": "11:40-12:15",
                    },
                },
            },
        }
        payload_cmp = _build_payload_with_cal(config_with_cmp, {}, mode="today", now_dt=datetime(2026, 12, 7, 11, 50, tzinfo=HKT))
        self.assertTrue(payload_cmp["info"]["compressed_times_set"])
        self.assertIsNotNone(payload_cmp["live_status"])
        self.assertEqual(payload_cmp["live_status"]["active_period"], 6)

    # ---------- P1-3: HK standard PDF pre-P1 homeroom/reading/P0 and break rows ----------
    def test_pdf_skips_hk_homeroom_reading_recess_and_p0_banners(self) -> None:
        cases = [
            (
                "homeroom_before_p1_and_breaks",
                [
                    ["節次", "Day 1", "Day 2", "Day 3"],
                    ["08:00-08:20", "班主任課", "班主任課", "班主任課"],
                    ["1\n08:20-09:00", "CHIN", "ENG", "MATH"],
                    ["09:00-09:15", "小休", "小休", "小休"],
                    ["2\n09:15-09:55", "ENG", "MATH", "CHIN"],
                    ["12:30-13:30", "午休", "午休", "午休"],
                    ["3\n13:30-14:10", "MATH", "CHIN", "ENG"],
                ],
            ),
            (
                "english_class_period_and_morning_reading",
                [
                    ["Period", "Day 1", "Day 2", "Day 3"],
                    ["08:00-08:15", "Class Period", "Class Period", "Class Period"],
                    ["08:15-08:30", "Morning Reading", "Morning Reading", "Morning Reading"],
                    ["P1 08:30-09:10", "CHIN", "ENG", "MATH"],
                    ["P2 09:10-09:50", "ENG", "MATH", "CHIN"],
                ],
            ),
            (
                "explicit_p0_assembly_or_prayer",
                [
                    ["Period", "Day 1", "Day 2", "Day 3"],
                    ["P0\n08:00-08:20", "早會", "早會", "早會"],
                    ["P1\n08:20-09:00", "CHIN", "ENG", "MATH"],
                    ["P2\n09:00-09:40", "ENG", "MATH", "CHIN"],
                ],
            ),
            (
                "unlabelled_uniform_prayer_banner_before_explicit_p1",
                [
                    ["Period", "Day 1", "Day 2", "Day 3"],
                    ["08:00-08:20", "早禱", "早禱", "早禱"],
                    ["1 08:20-09:00", "CHIN", "ENG", "MATH"],
                    ["2 09:00-09:40", "ENG", "MATH", "CHIN"],
                ],
            ),
        ]
        for name, table in cases:
            with self.subTest(case=name):
                res = parse_timetable_tables([table], strict_periods=True)
                self.assertTrue(res["ok"], res.get("error"))
                d1 = res["template"]["grid"]["1"]
                self.assertEqual([x["subject"] for x in d1[:2]], ["CHIN", "ENG"])
                self.assertEqual([x["period"] for x in d1[:2]], [1, 2])

        # Real invalid periods (P17, P0 with real lessons, P0-2) must still be rejected in strict mode.
        for bad_label, cells in [
            ("P17 16:00-16:40", ["CHIN", "ENG", "MATH"]),
            ("P0 08:00-08:40", ["CHIN", "ENG", "MATH"]),
            ("P0-2 08:00-09:00", ["早會", "早會", "早會"]),
        ]:
            with self.subTest(bad=bad_label):
                bad_table = [
                    ["Period", "Day 1", "Day 2", "Day 3"],
                    [bad_label, *cells],
                    ["P1 08:40-09:20", "MATH", "CHIN", "ENG"],
                ]
                res_bad = parse_timetable_tables([bad_table], strict_periods=True)
                self.assertFalse(res_bad["ok"])

    # ---------- P1-4: Direct Google Calendar ?cid= share link bypasses login redirect ----------
    def test_google_calendar_cid_share_link_probes_public_ics_without_hitting_login_page(self) -> None:
        cal_id = "example_school_cycle@group.calendar.google.com"
        cid_b64 = base64.b64encode(cal_id.encode("utf-8")).decode("ascii")
        share_url = f"https://calendar.google.com/calendar/r?cid={cid_b64}"
        expected_ics_url = (
            "https://calendar.google.com/calendar/ical/"
            "example_school_cycle%40group.calendar.google.com/public/basic.ics"
        )
        ics_body = (
            "BEGIN:VCALENDAR\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260907\nDTEND;VALUE=DATE:20260908\nSUMMARY:Day 1\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20260908\nDTEND;VALUE=DATE:20260909\nSUMMARY:Day 2\nEND:VEVENT\n"
            "END:VCALENDAR\n"
        )
        fetched_urls: list[str] = []

        def fake_fetch(url: str, **kwargs: object) -> SafeFetchResult:
            fetched_urls.append(url)
            if url == share_url:
                raise FetchBlockedError("login_wall", "redirected to accounts.google.com")
            if url == expected_ics_url:
                return SafeFetchResult(url, 200, "text/calendar", ics_body)
            raise AssertionError(f"Unexpected URL fetched: {url}")

        res = discover_school_ics(
            share_url,
            fetch=fake_fetch,
            validate=validate_public_https_url,
        )
        self.assertEqual(fetched_urls, [expected_ics_url])
        self.assertEqual(res["source_type"], "ics_cycle")
        self.assertEqual(res["cycle_ics_url"], expected_ics_url)
        self.assertEqual(res["cycle_days_count"], 2)

        # Opt-out exclusion must still block Google Calendar links before any fetch.
        with self.assertRaises(FetchBlockedError) as ctx:
            discover_school_ics(
                share_url,
                fetch=fake_fetch,
                validate=validate_public_https_url,
                is_excluded=lambda u: "calendar.google.com" in u,
            )
        self.assertEqual(ctx.exception.reason_code, "opt_out")


if __name__ == "__main__":
    unittest.main()
