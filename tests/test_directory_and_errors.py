"""Simulated public feeds, directory updates and private error diagnostics."""

import gzip
import io
import unittest
import urllib.request
import zlib
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import scan_hk_schools as directory
from bot import TimetableBotClient
from db import CooldownManager, TimetableDB
from schedule_engine import discover_school_ics
from ssrf_guard import FetchBlockedError, SafeFetchResult, _decompress_bounded, _SafeRedirectHandler, safe_fetch_text
from ui_setup_common import handle_ui_error


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_ui_and_slash_errors_do_not_log_exception_text(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        client = TimetableBotClient(db=db, cooldowns=CooldownManager())
        self.addAsyncCleanup(client.close)
        interaction = SimpleNamespace(response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock()))
        marker = "sensitive-private-lesson-id"
        try:
            raise RuntimeError(marker)
        except RuntimeError as err:
            with self.assertLogs("ui_setup_common") as messages, redirect_stderr(io.StringIO()) as stderr:
                first = await handle_ui_error(db, interaction, err)
                second = await client._on_app_command_error(interaction, err)
        combined = "".join(messages.output) + stderr.getvalue()
        self.assertIn(first, combined)
        self.assertIn(second, combined)
        self.assertIn("RuntimeError", combined)
        self.assertNotIn(marker, combined)
        self.assertNotIn(marker, str(interaction.response.send_message.await_args_list))


class SourceTests(unittest.TestCase):
    def test_incomplete_streams_are_not_treated_as_complete_calendars(self):
        for enc, raw in (("gzip", gzip.compress(b"partial")), ("deflate", zlib.compress(b"partial"))):
            with self.subTest(enc=enc):
                with self.assertRaises(FetchBlockedError):
                    _decompress_bounded(raw[:-1], enc, 512)
                self.assertEqual(_decompress_bounded(raw, enc, 512), b"partial")

    def test_discovery_rejects_truncated_feed(self):
        ics = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART:20990907\nSUMMARY:Day 1\nEND:VEVENT"
        fake = SafeFetchResult("https://example.org/c.ics", 200, "text/calendar", ics)
        with patch("schedule_engine.validate_public_https_url"), patch("schedule_engine.safe_fetch_text", return_value=fake):
            with self.assertRaises(ValueError):
                discover_school_ics(fake.final_url)

    def test_opt_out_covers_direct_requests_and_redirects_before_dns(self):
        school = "https://example.org"
        with patch("ssrf_guard.validate_public_https_url") as validate:
            with self.assertRaises(FetchBlockedError):
                safe_fetch_text(school, is_excluded=lambda url: True)
            handler = _SafeRedirectHandler(is_excluded=lambda url: url.startswith(school))
            with self.assertRaises(FetchBlockedError):
                handler.redirect_request(urllib.request.Request("https://example.net/"), Mock(), 302, "", {}, school)
        validate.assert_not_called()

    def test_opt_out_canonicalizes_host_and_skips_subdomains(self):
        hosts = {directory._normalize_opt_out_host("www.EXAMPLE.org.:443")}
        self.assertTrue(directory._host_is_opted_out("https://school.example.org/cal", hosts))
        self.assertFalse(directory._host_is_opted_out("https://notexample.org/", hosts))
        with patch("scan_hk_schools.discover_school_ics") as discover:
            directory._probe_one({"url": "https://example.org"}, opt_out_hosts=hosts)
        discover.assert_not_called()


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.entry = dict(url="https://example.org", host="example.org", level="SECONDARY", en_name="Example")
        self.info = dict(school_key="example", calendar_page_url="https://example.org/calendar",
                         cycle_ics_url="https://example.org/c.ics", events_ics_url="", cycle_length=7,
                         cycle_days={"2099-09-01": 1}, event_ranges=[])

    def test_directory_registration_does_not_promote_private_config(self):
        self.db.upsert_school(school_key="example", name="Student", short_name="ST", calendar_mode="ics",
                              calendar_page_url="https://example.org", cycle_ics_url=self.info["cycle_ics_url"],
                              offline_config={"user_submitted_ics": True, "holidays": [{"label": "Personal"}]})
        key = directory._save_discovered_school(self.db, "ics_cycle_ok", self.entry, self.info)
        school = self.db.get_school(key)
        self.assertEqual(self.db.count_ics_schools(), 1)
        self.assertNotIn("Personal", str(school))
        self.assertNotIn("Student", str(school))
        self.assertEqual(directory._save_discovered_school(self.db, "ics_cycle_ok", self.entry, self.info), key)

    def test_partial_save_rolls_back_school_and_cache(self):
        with patch.object(self.db, "update_school_cache", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                directory._save_discovered_school(self.db, "ics_cycle_ok", self.entry, self.info)
        self.assertIsNone(self.db.get_school("example"))

    def test_odd_even_explicit_days_survive_events_rescan(self):
        self.db.upsert_school(school_key="example", name="Example", short_name="EX", calendar_mode="odd_even",
                              offline_config={"directory_source": "ics_events"}, cycle_length=10)
        days = {"2099-09-01": 7}
        self.db.update_school_cache("example", cycle_days=days, event_ranges=[], synced_at_ts=1, synced_at_local="before")
        info = dict(self.info, cycle_ics_url="", events_ics_url="https://example.org/e.ics")
        key = directory._save_discovered_school(self.db, "ics_events_only", self.entry, info)
        self.assertEqual(self.db.get_school(key)["cache_cycle_days"], days)
