import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from db import CooldownManager, TimetableDB
from schedule_engine import build_user_schedule_payload
from tests.test_b2c2b_sync import _MockInter
from ui_embeds import build_public_schedule, build_timetable_embed
from ui_setup import DEFAULT_SETUP, DmPushSettingsView

NOW = datetime(2026, 9, 7, 9, tzinfo=timezone(timedelta(hours=8)))


class ScheduleClarity(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="s", name="School", calendar_mode="weekly", cycle_length=5,
                              offline_config={"compressed": [{"start": "2026-09-08", "end": "2026-09-08"}]})
        self.day = [{"period": 1, "subject": "ENG"}]
        self.db.upsert_user("a", language="en", school_key="s", cycle_days={"1": self.day})

    def card(self, mode):
        return build_user_schedule_payload(self.db, "a", mode=mode, now_dt=NOW)

    def test_week_and_single_distinguish_empty_missing_and_estimates(self):
        for mode in ("week", "tomorrow"):
            for items, text in [({"1": self.day}, "Lessons are missing"),
                                ({"1": self.day, "2": []}, "Marked as empty")]:
                self.db.upsert_user("a", cycle_days=items)
                e = build_timetable_embed(*self.card(mode))
                self.assertIn(text, str(e.to_dict()))
            bell = {"regular": {"periods": {"1": "08:00-09:00"}}}
            self.db.upsert_user("a", cycle_days={"2": self.day}, bell_schedule=bell)
            p, _ = self.card(mode)
            public = build_public_schedule(p, "en")
            self.assertIn("Time pending", public.fields[0].value)
            self.assertNotIn("08:00", str(public.to_dict()))
            bell["compressed"] = {"periods": {"1": "08:20-08:45"}}
            self.db.upsert_user("a", bell_schedule=bell)
            self.assertIn("08:20-08:45", build_public_schedule(self.card(mode)[0], "en").fields[0].value)

    async def test_friday_trial_shows_saturday_and_warns_of_skip(self):
        self.db.update_user_dm_push("a", enabled=True)
        setup = replace(DEFAULT_SETUP, local_now=lambda: NOW.replace(day=11, hour=20))
        x = _MockInter("a")
        x.user.send = AsyncMock()
        x.followup = SimpleNamespace(send=AsyncMock())
        await DmPushSettingsView(self.db, CooldownManager(), "a", setup=setup)._on_test_dm(x)
        msg = x.user.send.await_args.kwargs
        self.assertIn("2026-09-12", msg["embed"].footer.text)
        self.assertIn("No regular reminder", msg["content"])
