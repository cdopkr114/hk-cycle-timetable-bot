import unittest

from db import CooldownManager, TimetableDB
from schedule_engine import build_user_schedule_payload
from tests.test_b2c2b_sync import _MockInter
from ui_embeds import build_timetable_embed
from ui_setup import OfflineCalendarModal, OddEvenCalendarModal, WeeklyCalendarModal


class MobileCalendarTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)

    async def submit(self, uid, kind, value, dates):
        modal = kind(self.db, CooldownManager(), uid)
        modal.school_name._value = "Example"
        if hasattr(modal, "cycle_len"):
            modal.cycle_len._value = "6"
        if hasattr(modal, "anchor_info"):
            modal.anchor_info._value = "2026-09-01 " + ("Day 1" if kind is OfflineCalendarModal else "Week A")
        modal.hk_holidays._value = value
        modal.custom_holidays._value = dates
        inter = _MockInter(uid)
        await modal.on_submit(inter)
        return inter.response

    async def test_initial_exams_and_holidays_are_distinct(self):
        for kind in (OfflineCalendarModal, OddEvenCalendarModal, WeeklyCalendarModal):
            for lang, label in (("zh-Hant", "考試日"), ("zh-Hans", "考试"), ("en", "Exam")):
                uid = kind.__name__ + lang
                with self.subTest(uid=uid):
                    self.db.upsert_user(uid, language=lang)
                    res = await self.submit(uid, kind, "Yes", f"2026-09-02 {label}, 2026-09-03 Holiday")
                    self.assertTrue(res.edits)
                    for date, flag in (("2026-09-02", "is_exam"), ("2026-09-03", "is_holiday")):
                        payload, cfg = build_user_schedule_payload(self.db, uid, custom=date)
                        info = payload["info"]
                        self.assertTrue(info[flag])
                        self.assertNotEqual(info["is_exam"], info["is_holiday"])
                        self.assertNotIn("今天是", build_timetable_embed(payload, cfg).fields[0].value)

    async def test_mistyped_toggle_and_ambiguous_dates_do_not_save(self):
        for value, dates in (("Yse", ""), ("否", "2026-09-02 期末考試"),
                             ("否", "2026-09-02 期末考"), ("No", "2026-09-02 Final Test"),
                             ("No", "2026-09-02 Exam, 2026-09-02 Holiday")):
            res = await self.submit("user", OfflineCalendarModal, value, dates)
            self.assertTrue(res.sent[0]["ephemeral"])
            self.assertIsNone(self.db.get_user("user"))

    async def test_edit_preserves_old_calendar_on_conflicts(self):
        from ui_setup import EditOfflineEventsModal
        for kind in (WeeklyCalendarModal, OddEvenCalendarModal, OfflineCalendarModal):
            uid = kind.__name__
            self.db.upsert_user(uid, language="en")
            await self.submit(uid, kind, "No", "2026-09-03 Exam, 2026-09-08 考後假期")
            original = self.db.get_school(self.db.get_user(uid)["school_key"])
            for h in ("2026-09-02..2026-09-03 Holiday", "2026-09-05 考試", "2026-09-05 Final Test"):
                f = EditOfflineEventsModal(self.db, CooldownManager(), uid)
                f.holidays_input._value = h
                f.exams_input._value = "2026-09-03..2026-09-04 Exam"
                event = _MockInter(uid)
                await f.on_submit(event)
                self.assertIn("2026-09-", event.response.sent[-1]["content"])
                self.assertEqual(self.db.get_school(self.db.get_user(uid)["school_key"]), original)
            p, cfg = build_user_schedule_payload(self.db, uid, custom="2026-09-03")
            p["info"]["is_holiday"] = True
            for payload in (p, {"kind": "week", "days": [p["info"]]}):
                e = build_timetable_embed(payload, cfg)
                self.assertIn("overlap", e.fields[0].value)
                self.assertNotIn("no classes", e.fields[0].value)
