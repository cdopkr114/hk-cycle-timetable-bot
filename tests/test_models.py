"""Detect drift between the typed records and the dictionaries emitted by HKTT."""

import unittest
from datetime import datetime
from typing import get_args

from db import TimetableDB
from models import DayInfo, Lesson, SchedulePayload, School, UserProfile
from schedule_engine import build_user_schedule_payload


class ModelTests(unittest.TestCase):
    def assert_shape(self, model, data):
        self.assertEqual(model.__required_keys__ - data.keys(), set())
        self.assertEqual(data.keys() - model.__annotations__.keys(), set())

    def test_decoded_records_and_schedule_variants(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        now = datetime(2026, 9, 7, 8, 0)
        variants = {get_args(model.__annotations__["kind"])[0]: model for model in get_args(SchedulePayload)}
        empty, _ = build_user_schedule_payload(db, "42", now_dt=now)
        self.assert_shape(variants["unconfigured"], empty)
        school = db.upsert_school(school_key="demo", name="Example", calendar_mode="weekly", cycle_length=5)
        self.assert_shape(School, school)
        user = db.upsert_user("42", school_key="demo", cycle_days={"1": [{"period": 1, "subject": "PE"}]})
        self.assert_shape(UserProfile, user)
        for mode, query, kind in (
            ("today", "", "single"), ("week", "", "week"),
            ("custom", "Day 1", "cycle"), ("custom", "invalid-date", "error"),
        ):
            with self.subTest(kind=kind):
                payload, _ = build_user_schedule_payload(db, "42", now_dt=now, mode=mode, custom=query)
                self.assertEqual(payload["kind"], kind)
                self.assert_shape(variants[kind], payload)
                if kind == "single":
                    self.assert_shape(DayInfo, payload["info"])
                    self.assert_shape(Lesson, payload["info"]["lessons"][0])
