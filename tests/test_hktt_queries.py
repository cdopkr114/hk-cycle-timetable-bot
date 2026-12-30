"""Reproduce the day shown after one compressed bell and the date button limits."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from db import CooldownManager, TimetableDB
from schedule_engine import build_user_schedule_payload
from tests.test_dispatch_and_maintenance import NOW
from timetable_parser import parse_ai_json_timetable
from timetable_service import apply_template_to_user
from ui_embeds import build_timetable_embed
from ui_timetable_views import PersistentTimetableView


class QueryReview(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(
            school_key="s", calendar_mode="weekly", cycle_length=5,
            offline_config={"compressed": [{
                "start": "2026-12-07", "end": "2026-12-07", "label": "Compressed Timetable",
            }]},
        )
        self.grid = {"1": [{"period": 1, "subject": "ENG"}, {"period": 5, "subject": "MATH"}],
                     "2": [{"period": 1, "subject": "BIO"}]}
        self.db.upsert_user("701", school_key="s", cycle_days=self.grid)

    def test_partial_compressed_bell_does_not_end_the_day_after_p1(self):
        parsed = parse_ai_json_timetable(json.dumps({
            "grid": self.grid,
            "bell": {"regular": {"1": "08:00-08:45", "5": "11:00-11:45"},
                     "compressed": {"1": "08:00-08:25"}},
        }), strict_periods=True)
        self.assertTrue(parsed["ok"], parsed["error"])
        apply_template_to_user(self.db, "701", parsed["template"], school_key="s")
        now = NOW.replace(hour=8, minute=26)
        today, cfg = build_user_schedule_payload(self.db, "701", mode="today", now_dt=now)
        self.assertTrue(today["info"]["is_compressed"])
        self.assertEqual([x["period"] for x in today["info"]["lessons"]], [1, 5])
        default, _ = build_user_schedule_payload(self.db, "701", mode="next_school", now_dt=now)
        card = build_timetable_embed(today, cfg)
        self.assertEqual(default["info"]["date"], "2026-12-07", card.description)
        self.assertIn("放學時間待確認", card.description)
        self.assertNotIn("08:25 完課", str(card.to_dict()))
        after, _ = build_user_schedule_payload(self.db, "701", now_dt=now.replace(hour=12))
        self.assertEqual(after["info"]["date"], "2026-12-08")

    def test_compressed_dismissal_can_be_explicit_even_with_a_missing_lesson_time(self):
        for periods, cutoff in [({"1": "08:00-08:25", "5": "10:00-10:25"}, [10, 25]),
                                ({"1": "08:00-08:25"}, [10, 25])]:
            self.db.upsert_user("701", bell_schedule={
                "regular": {"dismissal_hm": [15, 35]},
                "compressed": {"periods": periods, "dismissal_hm": cutoff},
            })
            for minute, expected in ((24, "2026-12-07"), (25, "2026-12-08")):
                payload, _ = build_user_schedule_payload(self.db, "701", now_dt=NOW.replace(hour=10, minute=minute))
                self.assertEqual(payload["info"]["date"], expected)

    async def step_at_limit(self, query, delta):
        payload, cfg = build_user_schedule_payload(self.db, "701", custom=query, now_dt=NOW)
        if payload["kind"] == "error":
            self.assertTrue(payload["message"])
            return
        card = build_timetable_embed(payload, cfg)
        self.assertIn(query, card.footer.text)
        view = PersistentTimetableView(db=self.db, cooldowns=CooldownManager(), owner_id="701",
                                       calendar_mode="weekly")
        self.addCleanup(view.stop)
        button = view.prev_day_btn if delta < 0 else view.next_day_btn
        if button.disabled:
            return
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=701), response=AsyncMock(), followup=AsyncMock(),
            message=SimpleNamespace(embeds=[card], flags=SimpleNamespace(ephemeral=True)),
            edit_original_response=AsyncMock(),
        )
        await button.callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

    async def test_previous_day_on_minimum_date(self):
        await self.step_at_limit("0001-01-01", -1)

    async def test_next_day_on_maximum_date(self):
        await self.step_at_limit("9999-12-31", 1)
