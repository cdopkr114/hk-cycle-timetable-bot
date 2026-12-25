"""Round 4 audit regression tests: shared school isolation, directory rescan & private school privacy."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from db import CooldownManager, TimetableDB
from ics_utils import make_school_key
from scan_hk_schools import (
    _normalize_edb_url,
    _resolve_directory_school_key,
    _save_discovered_school,
    fetch_edb_school_entries,
)
from schedule_engine import discover_school_ics
from ssrf_guard import FetchBlockedError, SafeFetchResult
from tests.test_b2c2b_sync import _MockInter
from ui_setup import OddEvenCalendarModal, OfflineCalendarModal, WebsiteIcsModal, WeeklyCalendarModal


class IsolationAndPrivacyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.cooldowns = CooldownManager()

    def test_a01_make_school_key_preserves_path_and_query_case(self) -> None:
        key_upper = make_school_key("https://Example.ORG:443/ClassA.ics?Token=AbC")
        key_lower = make_school_key("https://example.org/classa.ics?Token=AbC")
        key_same = make_school_key("HTTPS://EXAMPLE.ORG/ClassA.ics?Token=AbC")
        self.assertEqual(key_upper, key_same)
        self.assertNotEqual(key_upper, key_lower)

    def test_b01_website_ics_binding_does_not_overwrite_shared_school_events(self) -> None:
        cyc_url = "https://example.edu.hk/cycle.ics"
        ev1_url = "https://example.edu.hk/events-a.ics"
        ev2_url = "https://example.edu.hk/events-b.ics"
        shared_key = make_school_key(cyc_url)
        ev1_item = {"start": "2026-09-07", "end": "2026-09-07", "summary": "Assembly", "tags": ["school_event"]}
        ev2_item = {"start": "2026-09-07", "end": "2026-09-07", "summary": "School Holiday", "tags": ["holiday"]}

        self.db.upsert_school(
            school_key=shared_key,
            name="Shared School",
            short_name="SS",
            calendar_mode="ics",
            cycle_ics_url=cyc_url,
            events_ics_url=ev1_url,
            cycle_length=6,
            offline_config={"directory_source": "ics_cycle"},
        )
        self.db.update_school_cache(
            shared_key,
            cycle_days={"2026-09-07": 1},
            event_ranges=[ev1_item],
            synced_at_ts=100.0,
            synced_at_local="dir",
            last_error="",
        )
        self.db.upsert_user("student_a", school_key=shared_key)

        modal = WebsiteIcsModal(self.db, self.cooldowns, "student_b")
        info_b = {
            "school_key": shared_key,
            "name_hint": "Other Page",
            "calendar_page_url": "https://other.edu.hk/cal",
            "cycle_ics_url": cyc_url,
            "events_ics_url": ev2_url,
            "cycle_length": 6,
            "cycle_days": {"2026-09-07": 1},
            "event_ranges": [ev2_item],
        }
        modal._bind_school(info_b, "Other")

        shared_after = self.db.get_school(shared_key)
        self.assertEqual(shared_after["events_ics_url"], ev1_url)
        self.assertEqual(shared_after["cache_events"], [ev1_item])

        stu_b = self.db.get_user("student_b")
        self.assertNotEqual(stu_b["school_key"], shared_key)
        sch_b = self.db.get_school(stu_b["school_key"])
        self.assertEqual(sch_b["events_ics_url"], ev2_url)
        self.assertEqual(sch_b["cache_events"], [ev2_item])

    def test_a02_directory_rescan_preserves_events_url_and_cache_on_transient_timeout(self) -> None:
        entry = {
            "level": "SECONDARY",
            "host": "example.edu.hk",
            "url": "https://example.edu.hk/",
            "zh_name": "示例中學",
            "en_name": "Example Secondary",
            "district": "Sha Tin",
        }
        cyc_url = "https://example.edu.hk/cycle.ics"
        ev_url = "https://example.edu.hk/events.ics"
        ev_exam = {"start": "2027-01-05", "end": "2027-01-15", "summary": "First Term Exam", "tags": ["exam"]}

        info_first = {
            "school_key": make_school_key(cyc_url),
            "name_hint": "Example Secondary",
            "calendar_page_url": "https://example.edu.hk/cal",
            "cycle_ics_url": cyc_url,
            "events_ics_url": ev_url,
            "events_probe_failed": False,
            "cycle_length": 6,
            "cycle_days": {"2026-09-07": 1},
            "event_ranges": [ev_exam],
            "external_events": [ev_exam],
        }
        skey = _save_discovered_school(self.db, "ics_cycle_ok", entry, info_first)
        self.assertIsNotNone(skey)

        # Second scan: cycle succeeds, events feed times out
        info_second = {
            **info_first,
            "events_ics_url": "",
            "events_probe_failed": True,
            "event_ranges": [],
        }
        _save_discovered_school(self.db, "ics_cycle_ok", entry, info_second)
        sch = self.db.get_school(skey)
        self.assertEqual(sch["events_ics_url"], ev_url)
        self.assertEqual(sch["cache_events"], [ev_exam])
        self.assertEqual(sch["last_error"], "events_feed_unavailable")

    def test_a02_discover_marks_events_probe_failed_on_secondary_timeout(self) -> None:
        html_page = (
            "<html><title>Test School</title>"
            "<a href='https://example.edu.hk/cycle.ics'>c</a>"
            "<a href='https://example.edu.hk/events.ics'>e</a></html>"
        )
        cycle_ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20260907\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20260908\r\nSUMMARY:Day 2\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch(
                 "schedule_engine.safe_fetch_text",
                 side_effect=[
                     SafeFetchResult("https://example.edu.hk/cal", 200, "text/html", html_page),
                     SafeFetchResult("https://example.edu.hk/cycle.ics", 200, "text/calendar", cycle_ics),
                     FetchBlockedError("timeout", "timeout"),
                 ],
             ):
            info = discover_school_ics("https://example.edu.hk/cal")
        self.assertTrue(info["events_probe_failed"])
        self.assertEqual(info["events_ics_url"], "")

    def test_a13_directory_rescan_updates_existing_school_when_ics_url_rotates(self) -> None:
        entry = {
            "level": "SECONDARY",
            "host": "rotate.edu.hk",
            "url": "https://rotate.edu.hk/",
            "zh_name": "換源中學",
            "en_name": "Rotate School",
            "district": "Sha Tin",
        }
        info_2026 = {
            "school_key": make_school_key("https://rotate.edu.hk/2026.ics"),
            "name_hint": "Rotate School",
            "calendar_page_url": "https://rotate.edu.hk/cal",
            "cycle_ics_url": "https://rotate.edu.hk/2026.ics",
            "events_ics_url": "",
            "cycle_length": 6,
            "cycle_days": {"2026-09-07": 1},
            "event_ranges": [],
        }
        k1 = _save_discovered_school(self.db, "ics_cycle_ok", entry, info_2026)
        self.db.upsert_user("u1", school_key=k1)

        info_2027 = {
            **info_2026,
            "school_key": make_school_key("https://rotate.edu.hk/2027.ics"),
            "cycle_ics_url": "https://rotate.edu.hk/2027.ics",
            "cycle_days": {"2027-09-01": 1},
        }
        k2 = _save_discovered_school(self.db, "ics_cycle_ok", entry, info_2027)
        self.assertEqual(k2, k1)
        self.assertEqual(self.db.get_school(k1)["cycle_ics_url"], "https://rotate.edu.hk/2027.ics")
        self.assertEqual(self.db.get_user("u1")["school_key"], k1)
        self.assertEqual(self.db.count_directory_schools()["total"], 1)

    def test_a14_edb_dedup_preserves_query_params_and_case_sensitive_paths(self) -> None:
        rows_json = (
            '['
            '{"SCHOOL LEVEL":"SECONDARY","WEBSITE":"https://example.org/school?id=101","ENGLISH NAME":"School A"},'
            '{"SCHOOL LEVEL":"SECONDARY","WEBSITE":"https://example.org/school?id=102","ENGLISH NAME":"School B"},'
            '{"SCHOOL LEVEL":"SECONDARY","WEBSITE":"https://example.org/SchoolA","ENGLISH NAME":"School C"},'
            '{"SCHOOL LEVEL":"SECONDARY","WEBSITE":"https://example.org/schoola","ENGLISH NAME":"School D"}'
            ']'
        )
        with patch("scan_hk_schools.safe_fetch_text", return_value=SafeFetchResult("https://edb", 200, "application/json", rows_json)), \
             patch("scan_hk_schools.load_opt_out_hosts", return_value=set()):
            entries = fetch_edb_school_entries("secondary")
        names = {e["en_name"] for e in entries}
        self.assertEqual(names, {"School A", "School B", "School C", "School D"})
        self.assertNotEqual(_normalize_edb_url("https://example.org/s?id=1"), _normalize_edb_url("https://example.org/s?id=2"))

    async def test_b03_switching_private_schools_and_deleting_user_leaves_no_orphans_or_uid(self) -> None:
        uid = "123456789012345678"
        m1 = OfflineCalendarModal(self.db, self.cooldowns, uid)
        m1.school_name._value = "Private Alpha"
        m1.cycle_len._value = "6"
        m1.anchor_info._value = "2026-09-07 Day 1"
        m1.hk_holidays._value = "是"
        m1.custom_holidays._value = "2026-12-21..2026-12-25 Holiday"
        await m1.on_submit(_MockInter(uid))
        sk1 = self.db.get_user(uid)["school_key"]
        self.assertNotIn(uid, sk1)

        m2 = WeeklyCalendarModal(self.db, self.cooldowns, uid)
        m2.school_name._value = "Private Beta"
        m2.hk_holidays._value = "是"
        m2.custom_holidays._value = ""
        await m2.on_submit(_MockInter(uid))
        sk2 = self.db.get_user(uid)["school_key"]
        self.assertNotIn(uid, sk2)
        self.assertIsNone(self.db.get_school(sk1))

        m3 = OddEvenCalendarModal(self.db, self.cooldowns, uid)
        m3.school_name._value = "Private Gamma"
        m3.anchor_info._value = "2026-09-07 Week A"
        m3.hk_holidays._value = "是"
        m3.custom_holidays._value = ""
        await m3.on_submit(_MockInter(uid))
        sk3 = self.db.get_user(uid)["school_key"]
        self.assertNotIn(uid, sk3)
        self.assertIsNone(self.db.get_school(sk2))

        self.db.delete_user_data(uid)
        self.assertIsNone(self.db.get_user(uid))
        remaining = self.db._conn.execute("SELECT school_key FROM schools").fetchall()
        self.assertEqual(remaining, [])


if __name__ == "__main__":
    unittest.main()
