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
from ui_setup import CalibrationModal, ElectivePickerView, OfflineCalendarModal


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


if __name__ == "__main__":
    unittest.main()
