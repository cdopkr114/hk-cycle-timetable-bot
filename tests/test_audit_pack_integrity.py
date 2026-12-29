"""Portable class packs must be complete, including the last calendar entry."""
import json
import unittest
from unittest.mock import patch

import class_pack
from profile_guard import StaleProfileError, timetable_revision
from datetime import date, timedelta

from class_sync_service import (CLASS_PACK_SCHEMA_VERSION, export_class_pack_json,
                                import_class_pack_json, publish_class_from_manager)
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_class_admin import ClassAdminDashboardView
from ui_setup import apply_template_to_user


def days(n):
    return {(date(2026, 9, 1) + timedelta(days=i)).isoformat(): i % 6 + 1 for i in range(n)}


def events(n):
    return [{"start": "2026-09-10", "end": "2026-09-10", "summary": f"Event {i}", "tags": []}
            for i in range(n)]


class PackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="s", name="School", calendar_mode="snapshot")
        apply_template_to_user(self.db, "mgr", _sample_template(), school_key="s")
        self.cid = publish_class_from_manager(self.db, "mgr")["class"]["class_id"]

    def cache(self, dates, ranges):
        self.db.update_school_cache("s", cycle_days=dates, event_ranges=ranges,
                                    synced_at_ts=1, synced_at_local="static")

    def export(self):
        return export_class_pack_json(self.db, self.cid, "mgr")

    def test_codec_runs_outside_transactions_and_rechecks_form_revision(self):
        encode = class_pack._serialize_class_pack_bounded
        parse = class_pack._prepare_pack

        def check_export(pack):
            self.assertFalse(self.db._conn.in_transaction)
            return encode(pack)

        def concurrent_edit(raw):
            self.assertFalse(self.db._conn.in_transaction)
            result = parse(raw)
            self.db.upsert_user("other", class_name="Newer")
            return result

        with patch.object(class_pack, "_serialize_class_pack_bounded", side_effect=check_export):
            raw = self.export()
        with patch.object(class_pack, "_prepare_pack", side_effect=concurrent_edit):
            with self.assertRaises(StaleProfileError):
                import_class_pack_json(self.db, "other", raw, expected_revision=timetable_revision(None))
        self.assertEqual(self.db.get_user("other")["class_name"], "Newer")
        self.assertEqual(self.db.list_managed_classes_by_manager("other"), [])

    def test_limit_round_trip_preserves_every_date_and_event(self):
        dates, ranges = days(1000), events(1000)
        ranges[-1]["tags"] = ["holiday"]
        self.cache(dates, ranges)
        copy = import_class_pack_json(self.db, "other", self.export())
        school = self.db.get_school(copy["school_key"])
        self.assertEqual(school["cache_cycle_days"], dates)
        self.assertEqual(school["cache_events"], ranges)

    def test_too_many_dates_cannot_be_exported_as_a_shorter_calendar(self):
        self.cache(days(1001), [])
        with self.assertRaisesRegex(ValueError, "1000"):
            self.export()
        self.assertEqual(len(self.db.get_school("s")["cache_cycle_days"]), 1001)

    async def test_ui_rejects_oversized_calendar_instead_of_sending_incomplete_file(self):
        self.cache({}, events(1001))
        self.db.update_user_language("mgr", "en")
        inter = _MockInter("mgr")
        await ClassAdminDashboardView(self.db, CooldownManager(), "mgr")._on_export_pack(inter)
        reply = inter.response.sent[0]
        self.assertNotIn("file", reply)
        self.assertTrue(reply["ephemeral"])
        self.assertIn("1000", reply["content"])

    def test_export_rejects_invalid_cached_slot_instead_of_dropping_date(self):
        self.cache({"2026-09-15": "Tuesday"}, [])
        with self.assertRaisesRegex(ValueError, "snapshot_cache"):
            self.export()

    def test_invalid_shapes_never_silently_create_an_offline_class(self):
        invalid = (
            [], "garbage", {"cycle_days": []}, {"event_ranges": {}},
            {"event_ranges": [{"start": "2026-09-15", "tags": "holiday"}]},
        )
        for idx, cache in enumerate(invalid):
            with self.subTest(cache=cache):
                uid = f"other{idx}"
                raw = {"schema_version": CLASS_PACK_SCHEMA_VERSION, "template": _sample_template(),
                       "school": {"calendar_mode": "snapshot", "snapshot_cache": cache}}
                with self.assertRaisesRegex(ValueError, "snapshot_cache"):
                    import_class_pack_json(self.db, uid, json.dumps(raw))
                self.assertIsNone(self.db.get_user(uid))
                self.assertEqual(self.db.list_managed_classes_by_manager(uid), [])
