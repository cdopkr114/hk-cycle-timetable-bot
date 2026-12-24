"""Calendar binding must be atomic, single-use and safe across profile changes."""
import unittest
from unittest.mock import patch

from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter
from ui_setup import WebsiteIcsModal, WeeklyCalendarModal
from ui_setup_library import CalendarSnapshotPickerView, SnapshotPreviewConfirmView


class CalendarFormTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.args = (self.db, CooldownManager(), "user")
        self.db.upsert_user("user", class_name="4A")
        self.draft = dict(school_name="Example", academic_year="2026-27", cycle_length=6,
                          calendar_mode="snapshot", calendar_payload={"cycle_days": {"2026-09-01": 1}})
        self.discovery = dict(school_key="fresh", name_hint="Fresh", calendar_page_url="",
                              cycle_ics_url="https://example.org/c.ics", events_ics_url="",
                              cycle_length=6, cycle_days={"2026-09-01": 2}, event_ranges=[],
                              events_count=0, cycle_days_count=1)

    async def test_old_website_probe_does_not_restore_deleted_profile(self):
        form = WebsiteIcsModal(*self.args)
        def discover(url):
            self.db.delete_user_data("user")
            return self.discovery
        with patch("ui_setup.discover_school_ics", discover):
            await form.on_submit(_MockInter("user"))
        self.assertIsNone(self.db.get_user("user"))
        self.assertIsNone(self.db.get_school("fresh"))

    async def test_failed_probe_save_rolls_back_school_and_cache(self):
        form = WebsiteIcsModal(*self.args)
        with patch("ui_setup.discover_school_ics", return_value=self.discovery), \
             patch.object(self.db, "upsert_user", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                await form.on_submit(_MockInter("user"))
        self.assertIsNone(self.db.get_school("fresh"))

    async def test_rebinding_complete_cycle_feed_drops_deleted_inline_holidays(self):
        self.db.upsert_school(school_key="fresh", cycle_ics_url=self.discovery["cycle_ics_url"])
        self.db.update_school_cache("fresh", cycle_days={}, event_ranges=[{"summary": "Old holiday"}],
                                    synced_at_ts=1, synced_at_local="old")
        with patch("ui_setup.discover_school_ics", return_value=self.discovery):
            await WebsiteIcsModal(*self.args).on_submit(_MockInter("user"))
        self.assertEqual(self.db.get_school("fresh")["cache_events"], [])

    async def test_old_weekly_form_cannot_unbind_new_school(self):
        form = WeeklyCalendarModal(*self.args)
        form.school_name._value = "Previous"
        self.db.upsert_school(school_key="new")
        self.db.bind_existing_school("user", "new")
        await form.on_submit(_MockInter("user"))
        self.assertEqual(self.db.get_user("user")["school_key"], "new")

    async def test_cancelled_preview_cannot_publish(self):
        view = SnapshotPreviewConfirmView(*self.args, self.draft)
        await view.cancel_btn.callback(_MockInter("user"))
        await view.confirm_publish_btn.callback(_MockInter("user"))
        self.assertEqual(self.db.count_calendar_snapshots(), 0)

    async def test_adopting_match_consumes_preview(self):
        snap = self.db.create_calendar_snapshot(**self.draft, creator_user_id="other")
        view = SnapshotPreviewConfirmView(*self.args, self.draft, existing_match=snap)
        await view._adopt_existing(_MockInter("user"))
        await view.confirm_publish_btn.callback(_MockInter("user"))
        self.assertEqual(self.db.count_calendar_snapshots(), 1)

    async def test_deleted_profile_cannot_be_restored_by_search_or_preview(self):
        sch = self.db.upsert_school(school_key="school", name="School")
        picker = CalendarSnapshotPickerView(*self.args, [], ics_schools=[sch])
        preview = SnapshotPreviewConfirmView(*self.args, self.draft)
        self.db.delete_user_data("user")
        inter = _MockInter("user")
        inter.data = {"values": ["ics:school"]}
        await picker._on_select(inter)
        await preview.confirm_publish_btn.callback(_MockInter("user"))
        self.assertIsNone(self.db.get_user("user"))
        self.assertEqual(self.db.count_calendar_snapshots(), 0)

    async def test_directory_picker_limits_values_and_only_binds_listed_schools(self):
        key = "school-" + "x" * 110
        listed = self.db.upsert_school(school_key=key, name="Listed")
        self.db.upsert_school(school_key="different", name="Different")
        picker = CalendarSnapshotPickerView(*self.args, [], ics_schools=[listed])
        select = next(c for c in picker.children if hasattr(c, "options"))
        value = select.options[0].value
        self.assertLessEqual(len(value), 100)
        bad = _MockInter("user")
        bad.data = {"values": ["ics:different"]}
        await picker._on_select(bad)
        self.assertIsNone(self.db.get_user("user")["school_key"])
        good = _MockInter("user")
        good.data = {"values": [value]}
        await picker._on_select(good)
        self.assertEqual(self.db.get_user("user")["school_key"], key)
