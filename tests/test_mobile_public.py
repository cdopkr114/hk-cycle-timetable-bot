from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from bot import PersistentTimetableView, TimetableBotClient
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter
from ui_embeds import build_public_schedule


class PublicationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.cd = CooldownManager()
        self.db.upsert_user("1", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "CHEM"}]})
        self.payload = {"kind": "single", "info": {"date": "2026-09-01", "weekday": "Tue",
                        "cycle_day": 1, "tip": "PRIVATE", "lessons": [
                            {"period": 1, "subject": "CHEM", "room": "R301", "teacher": "T02",
                             "time": "08:00-08:45"},
                            {"period": 2, "subject": "BIO", "time": "PRIVATE"}]}}
        self.card = build_public_schedule(self.payload, "en")
        self.view = PersistentTimetableView(db=self.db, cooldowns=self.cd, owner_id="1", public_card=self.card)

    def interact(self, uid="1"):
        x = _MockInter(uid, guild=object())
        x.channel_id = 42
        x.followup = SimpleNamespace(send=AsyncMock())
        return x

    async def test_publish_only_previewed_slots_once(self):
        x = self.interact()
        await self.view.publish_card_btn.callback(x)
        reply = x.response.sent[0]
        self.assertTrue(reply["ephemeral"])
        self.assertIn("<#42>", reply["content"])
        self.assertIn("08:00-08:45", str(reply["embed"].to_dict()))
        for value in ("CHEM", "R301", "T02", "PRIVATE", "BIO"):
            self.assertNotIn(value, str(reply["embed"].to_dict()))
        preview = reply["view"]
        stranger = self.interact("2")
        await preview.publish.callback(stranger)
        self.assertTrue(stranger.response.sent[0]["ephemeral"])
        owner = self.interact()
        await preview.publish.callback(owner)
        self.assertEqual(owner.response.sent[0]["embed"].to_dict(), reply["embed"].to_dict())
        self.assertFalse(owner.response.sent[0]["ephemeral"])
        self.assertTrue(preview.is_finished())

    async def test_direct_command_can_be_cancelled(self):
        client = TimetableBotClient(db=self.db, cooldowns=self.cd)
        self.addAsyncCleanup(client.close)
        x = self.interact()
        x.locale = "en-US"
        x.response.defer = AsyncMock()
        with patch("bot.build_user_schedule_payload", return_value=(self.payload, {})), \
                patch("bot.build_timetable_embed"):
            await client.tree.get_command("timetable").callback(x, private=False)
        self.assertTrue(x.response.defer.await_args.kwargs["ephemeral"])
        kwargs = x.followup.send.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        cancel = self.interact()
        await kwargs["view"].cancel.callback(cancel)
        self.assertFalse(cancel.response.sent)
        self.assertIsNone(cancel.response.edits[0]["view"])
