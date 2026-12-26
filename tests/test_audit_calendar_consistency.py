"""Fresh and cached calendar results must use the same school settings."""
import unittest
from datetime import datetime
from unittest.mock import patch

from db import TimetableDB
from schedule_engine import build_user_schedule_payload, get_tz, sync_school_calendar
from tests.test_r4_engine_sync_packs import _ics_feed


class CalendarConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.school = dict(school_key="s", calendar_mode="hybrid", cycle_length=6,
                           offline_config={"anchor_date": "2026-09-07", "anchor_day": 6,
                                           "cycle_length": 6, "use_hk_holidays": False})
        self.now = datetime(2026, 9, 8, 21, 0, tzinfo=get_tz())

    def bind(self, **urls):
        self.db.upsert_school(**self.school, **urls)
        self.db.upsert_user(100, school_key="s", cycle_days={
            str(i): [{"period": 1, "subject": f"CODE{i}"}] for i in range(1, 8)
        })

    def assert_first_read_matches_cached(self, **kwargs):
        self.bind(cycle_ics_url="https://example.org/c.ics")
        feed = _ics_feed(("20260907", "Day 6"), ("20260908", "Day 7"))
        with patch("schedule_engine.safe_fetch_text", return_value=feed) as fetch:
            first, config = build_user_schedule_payload(self.db, 100, now_dt=self.now, **kwargs)
            second, _ = build_user_schedule_payload(self.db, 100, now_dt=self.now, custom="2026-09-09")
        fetch.assert_called_once()
        self.assertEqual(second["info"]["cycle_day"], 1)
        self.assertEqual(first["info"]["cycle_day"], second["info"]["cycle_day"])
        self.assertEqual(first["info"]["lessons"][0]["subject"], "CODE1")
        self.assertEqual(config["school"]["cycle_length"], 7)

    def test_auto_refresh_expands_length_on_first_card(self):
        self.assert_first_read_matches_cached(custom="2026-09-09")

    def test_manual_refresh_expands_length_on_first_card(self):
        self.assert_first_read_matches_cached(mode="refresh")

    def static_cycle(self):
        self.bind(events_ics_url="https://example.org/events.ics")
        self.db.update_school_cache("s", cycle_days={"2026-09-07": 4}, event_ranges=[],
                                    synced_at_ts=0, synced_at_local="pack-import")

    def test_refreshing_events_preserves_explicit_days_in_hybrid_pack(self):
        self.static_cycle()
        feed = _ics_feed(("20260907", "Science Fair"))
        with patch("schedule_engine.safe_fetch_text", return_value=feed):
            payload, _ = build_user_schedule_payload(self.db, 100, custom="2026-09-07")
        self.assertEqual(payload["info"]["cycle_day"], 4)
        self.assertEqual(self.db.get_school("s")["cache_cycle_days"], {"2026-09-07": 4})
        self.assertTrue(payload["info"]["live_ok"])
        self.assertIn("Science Fair", payload["info"]["events"])

    def test_changing_only_events_url_does_not_remove_static_days(self):
        self.static_cycle()
        row = self.db.upsert_school(**self.school, events_ics_url="https://example.org/new.ics")
        self.assertEqual(row["cache_cycle_days"], {"2026-09-07": 4})
        self.assertEqual(row["synced_at_ts"], 0)

    def test_static_days_do_not_hide_failed_event_refresh(self):
        self.static_cycle()
        with patch("schedule_engine.safe_fetch_text", side_effect=OSError("event unavailable")):
            cal = sync_school_calendar(self.db, "s", force=True, lang="en")
        self.assertFalse(cal["live_ok"])
        self.assertIn("event unavailable", cal["last_error"])
        self.assertEqual(cal["cycle_days"], {"2026-09-07": 4})

    def test_removing_cycle_source_drops_its_old_feed_days(self):
        self.bind(cycle_ics_url="https://example.org/c.ics")
        self.db.update_school_cache("s", cycle_days={"2026-09-07": 4}, event_ranges=[],
                                    synced_at_ts=1, synced_at_local="cached")
        row = self.db.upsert_school(**self.school, cycle_ics_url="", events_ics_url="https://example.org/e.ics")
        self.assertEqual(row["cache_cycle_days"], {})
