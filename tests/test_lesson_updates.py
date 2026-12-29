"""Check the profile, template and reminders as seen through both lesson forms."""

import unittest
from unittest.mock import patch

from db import CooldownManager, TimetableDB
from hk_holidays import build_auto_day_reminders
from tests.test_b2c2b_sync import _MockInter
from ui_setup_editors import AddLessonModal, EditLessonDetailModal


class LessonUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.args = (self.db, CooldownManager(), "student")
        rows = [{"period": 2, "subject": "PE", "time": "09:00-09:35", "note": "Gym"}]
        self.db.upsert_user(
            "student", cycle_days={"1": rows}, language="en",
            raw_class_template={"grid": {"1": rows}, "cycle_length": 1},
            day_tips={"1": build_auto_day_reminders(rows, lang="zh-Hans"), "2": "Bring a book"},
            bell_schedule={"regular": {"periods": {"1": "08:15-08:50"}}},
        )

    def profile(self):
        return self.db.get_user("student")

    def add_form(self):
        form = AddLessonModal(*self.args, day_num=1)
        form.period_input._value = "P1"
        form.subject_input._value = " ict "
        form.teacher_input._value = " T01 "
        return form

    async def test_add_sorts_both_grids_and_only_clears_the_previous_auto_tip(self):
        form = self.add_form()
        with patch.object(self.db, "upsert_user", wraps=self.db.upsert_user) as write:
            await form.on_submit(_MockInter("student"))
        write.assert_called_once()
        user = self.profile()
        self.assertEqual(user["day_tips"], {"2": "Bring a book"})
        self.assertEqual(user["cycle_days"], user["raw_class_template"]["grid"])
        first, second = user["cycle_days"]["1"]
        self.assertEqual((first["period"], first["subject"], first["teacher"], first["time"]),
                         (1, "ICT", "T01", "08:15-08:50"))
        self.assertEqual(second["period"], 2)

    async def test_update_preserves_custom_tip_and_time_without_a_matching_bell(self):
        form = EditLessonDetailModal(*self.args, day_num=1, period_num=2)
        self.db.upsert_user("student", day_tips={"1": "Training after school"})
        form.room_input._value = "Hall"
        await form.on_submit(_MockInter("student"))
        user = self.profile()
        self.assertEqual(user["day_tips"], {"1": "Training after school"})
        self.assertEqual(user["cycle_days"], user["raw_class_template"]["grid"])
        row, = user["cycle_days"]["1"]
        self.assertEqual((row["note"], row["room"], row["time"]), ("Gym", "Hall", "09:00-09:35"))

    async def test_delete_last_period_keeps_empty_day_in_both_grids(self):
        form = EditLessonDetailModal(*self.args, day_num=1, period_num=2)
        form.subject_input._value = ""
        await form.on_submit(_MockInter("student"))
        user = self.profile()
        self.assertEqual(user["cycle_days"], {"1": []})
        self.assertEqual(user["raw_class_template"]["grid"], {"1": []})
        self.assertEqual(user["day_tips"], {"2": "Bring a book"})

    async def test_delayed_add_cannot_overwrite_a_period_filled_from_another_device(self):
        pending = self.add_form()
        other = self.add_form()
        other.subject_input._value = "ENG"
        await other.on_submit(_MockInter("student"))
        before = self.profile()
        event = _MockInter("student")
        with patch.object(self.db, "upsert_user", wraps=self.db.upsert_user) as write:
            await pending.on_submit(event)
        write.assert_not_called()
        self.assertIn("already has a lesson", event.response.sent[0]["content"])
        self.assertEqual(self.profile(), before)

    async def test_failure_after_writing_rolls_back_lesson_template_and_tip(self):
        before = self.profile()
        form = self.add_form()
        upsert = self.db.upsert_user

        def fail_after_write(*args, **kwargs):
            upsert(*args, **kwargs)
            raise RuntimeError("interrupted save")

        with patch.object(self.db, "upsert_user", side_effect=fail_after_write):
            with self.assertRaisesRegex(RuntimeError, "interrupted save"):
                await form.on_submit(_MockInter("student"))
        self.assertEqual(self.profile(), before)

    async def test_cleared_day_stays_quiet_through_backup_and_class_sync(self):
        from datetime import datetime
        from class_sync_service import publish_class_from_manager, join_managed_class
        from notification_service import delivery_decision
        from schedule_engine import build_user_schedule_payload, get_tz
        from timetable_parser import parse_ai_json_timetable
        from timetable_service import apply_template_to_user
        from ui_setup_editors import build_user_backup_json

        self.db.upsert_school(school_key="weekly", calendar_mode="weekly", cycle_length=5,
                              offline_config={"use_hk_holidays": False})
        grid = {"1": [{"period": 1, "subject": "PE"}], "2": [{"period": 1, "subject": "ENG"}]}
        apply_template_to_user(self.db, "student", {"grid": grid, "class_name": "4A", "cycle_length": 5},
                               school_key="weekly")
        form = EditLessonDetailModal(*self.args, day_num=1, period_num=1)
        form.subject_input._value = ""
        await form.on_submit(_MockInter("student"))
        restored = parse_ai_json_timetable(build_user_backup_json(self.profile()))["template"]
        apply_template_to_user(self.db, "restored", restored, school_key="weekly")
        cls = publish_class_from_manager(self.db, "student")["class"]
        join_managed_class(self.db, "member", cls["join_code"])
        for uid in ("student", "restored", "member"):
            for day, expected in ((7, "skip"), (9, "send")):
                payload, _ = build_user_schedule_payload(
                    self.db, uid, mode="today", now_dt=datetime(2026, 9, day, 8, tzinfo=get_tz()))
                self.assertEqual(payload["info"]["explicitly_empty"], day == 7)
                self.assertEqual(delivery_decision(payload, self.db.get_user(uid)), expected)
        await self.add_form().on_submit(_MockInter("student"))
        self.assertEqual(self.profile()["cycle_days"]["1"][0]["subject"], "ICT")
