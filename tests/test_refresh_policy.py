import io
import json
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from db import TimetableDB
from refresh_policy import RefreshBackoff
from ssrf_guard import FetchBlockedError
from schedule_engine import sync_school_calendar
from tests.test_calendar_feeds import feed


class RefreshPolicyTests(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        for key in ("one", "two"):
            self.db.upsert_school(school_key=key, cycle_ics_url="https://example.org/a.ics")

    def test_cached_error_translates_by_code_without_persisting_transport_text(self):
        failure = FetchBlockedError("timeout", "arbitrary details from a server")
        with patch("schedule_engine.safe_fetch_text", side_effect=failure) as fetch:
            first = sync_school_calendar(self.db, "one", lang="en")
            translated = sync_school_calendar(self.db, "one", lang="zh-Hant")
        fetch.assert_called_once()
        self.assertIn("timed out", first["last_error"])
        self.assertIn("逾時", translated["last_error"])
        self.assertEqual(self.db.get_school("one")["last_error"], "feed:timeout")

    def test_outage_and_recovery(self):
        with patch("schedule_engine.safe_fetch_text", side_effect=TimeoutError("secret detail")) as fetch, \
                patch("refresh_policy.monotonic", return_value=0) as clock, redirect_stderr(io.StringIO()) as log:
            for _ in range(10):
                self.assertFalse(sync_school_calendar(self.db, "one")["live_ok"])
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(json.loads(log.getvalue())["retry_seconds"], 60)
            self.assertNotIn("secret", log.getvalue())
            clock.return_value = 60
            sync_school_calendar(self.db, "one")
            clock.return_value = 179
            sync_school_calendar(self.db, "two")
            sync_school_calendar(self.db, "one")
            self.assertEqual(fetch.call_count, 3)
            fetch.side_effect = None
            fetch.return_value = feed("Day 4")
            self.assertTrue(sync_school_calendar(self.db, "one", force=True)["live_ok"])
            self.assertFalse(self.db.refresh_backoff.waiting("one"))
            self.assertTrue(self.db.refresh_backoff.waiting("two"))
            self.db.upsert_school(school_key="two", cycle_ics_url="https://example.org/b.ics")
            self.assertTrue(sync_school_calendar(self.db, "two")["live_ok"])
            self.assertEqual(fetch.call_count, 5)

    def test_failed_feed_preserves_old_card_and_timestamp(self):
        self.db.update_school_cache("one", cycle_days={"2026-12-07": 5}, event_ranges=[],
                                    synced_at_ts=1, synced_at_local="old")
        with patch("schedule_engine.safe_fetch_text", side_effect=TimeoutError()) as fetch:
            for _ in range(2):
                result = sync_school_calendar(self.db, "one", lang="en")
                self.assertIn("Cached", result["synced_at_local"])
                self.assertEqual(result["cycle_days"], {"2026-12-07": 5})
                self.assertEqual(result["synced_at_ts"], 1)
            fetch.assert_called_once()

    def test_delay_is_bounded_and_resets(self):
        state = RefreshBackoff()
        self.assertEqual([state.failed("a") for _ in range(6)], [60, 120, 240, 480, 900, 900])
        state.reset("a")
        self.assertEqual(state.failed("a"), 60)
