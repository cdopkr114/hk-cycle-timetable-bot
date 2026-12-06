import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord

from bot import TimetableBotClient
from db import CooldownManager, TimetableDB
from hk_holidays import get_default_bell_schedule
from ui_embeds import build_timetable_embed
from ui_setup import (
    BellPresetView,
    CalibrationModal,
    CalibrationView,
    ElectivePickerView,
    OfflineCalendarModal,
    apply_demo_profile,
)


class TestUIAndBot(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = TimetableDB(Path(self.tmpdir.name) / "ui.db")
        self.cooldowns = CooldownManager()

    def tearDown(self) -> None:
        self.db.close()
        self.tmpdir.cleanup()

    def test_modals_compute_today_dynamically_per_instantiation(self) -> None:
        hkt = timezone(timedelta(hours=8))

        async def _check() -> None:
            with patch("ui_setup.get_local_now", return_value=datetime(2026, 12, 6, 10, 0, tzinfo=hkt)):
                cal1 = CalibrationModal(self.db, "u1")
                off1 = OfflineCalendarModal(self.db, self.cooldowns, "u1")
            with patch("ui_setup.get_local_now", return_value=datetime(2027, 1, 15, 10, 0, tzinfo=hkt)):
                cal2 = CalibrationModal(self.db, "u1")
                off2 = OfflineCalendarModal(self.db, self.cooldowns, "u1")

            self.assertEqual(cal1.anchor_date.default, "2026-12-06")
            self.assertEqual(cal2.anchor_date.default, "2027-01-15")
            self.assertIn("2026-12-06", off1.anchor_info.placeholder or "")
            self.assertIn("2027-01-15", off2.anchor_info.placeholder or "")

        asyncio.run(_check())

    def test_elective_picker_preserves_custom_bell_schedule_and_cooldowns(self) -> None:
        bell_8p = get_default_bell_schedule("hk_8p")
        tpl = {
            "class_name": "4A",
            "homeroom": "R301",
            "elective_groups": {
                "Elective 1": [
                    {"subject": "CHEM", "teacher": "T05", "room": "C.LAB"},
                    {"subject": "PHY", "teacher": "T09", "room": "P.LAB"},
                ]
            },
            "grid": {
                "1": [{"period": 1, "subject": "Elective 1"}],
            },
        }
        self.db.upsert_user("u_bell", class_name="4A", bell_schedule=bell_8p, raw_class_template=tpl)

        class _DummyResponse:
            def __init__(self) -> None:
                self.edited = False

            async def edit_message(self, **kwargs) -> None:
                self.edited = True

        class _DummyUser:
            id = "u_bell"

        class _DummyInteraction:
            user = _DummyUser()
            response = _DummyResponse()

        async def _run() -> None:
            view = ElectivePickerView(self.db, "u_bell", tpl, self.cooldowns)
            self.assertIs(view.cooldowns, self.cooldowns)
            view.selected["Elective 1"] = "PHY"
            await view.confirm_btn.callback(_DummyInteraction())
            saved = self.db.get_user("u_bell")
            self.assertIsNotNone(saved)
            self.assertEqual(saved["electives_summary"], "PHY")
            self.assertEqual(saved["bell_schedule"], bell_8p)

        asyncio.run(_run())

    def test_setup_hook_global_vs_dev_guild_sync_and_idempotency(self) -> None:
        async def _noop() -> None:
            return None

        async def _run() -> None:
            # 1. Production mode (dev_guild_id=None): global sync once, zero duplicate guild sync
            prod_client = TimetableBotClient(db=self.db, cooldowns=self.cooldowns, dev_guild_id=None)
            with patch.object(prod_client.tree, "sync", new_callable=AsyncMock) as mock_sync, \
                 patch.object(prod_client.tree, "copy_global_to") as mock_copy, \
                 patch.object(prod_client, "periodic_ics_refresh_loop", side_effect=_noop):
                await prod_client.setup_hook()
                await prod_client.setup_hook()  # Second call must NOT re-sync!
                mock_sync.assert_awaited_once_with()
                mock_copy.assert_not_called()
                await prod_client.close()

            # 2. Dev guild mode: sync ONLY to dev_guild_id (never also global, preventing duplicates)
            dev_client = TimetableBotClient(db=self.db, cooldowns=self.cooldowns, dev_guild_id=123456789)
            with patch.object(dev_client.tree, "sync", new_callable=AsyncMock) as mock_sync, \
                 patch.object(dev_client.tree, "copy_global_to") as mock_copy, \
                 patch.object(dev_client, "periodic_ics_refresh_loop", side_effect=_noop):
                await dev_client.setup_hook()
                mock_copy.assert_called_once()
                mock_sync.assert_awaited_once()
                _, kwargs = mock_sync.call_args
                self.assertIsInstance(kwargs.get("guild"), discord.Object)
                self.assertEqual(kwargs["guild"].id, 123456789)
                await dev_client.close()

        asyncio.run(_run())

    def test_elective_picker_unique_values_for_same_subject_and_demo_dynamic_tips(self) -> None:
        tpl_dup = {
            "class_name": "4A",
            "homeroom": "R301",
            "elective_groups": {
                "Elective 1": [
                    {"subject": "CHEM", "teacher": "T05", "room": "C.LAB1"},
                    {"subject": "CHEM", "teacher": "T12", "room": "C.LAB2"},
                    {"subject": "PHY", "teacher": "T08", "room": "P.LAB"},
                ]
            },
            "grid": {"1": [{"period": 1, "subject": "Elective 1"}]},
        }

        class _DummyResponse:
            async def edit_message(self, **kwargs) -> None:
                return None

        class _DummyUser:
            id = "u_demo"

        class _DummyInteraction:
            user = _DummyUser()
            response = _DummyResponse()

        async def _run() -> None:
            picker = ElectivePickerView(self.db, "u_demo", tpl_dup, self.cooldowns)
            selects = [it for it in picker.children if isinstance(it, discord.ui.Select)]
            self.assertEqual(len(selects), 1)
            vals = [opt.value for opt in selects[0].options]
            self.assertEqual(vals, ["CHEM#1", "CHEM#2", "PHY"])
            self.assertEqual(len(vals), len(set(vals)))

            # Demo profile starts with CHEM (Day 1 has R302 override tip, Day 3 has PE tip); switching to PHY drops CHEM tip!
            rec_chem = apply_demo_profile(self.db, "u_demo")
            self.assertIn("CHEM", rec_chem["day_tips"].get("1", ""))
            self.assertIn("體育課", rec_chem["day_tips"].get("3", ""))

            demo_picker = ElectivePickerView(self.db, "u_demo", rec_chem["raw_class_template"], self.cooldowns)
            demo_picker.selected["Elective 1"] = "PHY"
            await demo_picker.confirm_btn.callback(_DummyInteraction())
            rec_phy = self.db.get_user("u_demo")
            self.assertIsNotNone(rec_phy)
            self.assertNotIn("CHEM", rec_phy["day_tips"].get("1", ""))
            self.assertNotIn("化學", rec_phy["day_tips"].get("4", ""))
            self.assertIn("體育課", rec_phy["day_tips"].get("3", ""))

        asyncio.run(_run())

    def test_setup_subviews_back_navigation_and_strict_calibration_validation(self) -> None:
        self.db.upsert_user(
            "u_cal",
            class_name="4A",
            cycle_days={
                "1": [{"period": 1, "subject": "ENG"}],
                "2": [{"period": 1, "subject": "MATH"}],
            },
        )

        class _DummyResponse:
            def __init__(self) -> None:
                self.last_msg = ""

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.last_msg = content

        class _DummyUser:
            id = "u_cal"

        class _DummyInteraction:
            def __init__(self) -> None:
                self.user = _DummyUser()
                self.response = _DummyResponse()

        async def _run() -> None:
            bell_view = BellPresetView(self.db, self.cooldowns, "u_cal")
            cal_setup_view = CalibrationView(self.db, "u_cal", self.cooldowns, from_setup=True)
            self.assertTrue(any(getattr(it, "label", "") == "⬅️ 返回設定主頁" for it in bell_view.children))
            self.assertTrue(any(getattr(it, "label", "") == "⬅️ 返回設定主頁" for it in cal_setup_view.children))

            # Anchor date cannot also be inside suspended_dates
            modal = CalibrationModal(self.db, "u_cal")
            modal.actual_day._value = "2"
            modal.anchor_date._value = "2026-09-02"
            modal.suspended_dates._value = "2026-09-02..2026-09-03"
            inter = _DummyInteraction()
            await modal.on_submit(inter)
            self.assertIn("不能同時列為停課日", inter.response.last_msg)

        asyncio.run(_run())

    def test_embed_clamps_oversized_events_and_fields(self) -> None:
        huge_event = "A" * 5000
        huge_tip = "T" * 2000
        payload = {
            "kind": "single",
            "heading_prefix": "📅 今天",
            "relative_label": "今天",
            "info": {
                "date": "2026-12-07",
                "weekday": "週一",
                "cycle_day": 1,
                "calibration_applied": False,
                "is_compressed": False,
                "is_exam": False,
                "is_holiday": False,
                "is_weekend": False,
                "events": [huge_event for _ in range(10)],
                "lessons": [{"period": 1, "time": "08:15-09:00", "subject": "ENG", "teacher": "T02", "room": "R301"}],
                "tip": huge_tip,
                "synced_at_local": "2026-12-07 08:00 HKT",
            },
        }
        embed = build_timetable_embed(payload, {})
        self.assertLessEqual(len(embed.description or ""), 4096)
        for field in embed.fields:
            self.assertLessEqual(len(field.name), 256)
            self.assertLessEqual(len(field.value), 1024)


if __name__ == "__main__":
    unittest.main()
