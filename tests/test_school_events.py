"""Ordinary school calendar titles, shared caches and the reminder actually selected."""
from datetime import datetime
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from calendar_service import publish_snapshot
from db import TimetableDB
from ics_utils import _classify_event_tags
from notification_service import delivery_decision
from profile_guard import timetable_revision
from schedule_engine import build_user_schedule_payload
from tests.test_hktt_calendar import validate
from tests.test_r4_engine_sync_packs import _ics_feed

MONDAY = datetime(2027, 1, 18, 21, tzinfo=ZoneInfo("Asia/Hong_Kong"))
GRID = {str(n): [{"period": p, "subject": s} for p, s in enumerate(
    ("ENG", "CHIN", "ICT", "MATH", "CHEM", "HIST", "PE"), 1)] for n in range(1, 7)}


class SchoolEventTests(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="s", name="Example School", calendar_mode="ics",
                              cycle_ics_url="https://example.org/c.ics", cycle_length=6)
        for uid, name in (("4", "4A"), ("6", "S.6B")):
            self.db.upsert_user(uid, school_key="s", class_name=name, cycle_days=GRID)
            self.db.update_user_dm_push(uid, enabled=True, push_time="21:00")

    def query(self, uid="4", mode="tomorrow", now=MONDAY):
        return build_user_schedule_payload(self.db, uid, mode=mode, now_dt=now)[0]

    def test_grade_scoped_exam_and_day_off_on_one_shared_feed(self):
        feed = _ics_feed(("20270119", "Day 3"), ("20270119", "S6 Mock Examination"),
                         ("20270120", "Day 4"), ("20270120", "中六放假自修"),
                         ("20270121", "Day 5"), ("20270121", "S6 No School"),
                         ("20270122", "Day 6"), ("20270122", "S1–S5 Uniform Test"))
        with patch("schedule_engine.safe_fetch_text", return_value=feed) as fetch:
            for uid, slots, decision in (("4", [3, 4, 5, None], "send"),
                                         ("6", [None, None, None, 6], "skip"),
                                         ("4", [3, 4, 5, None], "send")):
                with self.subTest(uid=uid):
                    card = self.query(uid)
                    self.assertEqual(delivery_decision(card, self.db.get_user(uid)), decision)
                    self.assertEqual(len(card["info"]["lessons"]), 7 if uid == "4" else 0)
                    self.assertIn("S6 Mock Examination", card["info"]["events"])
                    days = self.query(uid, "week")["days"][1:5]
                    self.assertEqual([x["cycle_day"] for x in days], slots)
                    self.assertEqual(self.query(uid, "next_school")["info"]["cycle_day"], 3 if uid == "4" else 6)
        fetch.assert_called_once()

    def test_unrelated_event_never_shifts_anchor_or_mutes_reminder(self):
        for title in ("中六模擬考試", "S6 No School", "暫停課後活動",
                      "各級下午回家備考-半日課、測考前暫停課後活動",
                      "中四多元出路晩會及派發統測成績表", "派發統測成績表"):
            with self.subTest(title=title):
                result = validate("cycle", anchor_date="2027-01-18", anchor_day=2, cycle_length=6,
                                  special_events=[{"date":"2027-01-19", "label":title}])
                self.assertTrue(result["ok"], result["error"])
                publish_snapshot(self.db, "4", timetable_revision(self.db.get_user("4")), result["draft"])
                card = self.query()
                self.assertEqual(card["info"]["cycle_day"], 3)
                self.assertEqual(delivery_decision(card, self.db.get_user("4")), "send")
                self.assertEqual(self.query(mode="day_after")["info"]["cycle_day"], 4)

    def test_grade_filter_also_applies_to_snapshot_exam_ranges(self):
        result = validate("cycle", anchor_date="2027-01-18", anchor_day=2, cycle_length=6,
                          exams=[{"date":"2027-01-19", "label":"中六模擬考試"}])
        self.assertTrue(result["ok"], result["error"])
        publish_snapshot(self.db, "4", timetable_revision(self.db.get_user("4")), result["draft"])
        self.assertEqual(self.query()["info"]["cycle_day"], 3)
        self.assertEqual(self.query(mode="day_after")["info"]["cycle_day"], 4)
        self.db.upsert_user("4", class_name="中六甲")
        self.assertTrue(self.query()["info"]["is_exam"])
        self.assertEqual(self.query(mode="day_after")["info"]["cycle_day"], 3)

    def test_preexisting_snapshot_is_corrected_on_read(self):
        from schedule_rules import get_day_info
        cfg = {"student":{"class_name":"中四甲"}, "school":{"calendar_mode":"snapshot"},
               "offline_config":{"anchor_date":"2027-01-18","anchor_day":2,"cycle_length":6}}
        for title, old in (("派發統測成績表","exam"),("暫停課後活動","holiday"),("中六模擬考試","exam")):
            cal = {"event_ranges":[{"summary":title,"tags":[old],"start":"2027-01-19","end":"2027-01-19"}]}
            self.assertEqual(get_day_info(cfg, "2027-01-20", cal)["cycle_day"], 4)
            self.assertEqual(cal["event_ranges"][0]["tags"], [old])

    def test_summer_vacation_after_user_calibration(self):
        self.db.update_user_calibration("4", {"anchor_day":2, "anchor_date":"2027-07-12",
                                                "cycle_length":6,"suspended_dates":[]})
        for label in ("暑假", "暑假 (19/7-31/8)", "寒假"):
            self.assertIn("holiday", _classify_event_tags(label))
        feed = _ics_feed(("20270712", "Day 2"), ("20270713", "Day 3"), ("20270719", "暑假"))
        with patch("schedule_engine.safe_fetch_text", return_value=feed):
            card = self.query(now=MONDAY.replace(month=7))
        self.assertTrue(card["info"]["is_holiday"])
        self.assertEqual(delivery_decision(card, self.db.get_user("4")), "skip")
        from schedule_rules import get_day_info
        cfg = {"school":{"calendar_mode":"ics"}, "calibration":self.db.get_user("4")["calibration"]}
        cal = {"event_ranges":[{"summary":"暑假","tags":["school_event"],
                                "start":"2027-07-19","end":"2027-08-31"}]}
        self.assertTrue(get_day_info(cfg, "2027-08-02", cal)["is_holiday"])

    def test_preserve_real_closures_and_ordinary_activities(self):
        for title in ("暑假功課", "暑假後復課", "暑假活動", "暫停課外活動", "派發考試成績表"):
            self.assertEqual(_classify_event_tags(title), ["school_event"], title)
        self.assertIn("holiday", _classify_event_tags("全校停課，暫停課後活動"))
        self.assertIn("exam", _classify_event_tags("期末考試及派發統測成績表"))
        from calendar_events import event_for_grade
        for title in ("中一至中五統測", "S.1-S.5 Exam", "S1-5 Exams", "S1, S4 & S6 Exams", "全校考試"):
            self.assertIn("exam", event_for_grade({"summary":title, "tags":["exam"]}, 4)["tags"])
