"""Round 5 regression tests: UFC-01..UFC-08 (ui_setup, ui_class_admin, ui_setup_common)."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from db import CooldownManager, TimetableDB
from ui_class_admin import ClassAdminDashboardView
from ui_setup import (
    CalendarMenuView,
    CalibrationModal,
    EditOfflineEventsModal,
    ElectivePickerView,
    SetupDashboardView,
    ShareBotView,
    apply_template_to_user,
    format_date_ranges_text,
)


class _Resp:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.modals: list = []

    async def send_message(self, content=None, **kw):
        self.sent.append({"content": content, **kw})

    async def edit_message(self, content=None, **kw):
        self.edits.append({"content": content, **kw})

    async def send_modal(self, modal):
        self.modals.append(modal)

    async def defer(self, **kw):
        pass


class _Inter:
    def __init__(self, uid: str) -> None:
        self.user = SimpleNamespace(id=int(uid))
        self.response = _Resp()
        self.guild_id = 123456
        self.channel = None

    async def edit_original_response(self, **kw):
        self.response.edits.append(kw)


class Round5UiFlowsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.cd = CooldownManager()

    def test_ufc01_calibration_modal_atomic_stale_and_deleted_user_rejection(self) -> None:
        async def _run() -> None:
            self.db.upsert_school(school_key="wk1", name="Weekly", calendar_mode="weekly", cycle_length=5)
            self.db.upsert_user("101", school_key="wk1", language="en")
            modal = CalibrationModal(self.db, "101", cooldowns=self.cd)
            modal.suspended_dates._value = "2026-09-02"

            # Simulate concurrent user deletion between initial read and DB write
            orig_get = self.db.get_user
            calls = {"n": 0}

            def racing_get(uid: str):
                calls["n"] += 1
                res = orig_get(uid)
                if calls["n"] == 2:
                    self.db.delete_user_data(uid)
                    return None
                return res

            inter = _Inter("101")
            with patch.object(self.db, "get_user", side_effect=racing_get):
                await modal.on_submit(inter)
            self.assertEqual(len(inter.response.sent), 1)
            self.assertNotIn("Marked", str(inter.response.sent[0]["content"]))

        asyncio.run(_run())

    def test_ufc02_elective_picker_confirm_clamps_content_to_2000_chars(self) -> None:
        async def _run() -> None:
            groups = {f"X{i}": [{"subject": f"SUBJ_{i}_" + ("A" * 105), "teacher": "T", "room": "R"}] for i in range(1, 22)}
            tpl = {
                "class_name": "4A", "cycle_length": 6, "elective_groups": groups,
                "grid": {"1": [{"period": 1, "subject": "X1"}]},
            }
            u_rec, _ = apply_template_to_user(self.db, "102", tpl)
            picker = ElectivePickerView(self.db, "102", tpl, self.cd, source_user=u_rec)
            while not picker.next_btn.disabled:
                await picker.next_btn.callback(_Inter("102"))
            inter = _Inter("102")
            await picker.confirm_btn.callback(inter)
            self.assertEqual(len(inter.response.edits), 1)
            self.assertLessEqual(len(inter.response.edits[0]["content"]), 2000)

        asyncio.run(_run())

    def test_ufc03_and_ufc04_calendar_menu_hybrid_refresh_and_stale_bound_school(self) -> None:
        async def _run() -> None:
            # UFC-04: hybrid school with cycle_ics_url and empty events_ics_url MUST show Refresh button
            self.db.upsert_school(
                school_key="hyb-1", name="Hybrid Sec", calendar_mode="hybrid",
                cycle_ics_url="https://hyb.edu.hk/c.ics", events_ics_url="", cycle_length=6,
            )
            self.db.upsert_user("103", school_key="hyb-1", language="en")
            v_hyb = CalendarMenuView(self.db, self.cd, "103", force_bind=False)
            labels = [getattr(c, "label", "") for c in v_hyb.children]
            self.assertTrue(any("Refresh" in lb for lb in labels), labels)

            # UFC-03: switch school after opening menu -> _on_refresh must NOT sync deleted old school
            self.db.upsert_school(
                school_key="usr-old", name="Old ICS School", calendar_mode="ics",
                cycle_ics_url="https://old.edu.hk/c.ics", cycle_length=6,
            )
            self.db.upsert_school(
                school_key="offline-new", name="New Offline School", calendar_mode="offline", cycle_length=6,
            )
            self.db.upsert_user("104", school_key="usr-old", language="en")
            v_old = CalendarMenuView(self.db, self.cd, "104", force_bind=False)
            self.db.upsert_user("104", school_key="offline-new")
            inter = _Inter("104")
            with patch("ui_setup.sync_school_calendar") as mock_sync:
                await v_old._on_refresh(inter)
            mock_sync.assert_not_called()
            self.assertIn("New Offline School", inter.response.edits[-1]["content"])
            self.assertNotIn("Old ICS School", inter.response.edits[-1]["content"])

        asyncio.run(_run())

    def test_ufc05_and_ufc06_edit_offline_events_localization_and_newline_labels(self) -> None:
        async def _run() -> None:
            ranges = [{"start": "2026-12-21", "end": "2026-12-22", "label": "Christmas\nBreak"}]
            for i in range(1, 91):
                ranges.append({"start": f"2027-01-{(i % 28) + 1:02d}", "end": f"2027-01-{(i % 28) + 1:02d}", "label": f"Holiday Event Number {i:02d}"})
            self.db.upsert_school(
                school_key="off-nl", name="NL Sec", calendar_mode="offline", cycle_length=6,
                offline_config={"cycle_length": 6, "holidays": ranges, "exams": [], "compressed": []},
            )
            self.db.upsert_user("105", school_key="off-nl", language="en")
            self.assertNotIn("\nBreak", format_date_ranges_text(ranges[:1]))

            modal = EditOfflineEventsModal(self.db, self.cd, "105")
            shown = len(modal.holidays_input.default.splitlines())
            self.assertEqual(shown + len(modal._hidden["holidays"]), len(ranges))

            # Untouched default submit succeeds without error
            inter_ok = _Inter("105")
            await modal.on_submit(inter_ok)
            self.assertTrue(inter_ok.response.edits or inter_ok.response.sent)

            # Invalid input shows localized English error (no Traditional Chinese leak)
            modal2 = EditOfflineEventsModal(self.db, self.cd, "105")
            modal2.holidays_input._value = "not-a-date"
            inter_err = _Inter("105")
            await modal2.on_submit(inter_err)
            err_msg = str(inter_err.response.sent[-1]["content"])
            self.assertNotIn("未能識別", err_msg)

        asyncio.run(_run())

    def test_ufc07_share_bot_post_public_preserves_first_time_english_locale(self) -> None:
        async def _run() -> None:
            view = ShareBotView(
                self.db, self.cd, "107", client_id="123456",
                in_guild=True, public_card=False, lang_override="en",
            )
            inter = _Inter("107")
            await view._on_post_public(inter)
            sent = inter.response.sent[-1]
            self.assertIn("Share HK", sent["embed"].title or "")
            btn_labels = [getattr(c, "label", "") for c in sent["view"].children]
            self.assertTrue(any("Add to My Apps" in lb for lb in btn_labels), btn_labels)

        asyncio.run(_run())

    def test_ufc08_first_time_english_class_setup_hint_and_home_preserve_locale(self) -> None:
        async def _run() -> None:
            dash = ClassAdminDashboardView(self.db, self.cd, "108", lang_override="en")
            inter_create = _Inter("108")
            await dash._on_create_class(inter_create)
            self.assertFalse(inter_create.response.modals)
            self.assertTrue(inter_create.response.sent[-1]["ephemeral"])
            hint = inter_create.response.sent[-1]["content"]
            self.assertIn("/setup", hint)
            self.assertIn("timetable", hint)
            self.assertNotIn("尚未建立", hint)
            self.assertIsNone(self.db.get_user("108"))

            inter_home = _Inter("108")
            await dash._on_home(inter_home)
            edit = inter_home.response.edits[-1]
            self.assertIsInstance(edit["view"], SetupDashboardView)
            self.assertEqual(edit["view"].lang, "en")
            self.assertIn("Setup Wizard", edit["embed"].title or "")

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
