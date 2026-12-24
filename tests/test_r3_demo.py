"""Old trial buttons cannot replace real profiles."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import TimetableBotClient
from class_sync_service import join_managed_class, publish_class_from_manager
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_setup import TimetableMenuView, apply_template_to_user


class DemoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.cooldowns = CooldownManager()
        self.client = TimetableBotClient(db=self.db, cooldowns=self.cooldowns)
        self.addAsyncCleanup(self.client.close)

    def interaction(self):
        inter = _MockInter("42")
        inter.followup = SimpleNamespace(send=AsyncMock())
        inter.locale = "en-US"
        return inter

    async def trial_panel(self):
        inter = self.interaction()
        await self.client.tree.get_command("timetable").callback(inter)
        return inter.followup.send.await_args.kwargs["view"]

    async def test_old_setup_trial_does_not_detach_class(self):
        view = TimetableMenuView(self.db, self.cooldowns, "42")
        apply_template_to_user(self.db, "mgr", _sample_template())
        cls = publish_class_from_manager(self.db, "mgr")["class"]
        join_managed_class(self.db, "42", cls["join_code"])
        before = self.db.get_user("42")
        await view._on_demo(self.interaction())
        self.assertEqual(self.db.get_user("42"), before)
        self.assertIsNone(self.db.get_school("demo-example-school"))

    async def test_unconfigured_trial_rechecks_after_defer(self):
        view = await self.trial_panel()
        inter = self.interaction()
        async def change():
            apply_template_to_user(self.db, "42", _sample_template("BIO"))
        inter.response.defer = change
        await view.load_demo_btn.callback(inter)
        self.assertEqual(self.db.get_user("42")["cycle_days"]["1"][-1]["subject"], "BIO")
        self.assertTrue(inter.followup.send.await_args.kwargs["ephemeral"])

    async def test_configured_school_without_lessons_is_preserved(self):
        view = TimetableMenuView(self.db, self.cooldowns, "42")
        self.db.upsert_school(school_key="weekly", name="School", short_name="S", calendar_mode="weekly")
        self.db.upsert_user("42", school_key="weekly")
        await view._on_demo(self.interaction())
        self.assertEqual(self.db.get_user("42")["school_key"], "weekly")

    async def test_language_only_profile_can_still_try_demo(self):
        self.db.update_user_language("42", "en")
        await TimetableMenuView(self.db, self.cooldowns, "42")._on_demo(self.interaction())
        user = self.db.get_user("42")
        self.assertEqual(user["school_key"], "demo-example-school")
        self.assertEqual(user["language"], "en")

    async def test_new_user_can_still_try_demo_from_command(self):
        view = await self.trial_panel()
        inter = self.interaction()
        await view.load_demo_btn.callback(inter)
        self.assertEqual(self.db.get_user("42")["school_key"], "demo-example-school")
        self.assertIn("Loaded sample timetable", inter.response.edits[-1]["content"])
