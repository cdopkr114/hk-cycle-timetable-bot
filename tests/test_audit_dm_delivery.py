"""Offline regression tests for timetable changes during nightly delivery."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import TimetableBotClient
from class_sync_service import join_managed_class, publish_class_from_manager
from db import CooldownManager, TimetableDB
from schedule_engine import build_user_schedule_payload
from tests.test_dispatch_and_maintenance import NOW
from ui_setup import apply_template_to_user


def template(day, subject):
    return {"class_name": "4A", "cycle_length": 5,
            "grid": {str(i): [{"period": 1, "subject": subject}] if i == day else []
                     for i in range(1, 6)}}


class TimetableDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="weekly", calendar_mode="weekly", cycle_length=5)
        self.client = TimetableBotClient(db=self.db, cooldowns=CooldownManager())
        self.addAsyncCleanup(self.client.close)
        self.receiver = SimpleNamespace(send=AsyncMock())
        self.client.get_user = lambda uid: self.receiver

    def publish(self, day, subject):
        apply_template_to_user(self.db, "mgr", template(day, subject), school_key="weekly")
        return publish_class_from_manager(self.db, "mgr")["class"]

    async def test_no_card_when_tomorrow_has_a_cycle_number_but_no_lessons(self):
        apply_template_to_user(self.db, "701", template(1, "ENG"), school_key="weekly")
        self.db.update_user_dm_push("701", enabled=True)
        result = await self.client.dispatch_due_dm_pushes(NOW)  # Monday -> Tuesday
        self.receiver.send.assert_not_awaited()
        self.assertEqual(result["skipped"], 1)
        self.assertFalse(self.db.list_due_dm_push_users("2026-12-07", "21:06"))

    async def test_missing_day_in_partial_import_keeps_school_day_notification(self):
        self.db.upsert_user(701, school_key="weekly", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
        self.db.update_user_dm_push("701", enabled=True)
        result = await self.client.dispatch_due_dm_pushes(NOW)
        self.assertEqual(result["sent"], 1)
        message = self.receiver.send.await_args.kwargs
        self.assertIn("/setup", message["embed"].description)
        self.assertIn("/timetable", message["embed"].footer.text)
        self.assertNotIn("明天的課表來啦", message["content"])

    async def test_paused_reason_survives_reload_until_reenabled(self):
        from notification_service import record_unsent_dm
        from ui_embeds import build_setup_dashboard_embed
        self.db.upsert_user(701, language="en")
        user = self.db.update_user_dm_push(701, enabled=True)
        self.assertIn("Waiting for calendar", build_setup_dashboard_embed(user, None).description)
        self.assertTrue(record_unsent_dm(self.db, user, "2026-12-07", disable=True))
        self.assertIn("Paused", build_setup_dashboard_embed(self.db.get_user(701), None).description)
        self.assertFalse(self.db.update_user_dm_push(701, enabled=True)["dm_delivery_paused"])

    async def test_empty_local_copy_can_lazy_sync_before_dispatch(self):
        cls = self.publish(2, "NEWCLASS")
        join_managed_class(self.db, "701", cls["join_code"])
        self.db.update_user_dm_push("701", enabled=True)
        self.db.upsert_user(701, cycle_days={})
        self.db.update_managed_class(cls["class_id"], "mgr", bump_version=True)
        await self.client.dispatch_due_dm_pushes(NOW)
        self.receiver.send.assert_awaited_once()
        self.assertIn("NEWCLASS", str(self.receiver.send.await_args.kwargs["embed"].to_dict()))

    async def dispatch_with_publication(self, old_day, new_day):
        cls = self.publish(old_day, "OLDCLASS")
        join_managed_class(self.db, "701", cls["join_code"])
        self.db.update_user_dm_push("701", enabled=True)
        published = False

        def build(*args, **kwargs):
            nonlocal published
            payload = build_user_schedule_payload(*args, **kwargs)
            if not published:
                published = True
                self.publish(new_day, "NEWCLASS")
            return payload

        with patch("bot.build_user_schedule_payload", side_effect=build):
            await self.client.dispatch_due_dm_pushes(NOW)
        await self.client.dispatch_due_dm_pushes(NOW)

    async def test_publication_during_build_does_not_send_yesterdays_version(self):
        await self.dispatch_with_publication(2, 2)
        self.receiver.send.assert_awaited_once()
        embed = self.receiver.send.await_args.kwargs["embed"].to_dict()
        self.assertIn("NEWCLASS", str(embed))
        self.assertNotIn("OLDCLASS", str(embed))

    async def test_publication_that_removes_tomorrows_classes_suppresses_old_card(self):
        await self.dispatch_with_publication(2, 1)
        self.receiver.send.assert_not_awaited()

    async def test_publication_that_adds_tomorrows_classes_does_not_consume_slot(self):
        await self.dispatch_with_publication(1, 2)
        self.receiver.send.assert_awaited_once()
        self.assertIn("NEWCLASS", str(self.receiver.send.await_args.kwargs["embed"].to_dict()))
