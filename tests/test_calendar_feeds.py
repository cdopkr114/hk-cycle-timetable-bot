"""Public calendar refresh behavior. All network access is simulated."""

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from db import TimetableDB
from schedule_engine import sync_calendar, sync_school_calendar
from ssrf_guard import FetchBlockedError, SafeFetchResult


def feed(*summaries):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0"]
    for summary in summaries:
        lines.extend(["BEGIN:VEVENT", "DTSTART;VALUE=DATE:20261207", f"SUMMARY:{summary}", "END:VEVENT"])
    lines.append("END:VCALENDAR")
    return SafeFetchResult("https://example.org/c.ics", 200, "text/calendar", "\r\n".join(lines))


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="s", calendar_mode="ics", cycle_ics_url="https://example.org/c.ics")
        self.old = {"start": "2026-12-07", "end": "2026-12-07", "summary": "Holiday", "tags": ["holiday"]}
        self.db.update_school_cache("s", cycle_days={"2026-12-07": 2}, event_ranges=[self.old],
                                    synced_at_ts=1.0, synced_at_local="old")

    def test_calendar_with_no_cycle_days_keeps_last_good_timestamp(self):
        with patch("schedule_engine.safe_fetch_text", return_value=feed("Awards Day")):
            result = sync_school_calendar(self.db, "s", force=True)
        self.assertFalse(result["live_ok"])
        self.assertEqual(self.db.get_school("s")["synced_at_ts"], 1.0)
        self.assertEqual(result["cycle_days"], {"2026-12-07": 2})
        self.assertEqual(result["event_ranges"], [self.old])

    def test_successful_refresh_removes_deleted_inline_holidays(self):
        with patch("schedule_engine.safe_fetch_text", return_value=feed("Day 4")):
            result = sync_school_calendar(self.db, "s", force=True)
        self.assertTrue(result["live_ok"])
        self.assertEqual(result["event_ranges"], [])
        self.assertEqual(self.db.get_school("s")["cache_events"], [])

    def test_empty_events_feed_is_cached_and_incomplete_document_is_not(self):
        self.db.upsert_school(school_key="wk", calendar_mode="weekly", events_ics_url="https://example.org/e.ics")
        with patch("schedule_engine.safe_fetch_text", return_value=feed()) as fetch:
            self.assertTrue(sync_school_calendar(self.db, "wk")["live_ok"])
            self.assertTrue(sync_school_calendar(self.db, "wk")["live_ok"])
            self.assertEqual(fetch.call_count, 1)
        broken = SafeFetchResult("https://example.org/c.ics", 200, "text/calendar",
                                 feed("Day 5").body.split("END:VCALENDAR")[0])
        with patch("schedule_engine.safe_fetch_text", return_value=broken):
            self.assertFalse(sync_school_calendar(self.db, "s", force=True)["live_ok"])

    def test_change_of_source_invalidates_old_days_and_events(self):
        self.db.upsert_school(school_key="s", calendar_mode="ics", cycle_ics_url="https://example.org/new.ics")
        row = self.db.get_school("s")
        self.assertFalse(row["synced_at_ts"])
        self.assertEqual(row["cache_cycle_days"], {})
        self.assertEqual(row["cache_events"], [])

    def test_partial_refresh_records_a_warning_and_preserves_known_events(self):
        self.db.upsert_school(school_key="s", calendar_mode="ics", events_ics_url="https://example.org/e.ics")
        self.db.update_school_cache("s", cycle_days={"2026-12-07": 2}, event_ranges=[self.old],
                                    external_events=[self.old], synced_at_ts=1.0, synced_at_local="old")
        with patch("schedule_engine.safe_fetch_text", side_effect=[feed("Day 3"), FetchBlockedError("timeout", "timeout")]):
            res = sync_school_calendar(self.db, "s", force=True, lang="en")
        self.assertTrue(res["live_ok"])
        self.assertTrue(res["last_error"])
        self.assertEqual(res["event_ranges"], [self.old])
        self.assertEqual(res["cycle_days"], {"2026-12-07": 3})

    def test_late_network_response_cannot_overwrite_a_newer_cache(self):
        def replace_before_return(*args, **kwargs):
            self.db.update_school_cache("s", cycle_days={"2026-12-07": 6}, event_ranges=[],
                                        synced_at_ts=9999999999.0, synced_at_local="new")
            return feed("Day 1")
        with patch("schedule_engine.safe_fetch_text", side_effect=replace_before_return):
            res = sync_school_calendar(self.db, "s")
        self.assertEqual(res["cycle_days"], {"2026-12-07": 6})
        self.assertEqual(self.db.get_school("s")["cache_cycle_days"], res["cycle_days"])

    def test_concurrent_lookup_fetches_only_once_and_does_not_lock_other_profiles(self):
        started = threading.Event()
        release = threading.Event()

        def mock_fetch(*args, **kwargs):
            started.set()
            release.wait(2)
            return feed("Day 1")

        with patch("schedule_engine.safe_fetch_text", side_effect=mock_fetch) as fetch, ThreadPoolExecutor(2) as pool:
            one = pool.submit(sync_school_calendar, self.db, "s")
            self.assertTrue(started.wait(2))
            two = pool.submit(sync_school_calendar, self.db, "s")
            self.db.upsert_user("other", class_name="4A")
            release.set()
            self.assertEqual(one.result()["cycle_days"], two.result()["cycle_days"])
            self.assertEqual(fetch.call_count, 1)

    def test_legacy_cache_is_never_reused_across_different_school_sources(self):
        a = {"school": {"cycle_ics_url": "https://example.org/a.ics"}}
        b = {"school": {"cycle_ics_url": "https://example.org/b.ics"}}
        with tempfile.TemporaryDirectory() as tmp, patch("schedule_engine.CACHE_PATH", Path(tmp) / "cache.json"):
            with patch("schedule_engine.safe_fetch_text", side_effect=[feed("Day 1"), feed("Day 2")]) as fetch:
                self.assertEqual(sync_calendar(a)["cycle_days"]["2026-12-07"], 1)
                self.assertEqual(sync_calendar(b)["cycle_days"]["2026-12-07"], 2)
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(sync_calendar({})["cycle_days"], {})
