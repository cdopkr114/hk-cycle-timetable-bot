"""Round 4 audit regression tests: schedule engine, B2C2B sync, portable class packs & snapshot lifecycle."""

from __future__ import annotations

import json
import unittest
from datetime import date
from unittest.mock import patch

from class_sync_service import (
    export_class_pack_json,
    import_class_pack_json,
    join_managed_class,
    publish_class_calibration,
    publish_class_from_manager,
    sync_member_to_class,
)
from db import CooldownManager, TimetableDB
from schedule_engine import (
    calibration_cycle_length,
    get_day_info,
    sync_school_calendar,
)
from ssrf_guard import FetchBlockedError, SafeFetchResult
from tests.test_b2c2b_sync import _MockInter, _sample_template
from ui_setup import EditOfflineEventsModal, apply_template_to_user
from ui_setup_editors import EditLessonDetailModal


def _ics_feed(*entries: tuple[str, str]) -> SafeFetchResult:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0"]
    for d, s in entries:
        lines.extend(["BEGIN:VEVENT", f"DTSTART;VALUE=DATE:{d}", f"SUMMARY:{s}", "END:VEVENT"])
    lines.append("END:VCALENDAR")
    return SafeFetchResult("https://example.org/feed.ics", 200, "text/calendar", "\r\n".join(lines))


class EngineSyncPackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.cooldowns = CooldownManager()

    async def test_b04_placeholder_cycle_length_respects_5day_and_forked_7day(self) -> None:
        # 5-day template on 6-day placeholder directory school
        sch5 = {
            "calendar_mode": "offline",
            "cycle_length": 6,
            "offline_config": {"directory_source": "web_calendar", "cycle_length_placeholder": True},
        }
        self.assertEqual(
            calibration_cycle_length(sch5, {str(i): [] for i in range(1, 6)}, {"cycle_length": 5}),
            5,
        )

        # 7-day template on 6-day placeholder directory school survives holiday edit (copy-on-write fork)
        self.db.upsert_school(
            school_key="dir-ph-7",
            name="Dir Placeholder",
            short_name="DP",
            calendar_mode="offline",
            cycle_length=6,
            offline_config={"directory_source": "web_calendar", "cycle_length_placeholder": True},
        )
        tpl7 = {
            "class_name": "4A",
            "cycle_length": 7,
            "grid": {str(i): [{"period": 1, "subject": "ENG"}] for i in range(1, 8)},
        }
        apply_template_to_user(self.db, "u7", tpl7, school_key="dir-ph-7")
        modal = EditOfflineEventsModal(self.db, self.cooldowns, "u7")
        modal.holidays_input._value = "2026-12-01 Closed"
        await modal.on_submit(_MockInter("u7"))
        u7 = self.db.get_user("u7")
        fork_sch = self.db.get_school(u7["school_key"])
        self.assertEqual(calibration_cycle_length(fork_sch, u7["cycle_days"], u7["raw_class_template"]), 7)

    async def test_b05_manager_same_origin_fork_still_receives_class_calibration_broadcast(self) -> None:
        self.db.upsert_school(
            school_key="offline-b05",
            name="B05 School",
            short_name="B05",
            calendar_mode="offline",
            cycle_length=6,
            offline_config={"anchor_date": "2026-09-07", "anchor_day": 1},
        )
        apply_template_to_user(self.db, "mgr", _sample_template(), school_key="offline-b05")
        cls = publish_class_from_manager(self.db, "mgr")["class"]
        join_managed_class(self.db, "stu", cls["join_code"])

        # Manager edits same-school holidays -> forks to fork-* without publishing yet
        edit = EditOfflineEventsModal(self.db, self.cooldowns, "mgr")
        edit.holidays_input._value = "2026-09-11 School Holiday"
        await edit.on_submit(_MockInter("mgr"))
        self.assertTrue(self.db.get_user("mgr")["school_key"].startswith("fork-"))

        cal = {"anchor_date": "2026-09-07", "anchor_day": 3, "cycle_length": 6}
        res = publish_class_calibration(self.db, "mgr", cls["class_id"], cal)
        self.assertEqual(res["synced_members"], 2)
        self.assertEqual(self.db.get_user("mgr")["calibration"]["anchor_day"], 3)
        self.assertEqual(self.db.get_user("stu")["calibration"]["anchor_day"], 3)

    async def test_b06_member_resync_preserves_personal_elective_room_and_teacher_edits(self) -> None:
        self.db.upsert_school(school_key="offline-b06", name="B06", calendar_mode="offline")
        apply_template_to_user(self.db, "mgr", _sample_template(), school_key="offline-b06")
        cls = publish_class_from_manager(self.db, "mgr")["class"]
        join_managed_class(self.db, "stu", cls["join_code"])

        edit = EditLessonDetailModal(self.db, self.cooldowns, "stu", day_num=1, period_num=1)
        edit.subject_input._value = "CHEM"
        edit.teacher_input._value = "MyT"
        edit.room_input._value = "LAB2"
        await edit.on_submit(_MockInter("stu"))

        sync_member_to_class(self.db, "stu", cls)
        stu = self.db.get_user("stu")
        self.assertEqual(stu["cycle_days"]["1"][0]["room"], "LAB2")
        self.assertEqual(stu["cycle_days"]["1"][0]["teacher"], "MyT")
        self.assertIn("1:1", stu["raw_class_template"].get("personal_lesson_edits", {}))

    def test_b07_partial_dual_ics_refresh_does_not_resurrect_revoked_cycle_holiday(self) -> None:
        self.db.upsert_school(
            school_key="dual-b07",
            name="Dual ICS",
            calendar_mode="ics",
            cycle_ics_url="https://example.org/c.ics",
            events_ics_url="https://example.org/e.ics",
        )
        # First full sync: cycle has Day 1 + Holiday on 09-07; external has Sports Day on 09-08
        with patch(
            "schedule_engine.safe_fetch_text",
            side_effect=[
                _ics_feed(("20260907", "Day 1"), ("20260907", "School Holiday")),
                _ics_feed(("20260908", "Sports Day")),
            ],
        ):
            r1 = sync_school_calendar(self.db, "dual-b07", force=True)
        self.assertEqual(len(r1["event_ranges"]), 2)

        # Second sync: cycle revokes 09-07 holiday, external times out
        with patch(
            "schedule_engine.safe_fetch_text",
            side_effect=[
                _ics_feed(("20260907", "Day 1")),
                FetchBlockedError("timeout", "timeout"),
            ],
        ):
            r2 = sync_school_calendar(self.db, "dual-b07", force=True)
        summaries = [e["summary"] for e in r2["event_ranges"]]
        self.assertEqual(summaries, ["Sports Day"])
        self.assertNotIn("School Holiday", summaries)

    def test_b08_ics_refresh_expands_school_cycle_length_when_new_day_appears(self) -> None:
        self.db.upsert_school(
            school_key="grow-b08",
            name="Grow ICS",
            calendar_mode="ics",
            cycle_ics_url="https://example.org/c.ics",
            cycle_length=6,
        )
        with patch(
            "schedule_engine.safe_fetch_text",
            return_value=_ics_feed(("20260907", "Day 6"), ("20260908", "Day 7")),
        ):
            sync_school_calendar(self.db, "grow-b08", force=True)
        sch = self.db.get_school("grow-b08")
        self.assertEqual(sch["cycle_length"], 7)
        self.assertEqual(calibration_cycle_length(sch, {}), 7)

    def test_b09_calibrated_hybrid_school_still_enforces_term_end(self) -> None:
        cfg = {
            "school": {"calendar_mode": "hybrid", "cycle_length": 6},
            "offline_config": {
                "anchor_date": "2026-09-07",
                "anchor_day": 1,
                "term_end": "2026-09-11",
                "use_hk_holidays": False,
            },
            "calibration": {"anchor_date": "2026-09-07", "anchor_day": 1, "cycle_length": 6},
            "cycle_days": {"1": [{"period": 1, "subject": "ENG"}]},
        }
        info = get_day_info(cfg, date(2026, 9, 14), cal={"cycle_days": {}, "event_ranges": []})
        self.assertIsNone(info["cycle_day"])

    def test_b10_b11_b12_b13_b16_b17_class_pack_validation_and_roundtrip(self) -> None:
        # B-10: unified cycle_length in offline_config
        pack_b10 = {
            "schema_version": "b2c2b_class_pack_v1",
            "school": {
                "calendar_mode": "offline",
                "cycle_length": 6,
                "offline_config": {
                    "cycle_length": 6,
                    "anchor_date": "2026-09-07",
                    "anchor_day": 6,
                    "use_hk_holidays": False,
                },
            },
            "template": {
                "cycle_length": 7,
                "grid": {"1": [{"period": 1, "subject": "ENG"}], "7": [{"period": 1, "subject": "CHEM"}]},
            },
        }
        res10 = import_class_pack_json(self.db, "u10", json.dumps(pack_b10))
        sch10 = self.db.get_school(res10["school_key"])
        self.assertEqual(sch10["cycle_length"], 7)
        self.assertEqual(sch10["offline_config"]["cycle_length"], 7)

        # B-11: normalized duplicate snapshot date key rejected
        pack_b11 = {
            "schema_version": "b2c2b_class_pack_v1",
            "school": {
                "calendar_mode": "snapshot",
                "snapshot_cache": {"cycle_days": {"2026-09-07": 1, " 2026-09-07 ": 6}},
            },
            "template": {"grid": {"1": [{"period": 1, "subject": "ENG"}]}},
        }
        with self.assertRaises(ValueError):
            import_class_pack_json(self.db, "u11", json.dumps(pack_b11))

        # B-12: odd_even snapshot_cache slot weekday mismatch rejected
        pack_b12 = {
            "schema_version": "b2c2b_class_pack_v1",
            "school": {
                "calendar_mode": "odd_even",
                "cycle_length": 10,
                "snapshot_cache": {"cycle_days": {"2026-09-07": 7}},
            },
            "template": {"cycle_length": 10, "grid": {"6": [{"period": 1, "subject": "ENG"}]}},
        }
        with self.assertRaises(ValueError):
            import_class_pack_json(self.db, "u12", json.dumps(pack_b12))

        # B-13: anchor_week-only calibration on ICS school rejected
        pack_b13 = {
            "schema_version": "b2c2b_class_pack_v1",
            "school": {"calendar_mode": "ics", "cycle_length": 6},
            "template": {"grid": {"1": [{"period": 1, "subject": "ENG"}]}},
            "class_calibration": {"anchor_date": "2026-09-07", "anchor_week": "A", "cycle_length": 6},
        }
        with self.assertRaises(ValueError):
            import_class_pack_json(self.db, "u13", json.dumps(pack_b13))

        # B-16 / C-12: publish_class_calibration rejects >366 suspended dates
        too_many_days = [date.fromordinal(date(2026, 1, 1).toordinal() + i).isoformat() for i in range(367)]
        with self.assertRaises(ValueError):
            publish_class_calibration(
                self.db,
                "u10",
                res10["class"]["class_id"],
                {"anchor_date": "", "anchor_day": None, "cycle_length": 7, "suspended_dates": too_many_days},
            )

        # B-17: near-512KiB pack that expands beyond 512KiB after normalization is rejected at import,
        # and normal pack survives import -> export -> re-import cleanly
        oversized_pack = {
            "schema_version": "b2c2b_class_pack_v1",
            "school": {"calendar_mode": "weekly"},
            "template": {"grid": {"1": [{"period": 1, "subject": "ENG", "teacher": "x" * 524000}]}},
        }
        with self.assertRaises(ValueError):
            import_class_pack_json(self.db, "u17_big", json.dumps(oversized_pack, separators=(",", ":")))

        exported = export_class_pack_json(self.db, res10["class"]["class_id"], "u10")
        self.assertLessEqual(len(exported.encode("utf-8")), 512 * 1024)
        reimported = import_class_pack_json(self.db, "u17_ok", exported)
        self.assertEqual(self.db.get_school(reimported["school_key"])["cycle_length"], 7)

    def test_b14_b15_snapshot_exact_sha_priority_and_deduped_adoption(self) -> None:
        s_a = self.db.create_calendar_snapshot(
            school_name="Snap School",
            academic_year="2026-27",
            calendar_payload={"cycle_days": {"2026-09-07": 1}, "event_ranges": []},
            source_url="https://example.edu.hk/cal.pdf",
            source_sha256="hash_1",
            creator_user_id="c1",
            initial_adopt_count=30,
        )
        s_b = self.db.create_calendar_snapshot(
            school_name="Snap School",
            academic_year="2026-27",
            calendar_payload={"cycle_days": {"2026-09-07": 3}, "event_ranges": []},
            source_url="https://example.edu.hk/cal.pdf",
            source_sha256="hash_2",
            creator_user_id="c2",
            initial_adopt_count=1,
        )
        matched = self.db.find_snapshot_by_exact_source(
            source_url="https://example.edu.hk/cal.pdf",
            source_sha256="hash_2",
            academic_year="2026-27",
        )
        self.assertEqual(matched["snapshot_id"], s_b["snapshot_id"])

        # B-15: single student toggling schools cannot inflate adopt_count, and unreferenced snapshot is cleaned on creator delete
        self.db.upsert_school(school_key="other-sch", name="Other", calendar_mode="offline")
        self.db.adopt_calendar_snapshot("stu_toggle", s_b["snapshot_id"])
        self.assertEqual(self.db.get_calendar_snapshot(s_b["snapshot_id"])["adopt_count"], 2)
        self.db.bind_existing_school("stu_toggle", "other-sch")
        self.db.adopt_calendar_snapshot("stu_toggle", s_b["snapshot_id"])
        self.assertEqual(self.db.get_calendar_snapshot(s_b["snapshot_id"])["adopt_count"], 2)

        # Once stu_toggle leaves s_b, deleting creator c2 deletes unreferenced s_b even though adopt_count was 2
        self.db.bind_existing_school("stu_toggle", "other-sch")
        self.db.upsert_user("c2", class_name="4A")
        stats = self.db.delete_user_data("c2")
        self.assertEqual(stats["deleted_snapshots"], 1)
        self.assertIsNone(self.db.get_calendar_snapshot(s_b["snapshot_id"]))


if __name__ == "__main__":
    unittest.main()
