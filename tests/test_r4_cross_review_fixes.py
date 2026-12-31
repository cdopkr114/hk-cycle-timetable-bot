"""Round 4 Codex cross-review regression tests (P0-01, P1-01..P1-07, P2-01..P2-12)."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from class_sync_service import (
    export_class_pack_json,
    import_class_pack_json,
    join_managed_class,
    publish_class_from_manager,
)
from db import CooldownManager, TimetableDB
from ics_utils import parse_ics_events
from scan_hk_schools import _save_discovered_school
from schedule_engine import calibration_cycle_length, discover_school_ics, make_school_key, sync_school_calendar
from ssrf_guard import SafeFetchResult
from ui_setup import (
    ElectivePickerView,
    MoreMenuView,
    PasteAiJsonModal,
    PersonalMenuView,
    SetupDashboardView,
    ShareCodeRedeemModal,
    WebsiteIcsModal,
    apply_template_to_user,
)
from ui_setup_editors import _sync_raw_template_lesson, build_user_backup_json


class _MockResponse:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.modals: list = []
        self.deferred = False

    async def send_message(self, content=None, *, embed=None, view=None, file=None, ephemeral=False):
        self.sent.append({"content": content, "embed": embed, "view": view, "file": file, "ephemeral": ephemeral})

    async def edit_message(self, content=None, *, embed=None, view=None):
        self.edits.append({"content": content, "embed": embed, "view": view})

    async def send_modal(self, modal):
        self.modals.append(modal)

    async def defer(self, **kwargs):
        self.deferred = True


class _MockUser:
    def __init__(self, uid: str) -> None:
        self.id = int(uid) if uid.isdigit() else uid


class _MockInter:
    def __init__(self, uid: str) -> None:
        self.user = _MockUser(uid)
        self.response = _MockResponse()
        self.guild_id = 123456
        self.channel = None

    async def edit_original_response(self, **kwargs):
        self.response.edits.append(kwargs)


def _sample_elective_template(
    *,
    class_name: str = "4A",
    elective_groups: dict | None = None,
    day2_p3_group: str = "X1",
) -> dict:
    groups = elective_groups or {
        "X1": [
            {"subject": "CHEM", "teacher": "Mr Chan", "room": "LAB-1"},
            {"subject": "BIO", "teacher": "Ms Lee", "room": "LAB-2"},
        ]
    }
    return {
        "class_name": class_name,
        "homeroom": "401",
        "cycle_length": 6,
        "bell_schedule": {
            "regular": {
                "periods": [
                    {"period": 1, "start": "08:15", "end": "08:55"},
                    {"period": 2, "start": "08:55", "end": "09:35"},
                    {"period": 3, "start": "09:50", "end": "10:30"},
                ]
            }
        },
        "subjects": {"CHIN": {"name": "中文", "emoji": "📖"}},
        "elective_groups": groups,
        "grid": {
            "1": [
                {"period": 1, "subject": "CHIN", "room": "401", "teacher": "Mr Ho"},
                {"period": 2, "subject": "X1", "room": "", "teacher": ""},
            ],
            "2": [
                {"period": 1, "subject": "CHIN", "room": "401", "teacher": "Mr Ho"},
                {"period": 3, "subject": day2_p3_group, "room": "", "teacher": ""},
            ],
        },
    }


class CrossReviewRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = TimetableDB(Path(self._tmp.name) / "test.db")
        self.cooldowns = CooldownManager()

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def _seed_school(self, key: str = "offline-s1", mode: str = "offline", cycle_length: int = 6) -> dict:
        return self.db.upsert_school(
            school_key=key,
            name="Test School",
            short_name="TS",
            calendar_mode=mode,
            cycle_length=cycle_length,
            offline_config={
                "cycle_length": cycle_length,
                "anchor_date": "2026-09-01",
                "anchor_day": 1,
                "use_hk_holidays": True,
                "school_weekdays": [0, 1, 2, 3, 4],
                "holidays": [],
                "exams": [],
                "compressed": [],
            },
        )

    # ---------- P0-01 ----------
    def test_p0_01_all_python_files_compile_under_python_311(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        py_files = sorted(list((repo_root / "src").glob("*.py")) + list((repo_root / "tests").glob("*.py")))
        self.assertGreater(len(py_files), 10)
        for p in py_files:
            src = p.read_text(encoding="utf-8")
            try:
                ast.parse(src, filename=str(p), feature_version=(3, 11))
            except SyntaxError as err:
                self.fail(f"Python 3.11 syntax error in {p.name}:{err.lineno}: {err.msg}")

    # ---------- P1-01 ----------
    def test_p1_01_elective_picker_confirm_preserves_migrated_personal_edits_and_nonce(self) -> None:
        async def _run() -> None:
            self._seed_school("offline-a")
            tpl = _sample_elective_template()
            apply_template_to_user(self.db, "1001", tpl, school_key="offline-a")
            pub = publish_class_from_manager(self.db, "1001", change_note="init")
            join_code = pub["class"]["join_code"]

            # Student joins, picks CHEM, adds personal room edit LAB-B on Day 2 P3
            joined1 = join_managed_class(self.db, "2001", join_code)
            assert joined1 is not None
            stu = self.db.get_user("2001")
            assert stu is not None
            raw_tpl = dict(stu["raw_class_template"])
            raw_tpl["personal_lesson_edits"] = {"2:3": {"option": "CHEM", "room": "LAB-B", "teacher": "Mr Chan"}}
            self.db.upsert_user("2001", raw_class_template=raw_tpl)

            # Student re-joins same class and confirms unchanged elective in ElectivePickerView
            joined2 = join_managed_class(self.db, "2001", join_code)
            assert joined2 is not None
            picker = ElectivePickerView(
                self.db, "2001", joined2["template"], self.cooldowns, source_user=joined2["user"]
            )
            inter = _MockInter("2001")
            await picker.confirm_btn.callback(inter)

            after = self.db.get_user("2001")
            assert after is not None
            d2_p3 = next(l for l in after["cycle_days"]["2"] if l["period"] == 3)
            self.assertEqual(d2_p3["subject"], "CHEM")
            self.assertEqual(d2_p3["room"], "LAB-B")
            self.assertEqual(
                after["raw_class_template"].get("personal_lesson_edits", {}).get("2:3", {}).get("room"),
                "LAB-B",
            )

            # Switching elective to BIO drops the stale CHEM personal room edit
            picker2 = ElectivePickerView(self.db, "2001", after["raw_class_template"], self.cooldowns, source_user=after)
            picker2.selected["X1"] = "BIO"
            await picker2.confirm_btn.callback(_MockInter("2001"))
            after_bio = self.db.get_user("2001")
            assert after_bio is not None
            d2_p3_bio = next(l for l in after_bio["cycle_days"]["2"] if l["period"] == 3)
            self.assertEqual(d2_p3_bio["subject"], "BIO")
            self.assertEqual(d2_p3_bio["room"], "LAB-2")
            self.assertNotIn("personal_lesson_edits", after_bio["raw_class_template"])

            # Direct import_nonce survives ElectivePickerView confirm
            u_imp, needs = apply_template_to_user(self.db, "3001", tpl, school_key="offline-a")
            self.assertTrue(needs)
            orig_nonce = u_imp["raw_class_template"].get("import_nonce")
            self.assertTrue(orig_nonce)
            p_imp = ElectivePickerView(self.db, "3001", tpl, self.cooldowns, source_user=u_imp)
            await p_imp.confirm_btn.callback(_MockInter("3001"))
            self.assertEqual(self.db.get_user("3001")["raw_class_template"].get("import_nonce"), orig_nonce)

        asyncio.run(_run())

    # ---------- P1-02 ----------
    def test_p1_02_personal_edits_do_not_migrate_across_different_class_or_school(self) -> None:
        self._seed_school("offline-a")
        self._seed_school("offline-b")
        tpl_a = _sample_elective_template(
            class_name="4A",
            elective_groups={"X1": [{"subject": "CHEM", "teacher": "Mr A", "room": "LAB-1"}]},
        )
        tpl_b = _sample_elective_template(
            class_name="4B",
            elective_groups={"X1": [{"subject": "CHEM", "teacher": "Mr B", "room": "LAB-B"}]},
        )
        apply_template_to_user(self.db, "1001", tpl_a, school_key="offline-a")
        cls_a = publish_class_from_manager(self.db, "1001")["class"]
        apply_template_to_user(self.db, "1002", tpl_b, school_key="offline-b")
        cls_b = publish_class_from_manager(self.db, "1002")["class"]

        join_managed_class(self.db, "2002", cls_a["join_code"])
        stu = self.db.get_user("2002")
        assert stu is not None
        raw_tpl = dict(stu["raw_class_template"])
        raw_tpl["personal_lesson_edits"] = {"1:2": {"option": "CHEM", "room": "LAB-A", "teacher": "Mr A"}}
        self.db.upsert_user("2002", raw_class_template=raw_tpl)

        # Join Class B in School B -> MUST NOT carry over LAB-A from Class A
        join_managed_class(self.db, "2002", cls_b["join_code"])
        after = self.db.get_user("2002")
        assert after is not None
        d1_p2 = next(l for l in after["cycle_days"]["1"] if l["period"] == 2)
        self.assertEqual(d1_p2["room"], "LAB-B")
        self.assertNotIn("personal_lesson_edits", after["raw_class_template"])

    # ---------- P2-06 ----------
    def test_p2_06_reordered_duplicate_electives_remap_and_preserve_personal_edits(self) -> None:
        self._seed_school("offline-dup")
        tpl_v1 = _sample_elective_template(
            elective_groups={
                "X1": [
                    {"subject": "CHEM", "teacher": "Mr A", "room": "R101"},
                    {"subject": "CHEM", "teacher": "Mr B", "room": "R102"},
                ]
            }
        )
        apply_template_to_user(self.db, "1010", tpl_v1, school_key="offline-dup")
        cls = publish_class_from_manager(self.db, "1010")["class"]

        join_managed_class(self.db, "2010", cls["join_code"])
        stu = self.db.get_user("2010")
        assert stu is not None
        raw_tpl = dict(stu["raw_class_template"])
        raw_tpl["selected_electives"] = {"X1": "CHEM#2"}
        raw_tpl["personal_lesson_edits"] = {"1:2": {"option": "CHEM#2", "room": "LAB-CUSTOM", "teacher": "Mr B"}}
        self.db.upsert_user("2010", raw_class_template=raw_tpl)

        # Manager swaps the two CHEM options so Mr B becomes CHEM#1
        tpl_v2 = _sample_elective_template(
            elective_groups={
                "X1": [
                    {"subject": "CHEM", "teacher": "Mr B", "room": "R102"},
                    {"subject": "CHEM", "teacher": "Mr A", "room": "R101"},
                ]
            }
        )
        apply_template_to_user(self.db, "1010", tpl_v2, school_key="offline-dup")
        publish_class_from_manager(self.db, "1010", class_id=cls["class_id"], change_note="reorder chem")

        stu_after = self.db.get_user("2010")
        assert stu_after is not None
        self.assertEqual(stu_after["raw_class_template"]["selected_electives"]["X1"], "CHEM#1")
        self.assertEqual(
            stu_after["raw_class_template"]["personal_lesson_edits"]["1:2"]["option"],
            "CHEM#1",
        )
        d1_p2 = next(l for l in stu_after["cycle_days"]["1"] if l["period"] == 2)
        self.assertEqual(d1_p2["room"], "LAB-CUSTOM")

    # ---------- P1-03 ----------
    def test_p1_03_dual_ics_bind_and_directory_rescan_persist_external_events(self) -> None:
        cyc_url = "https://school.edu.hk/cycle.ics"
        ev_url = "https://school.edu.hk/events.ics"
        s_key = make_school_key(cyc_url)

        # Path A: Initial bind via WebsiteIcsModal persists external_events separately
        async def _bind() -> None:
            modal = WebsiteIcsModal(self.db, self.cooldowns, "4001")
            modal._bind_school(
                {
                    "school_key": s_key,
                    "name_hint": "Dual School",
                    "calendar_page_url": "https://school.edu.hk/cal",
                    "cycle_ics_url": cyc_url,
                    "events_ics_url": ev_url,
                    "cycle_length": 6,
                    "cycle_days": {"2027-01-04": 1},
                    "event_ranges": [
                        {"start": "2027-01-10", "end": "2027-01-10", "summary": "External Picnic", "tags": ["holiday"]},
                        {"start": "2027-01-05", "end": "2027-01-05", "summary": "Revoked Cycle Holiday", "tags": ["holiday"]},
                    ],
                    "external_events": [
                        {"start": "2027-01-10", "end": "2027-01-10", "summary": "External Picnic", "tags": ["holiday"]},
                    ],
                },
                "Dual School",
            )

        asyncio.run(_bind())
        sch = self.db.get_school(s_key)
        assert sch is not None
        self.assertEqual([e["summary"] for e in (sch["cache_external_events"] or [])], ["External Picnic"])

        # Now cycle.ics revokes "Revoked Cycle Holiday" while events.ics temporarily fails
        cyc_ics_v2 = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:d1\r\nDTSTART;VALUE=DATE:20270104\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )

        def _fake_fetch(url: str, **kwargs):
            if url == cyc_url:
                return SafeFetchResult(final_url=url, status=200, body=cyc_ics_v2, content_type="text/calendar")
            raise OSError("events feed timeout")

        with patch("schedule_engine.safe_fetch_text", side_effect=_fake_fetch):
            sync_school_calendar(self.db, s_key, force=True)

        sch_after = self.db.get_school(s_key)
        assert sch_after is not None
        summaries = [e["summary"] for e in sch_after["cache_events"]]
        self.assertIn("External Picnic", summaries)
        self.assertNotIn("Revoked Cycle Holiday", summaries)

        # Path B: Directory rescan updates external_events so removed external event does not return
        _save_discovered_school(
            self.db,
            "ics_cycle_ok",
            {"name": "Dual School", "short_name": "DS", "url": "https://school.edu.hk", "host": "school.edu.hk", "level": "SECONDARY"},
            {
                "school_key": s_key,
                "name_hint": "Dual School",
                "calendar_page_url": "https://school.edu.hk/cal",
                "cycle_ics_url": cyc_url,
                "events_ics_url": ev_url,
                "cycle_length": 6,
                "cycle_days": {"2027-01-04": 1},
                "event_ranges": [
                    {"start": "2027-01-12", "end": "2027-01-12", "summary": "New Sports Day", "tags": ["holiday"]},
                ],
                "external_events": [
                    {"start": "2027-01-12", "end": "2027-01-12", "summary": "New Sports Day", "tags": ["holiday"]},
                ],
            },
        )
        # Note: _bind_school marked the initial school user_submitted_ics=True, so verify directory rescan
        # directly on a directory-owned dual-ICS school as well.
        dir_cyc_url = "https://dirschool.edu.hk/cycle.ics"
        dir_ev_url = "https://dirschool.edu.hk/events.ics"
        dir_key = make_school_key(dir_cyc_url)
        dir_entry = {
            "name": "Dir Dual",
            "short_name": "DD",
            "url": "https://dirschool.edu.hk",
            "host": "dirschool.edu.hk",
            "level": "SECONDARY",
        }
        _save_discovered_school(
            self.db,
            "ics_cycle_ok",
            dir_entry,
            {
                "school_key": dir_key,
                "name_hint": "Dir Dual",
                "calendar_page_url": "https://dirschool.edu.hk/cal",
                "cycle_ics_url": dir_cyc_url,
                "events_ics_url": dir_ev_url,
                "cycle_length": 6,
                "cycle_days": {"2027-01-04": 1},
                "event_ranges": [
                    {"start": "2027-01-10", "end": "2027-01-10", "summary": "Old Event", "tags": ["holiday"]},
                ],
                "external_events": [
                    {"start": "2027-01-10", "end": "2027-01-10", "summary": "Old Event", "tags": ["holiday"]},
                ],
            },
        )
        _save_discovered_school(
            self.db,
            "ics_cycle_ok",
            dir_entry,
            {
                "school_key": dir_key,
                "name_hint": "Dir Dual",
                "calendar_page_url": "https://dirschool.edu.hk/cal",
                "cycle_ics_url": dir_cyc_url,
                "events_ics_url": dir_ev_url,
                "cycle_length": 6,
                "cycle_days": {"2027-01-04": 1},
                "event_ranges": [
                    {"start": "2027-01-12", "end": "2027-01-12", "summary": "New Sports Day", "tags": ["holiday"]},
                ],
                "external_events": [
                    {"start": "2027-01-12", "end": "2027-01-12", "summary": "New Sports Day", "tags": ["holiday"]},
                ],
            },
        )
        sch_rescan = self.db.get_school(dir_key)
        assert sch_rescan is not None
        self.assertEqual([e["summary"] for e in (sch_rescan["cache_external_events"] or [])], ["New Sports Day"])

    # ---------- P1-04 ----------
    def test_p1_04_website_ics_bind_isolates_shared_events_only_directory_school(self) -> None:
        feed_url = "https://primary.edu.hk/cal.ics"
        shared_key = make_school_key(feed_url)
        self.db.upsert_school(
            school_key=shared_key,
            name="Primary Dir School",
            short_name="PDS",
            calendar_mode="weekly",
            cycle_ics_url="",
            events_ics_url=feed_url,
            cycle_length=5,
            offline_config={"directory_source": "ics_events", "calendar_mode": "weekly"},
        )
        self.db.upsert_user("5001", school_key=shared_key)

        async def _bind() -> None:
            modal = WebsiteIcsModal(self.db, self.cooldowns, "5002")
            modal._bind_school(
                {
                    "school_key": shared_key,
                    "name_hint": "Primary Dir School",
                    "calendar_page_url": "https://primary.edu.hk/cal",
                    "cycle_ics_url": feed_url,
                    "events_ics_url": "",
                    "cycle_length": 6,
                    "cycle_days": {"2027-01-04": 1},
                    "event_ranges": [],
                    "external_events": [],
                },
                "Primary Dir School",
            )

        asyncio.run(_bind())
        shared_after = self.db.get_school(shared_key)
        assert shared_after is not None
        self.assertEqual(shared_after["calendar_mode"], "weekly")
        self.assertEqual(shared_after["cycle_ics_url"], "")
        self.assertEqual(shared_after["events_ics_url"], feed_url)

        u2 = self.db.get_user("5002")
        assert u2 is not None
        self.assertTrue(str(u2["school_key"]).startswith("usr-"))
        self.assertNotEqual(u2["school_key"], shared_key)
        self.assertEqual(self.db.get_school(u2["school_key"])["calendar_mode"], "ics")

    # ---------- P1-05 ----------
    def test_p1_05_byweekno_cross_year_iso_week_instances_not_truncated(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:week-cross-year\r\nDTSTART;VALUE=DATE:20240101\r\n"
            "RRULE:FREQ=YEARLY;BYWEEKNO=1;BYDAY=MO;COUNT=3\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        evs = parse_ics_events(ics, "2024-01-01")
        self.assertEqual([e["start"] for e in evs], ["2024-01-01", "2024-12-30", "2025-12-29"])

    # ---------- P1-06 ----------
    def test_p1_06_rrule_matching_byhour_byminute_and_vevent_level_partial_fallback(self) -> None:
        # 1. Valid single-value BYHOUR/BYMINUTE matching DTSTART succeeds with zero warnings
        ics_ok = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:d1\r\nDTSTART;VALUE=DATE:20270104\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:asm\r\nDTSTART;TZID=Asia/Hong_Kong:20270104T080000\r\n"
            "RRULE:FREQ=WEEKLY;BYDAY=MO;BYHOUR=8;BYMINUTE=0;COUNT=2\r\nSUMMARY:Morning Assembly\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        warns_ok: list[str] = []
        with patch.dict(os.environ, {"TIMEZONE": "Asia/Hong_Kong"}):
            evs_ok = parse_ics_events(ics_ok, "2027-01-01", incomplete_rules=warns_ok)
        self.assertEqual(warns_ok, [])
        asm_dates = sorted(e["start"] for e in evs_ok if e["summary"] == "Morning Assembly")
        self.assertEqual(asm_dates, ["2027-01-04", "2027-01-11"])

        # 2. One event with unsupported multi-value BYHOUR does not break Day 1-3 refresh, and sets partial error
        ics_partial = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:d1\r\nDTSTART;VALUE=DATE:20270104\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:d2\r\nDTSTART;VALUE=DATE:20270105\r\nSUMMARY:Day 2\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:odd\r\nDTSTART;TZID=Asia/Hong_Kong:20270104T090000\r\n"
            "RRULE:FREQ=DAILY;BYHOUR=9,14;COUNT=2\r\nSUMMARY:Bell Check\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        s_url = "https://school.edu.hk/partial.ics"
        s_key = make_school_key(s_url)
        self.db.upsert_school(
            school_key=s_key, name="Partial", short_name="PT", calendar_mode="ics",
            cycle_ics_url=s_url, cycle_length=6,
        )
        with patch(
            "schedule_engine.safe_fetch_text",
            return_value=SafeFetchResult(final_url=s_url, status=200, body=ics_partial, content_type="text/calendar"),
        ):
            res = sync_school_calendar(self.db, s_key, force=True, lang="en")
        self.assertEqual(res["cycle_days"], {"2027-01-04": 1, "2027-01-05": 2})
        self.assertTrue(res["live_ok"])
        self.assertIn("unsupported recurrence rules", res["last_error"])
        self.assertEqual(self.db.get_school(s_key)["last_error"], "partial_rrule_unsupported")

    # ---------- P1-07 ----------
    def test_p1_07_class_pack_and_user_backup_strict_512kb_enforcement_and_roundtrip(self) -> None:
        self._seed_school("offline-rt")
        tpl = _sample_elective_template()
        u_rec, _ = apply_template_to_user(self.db, "6001", tpl, school_key="offline-rt")
        # Round-trip backup export -> re-import
        backup_json = build_user_backup_json(u_rec)
        self.assertLessEqual(len(backup_json.encode("utf-8")), 512 * 1024)

        # Round-trip class pack export -> re-import into fresh DB
        pub = publish_class_from_manager(self.db, "6001")
        pack_json = export_class_pack_json(self.db, pub["class"]["class_id"], "6001")
        self.assertLessEqual(len(pack_json.encode("utf-8")), 512 * 1024)
        with tempfile.TemporaryDirectory() as tmp2:
            db2 = TimetableDB(Path(tmp2) / "db2.db")
            try:
                imp = import_class_pack_json(db2, "6002", pack_json)
                self.assertEqual(imp["class"]["class_name"], "4A")
            finally:
                db2.close()

        # A private note can exceed the personal limit but must never enter a class export.
        huge_tpl = _sample_elective_template()
        huge_tpl["grid"]["1"][0]["note"] = "A" * 530_000
        u_huge, _ = apply_template_to_user(self.db, "6003", huge_tpl, school_key="offline-rt")
        with self.assertRaises(ValueError):
            build_user_backup_json(u_huge)

        private = publish_class_from_manager(self.db, "6003")["class"]
        pack = export_class_pack_json(self.db, private["class_id"], "6003")
        self.assertNotIn("A" * 1000, pack)
        # Keep the original size check for oversized public lesson content.
        huge_tpl["grid"]["1"][0]["teacher"] = "B" * 530_000
        apply_template_to_user(self.db, "6004", huge_tpl, school_key="offline-rt")
        pub_huge = publish_class_from_manager(self.db, "6004")
        with self.assertRaises(ValueError):
            export_class_pack_json(self.db, pub_huge["class"]["class_id"], "6004")

        # MoreMenuView._on_export_backup catches ValueError and replies ephemerally
        async def _export_ui() -> None:
            view = MoreMenuView(self.db, self.cooldowns, "6003")
            inter = _MockInter("6003")
            await view._on_export_backup(inter)
            self.assertEqual(len(inter.response.sent), 1)
            self.assertTrue(inter.response.sent[0]["ephemeral"])
            self.assertIn("512 KB", inter.response.sent[0]["content"])
            self.assertIsNone(inter.response.sent[0]["file"])

        asyncio.run(_export_ui())

    # ---------- P2-01..P2-05 ----------
    def test_p2_01_byyearday_with_bymonth_and_ordinal_byday(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:byd\r\nDTSTART;VALUE=DATE:20250203\r\n"
            "RRULE:FREQ=YEARLY;BYMONTH=2;BYYEARDAY=33,34;BYDAY=1MO;COUNT=2\r\nSUMMARY:Event\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        evs = parse_ics_events(ics, "2025-01-01")
        self.assertEqual([e["start"] for e in evs], ["2025-02-03", "2026-02-02"])

    def test_p2_02_dst_gap_filtered_before_bysetpos(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:dst-pos\r\nDTSTART;TZID=America/New_York:20260208T023000\r\n"
            "RRULE:FREQ=MONTHLY;BYDAY=SU;BYSETPOS=2;COUNT=3\r\nSUMMARY:Check\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        with patch.dict(os.environ, {"TIMEZONE": "America/New_York"}):
            evs = parse_ics_events(ics, "2026-02-01")
        self.assertEqual([e["start"] for e in evs], ["2026-02-08", "2026-03-15", "2026-04-12"])

    def test_p2_03_thisandfuture_shift_beyond_30_days_expands_into_window(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:big-shift\r\nDTSTART;VALUE=DATE:20261101\r\n"
            "RRULE:FREQ=WEEKLY;COUNT=6\r\nSUMMARY:Club\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:big-shift\r\nRECURRENCE-ID;VALUE=DATE;RANGE=THISANDFUTURE:20261101\r\n"
            "DTSTART;VALUE=DATE:20261213\r\nSUMMARY:Club Shifted\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        evs = parse_ics_events(ics, "2027-01-01")
        starts = sorted(e["start"] for e in evs)
        self.assertIn("2027-01-03", starts)

    def test_p2_04_rdate_period_overlapping_dtstart_preserves_period_duration(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:rdate-period\r\nDTSTART:20270104T080000Z\r\n"
            "DURATION:PT1H\r\nRDATE;VALUE=PERIOD:20270104T080000Z/P2D\r\nSUMMARY:School Event\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        with patch.dict(os.environ, {"TIMEZONE": "Asia/Hong_Kong"}):
            evs = parse_ics_events(ics, "2027-01-01")
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["start"], evs[0]["end"]), ("2027-01-04", "2027-01-06"))

    def test_p2_05_thisandfuture_without_summary_keeps_anchor_with_inherited_summary(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:shift-nosum\r\nDTSTART;VALUE=DATE:20270104\r\n"
            "RRULE:FREQ=WEEKLY;COUNT=3\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:shift-nosum\r\nRECURRENCE-ID;VALUE=DATE;RANGE=THISANDFUTURE:20270111\r\n"
            "DTSTART;VALUE=DATE:20270112\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        evs = parse_ics_events(ics, "2027-01-01")
        self.assertEqual(
            [(e["start"], e["summary"]) for e in sorted(evs, key=lambda x: x["start"])],
            [("2027-01-04", "Day 1"), ("2027-01-12", "Day 1"), ("2027-01-19", "Day 1")],
        )

    # ---------- P2-07 ----------
    def test_p2_07_manager_tweak_elective_subject_with_hash_preserves_placeholder(self) -> None:
        raw_tpl = {
            "class_name": "4A",
            "cycle_length": 6,
            "elective_groups": {
                "X1": [
                    {"subject": "CHEM#1", "teacher": "Mr A", "room": "LAB-1"},
                    {"subject": "BIO", "teacher": "Ms B", "room": "LAB-2"},
                ]
            },
            "selected_electives": {"X1": "CHEM#1"},
            "grid": {
                "1": [{"period": 2, "subject": "X1", "room": "", "teacher": ""}],
            },
        }
        updated_tpl = _sync_raw_template_lesson(
            {"raw_class_template": raw_tpl},
            "1",
            2,
            {"period": 2, "subject": "CHEM#1", "room": "LAB-9", "teacher": "Mr New"},
            is_manager=True,
        )
        assert updated_tpl is not None
        # Placeholder X1 MUST remain intact in grid (not replaced with CHEM#1)
        self.assertEqual(updated_tpl["grid"]["1"][0]["subject"], "X1")
        self.assertEqual(updated_tpl["personal_lesson_edits"]["1:2"]["room"], "LAB-9")

    # ---------- P2-08 ----------
    def test_p2_08_elective_picker_source_user_passed_on_paste_share_and_personal_menu(self) -> None:
        async def _run() -> None:
            self._seed_school("offline-src")
            tpl = _sample_elective_template()
            apply_template_to_user(self.db, "7001", tpl, school_key="offline-src")
            # 1. PersonalMenuView._on_electives passes source_user
            pm = PersonalMenuView(self.db, self.cooldowns, "7001")
            inter_pm = _MockInter("7001")
            await pm._on_electives(inter_pm)
            picker_pm = inter_pm.response.edits[-1]["view"]
            self.assertIsInstance(picker_pm, ElectivePickerView)
            self.assertEqual(picker_pm._source, ElectivePickerView._profile_state(self.db.get_user("7001")))

            # 2. PasteAiJsonModal passes source_user matching the newly imported revision
            paste_modal = PasteAiJsonModal(self.db, self.cooldowns, "7002")
            paste_modal.json_input._value = json.dumps(tpl)
            inter_paste = _MockInter("7002")
            await paste_modal.on_submit(inter_paste)
            resp_paste = (inter_paste.response.edits or inter_paste.response.sent)[-1]
            picker_paste = resp_paste["view"]
            self.assertIsInstance(picker_paste, ElectivePickerView)
            self.assertEqual(picker_paste._source, ElectivePickerView._profile_state(self.db.get_user("7002")))

            # 3. HK ShareCodeRedeemModal passes source_user
            code = self.db.create_share_code("7001", "offline-src", {"template": tpl})
            redeem_modal = ShareCodeRedeemModal(self.db, self.cooldowns, "7003", lang_override="en")
            redeem_modal.code_input._value = code
            inter_hk = _MockInter("7003")
            await redeem_modal.on_submit(inter_hk)
            resp_hk = (inter_hk.response.edits or inter_hk.response.sent)[-1]
            picker_hk = resp_hk["view"]
            self.assertIsInstance(picker_hk, ElectivePickerView)
            self.assertEqual(picker_hk._source, ElectivePickerView._profile_state(self.db.get_user("7003")))
            self.assertEqual(self.db.get_user("7003")["language"], "en")

        asyncio.run(_run())

    # ---------- P2-09 ----------
    def test_p2_09_setup_quick_redeem_preserves_first_time_english_locale(self) -> None:
        async def _run() -> None:
            self._seed_school("offline-en")
            apply_template_to_user(self.db, "8001", _sample_elective_template(), school_key="offline-en")
            cls = publish_class_from_manager(self.db, "8001")["class"]

            # Brand-new English user opens /setup -> taps Share Code -> enters CLS join code
            dash = SetupDashboardView(self.db, "8002", self.cooldowns, lang_override="en")
            inter_open = _MockInter("8002")
            await dash._on_quick_redeem(inter_open)
            modal = inter_open.response.modals[-1]
            self.assertIsInstance(modal, ShareCodeRedeemModal)
            self.assertEqual(modal.lang, "en")

            modal.code_input._value = cls["join_code"]
            preview = _MockInter("8002")
            await modal.on_submit(preview)
            await preview.response.edits[-1]["view"].confirm.callback(_MockInter("8002"))
            new_user = self.db.get_user("8002")
            assert new_user is not None
            self.assertEqual(new_user["language"], "en")

        asyncio.run(_run())

    # ---------- P2-10 ----------
    def test_p2_10_class_pack_rejects_anchor_week_on_cycle_snapshot_and_mismatched_odd_even(self) -> None:
        tpl = _sample_elective_template()
        bad_snapshot_pack = {
            "schema_version": "b2c2b_class_pack_v1",
            "school": {
                "name": "Cycle Snap",
                "short_name": "CS",
                "calendar_mode": "snapshot",
                "cycle_length": 6,
                "snapshot_cache": {"cycle_days": {"2027-01-04": 1}, "events": []},
            },
            "template": tpl,
            "class_calibration": {
                "anchor_date": "2027-01-04",
                "anchor_day": 1,
                "anchor_week": "B",
                "cycle_length": 6,
            },
        }
        with self.assertRaises(ValueError):
            import_class_pack_json(self.db, "8101", json.dumps(bad_snapshot_pack))

        bad_oe_pack = {
            "schema_version": "b2c2b_class_pack_v1",
            "school": {
                "name": "OddEven School",
                "short_name": "OE",
                "calendar_mode": "odd_even",
                "cycle_length": 10,
                "offline_config": {
                    "cycle_length": 10,
                    "anchor_date": "2027-01-04",
                    "anchor_week": "A",
                },
            },
            "template": {**tpl, "cycle_length": 10},
            "class_calibration": {
                "anchor_date": "2027-01-04",
                "anchor_day": 1,
                "anchor_week": "B",
                "cycle_length": 10,
            },
        }
        with self.assertRaises(ValueError):
            import_class_pack_json(self.db, "8102", json.dumps(bad_oe_pack))

    # ---------- P2-11 ----------
    def test_p2_11_directory_school_upgrade_clears_cycle_length_placeholder(self) -> None:
        site = "https://upgrade.edu.hk"
        web_key = make_school_key("https://upgrade.edu.hk/calendar")
        dir_entry = {"name": "Upgrade Sec", "short_name": "US", "url": site, "host": "upgrade.edu.hk", "level": "SECONDARY"}
        _save_discovered_school(
            self.db,
            "web_calendar_only",
            dir_entry,
            {"school_key": web_key, "calendar_page_url": "https://upgrade.edu.hk/calendar"},
        )
        sch_before = self.db.get_school(web_key)
        assert sch_before is not None
        self.assertTrue(sch_before["offline_config"].get("cycle_length_placeholder"))

        # Upgrade same directory school to a real 7-day ICS
        ics_url = "https://upgrade.edu.hk/cycle.ics"
        _save_discovered_school(
            self.db,
            "ics_cycle_ok",
            dir_entry,
            {
                "school_key": make_school_key(ics_url),
                "name_hint": "Upgrade Sec",
                "calendar_page_url": "https://upgrade.edu.hk/calendar",
                "cycle_ics_url": ics_url,
                "events_ics_url": "",
                "cycle_length": 7,
                "cycle_days": {"2026-09-07": 7},
                "event_ranges": [],
                "external_events": [],
            },
        )
        sch_after = self.db.get_school(web_key)
        assert sch_after is not None
        self.assertEqual(sch_after["calendar_mode"], "ics")
        self.assertEqual(sch_after["cycle_length"], 7)
        self.assertFalse(sch_after["offline_config"].get("cycle_length_placeholder"))
        # Even with a 6-day student template, calibration MUST honor official 7-day ICS length
        six_day_tpl = {str(i): [{"period": 1, "subject": "CHIN"}] for i in range(1, 7)}
        self.assertEqual(calibration_cycle_length(sch_after, six_day_tpl), 7)

    # ---------- P2-12 ----------
    def test_p2_12_delete_user_data_removes_snapshot_adoption_hashes(self) -> None:
        snap = self.db.create_calendar_snapshot(
            creator_user_id="9001",
            school_name="Snap Sec",
            source_url="https://snap.edu.hk/cal",
            academic_year="2026-27",
            calendar_mode="snapshot",
            cycle_length=6,
            calendar_payload={
                "offline_config": {"cycle_length": 6, "anchor_date": "2026-09-01", "anchor_day": 1},
                "cycle_days": {"2026-09-01": 1},
                "events": [],
            },
        )
        snap_id = snap["snapshot_id"]
        self.db.adopt_calendar_snapshot("9001", snap_id)
        self.db.adopt_calendar_snapshot("9002", snap_id)

        expected_hash = hashlib.sha256(f"{snap_id}:9002".encode("utf-8")).hexdigest()
        before_cnt = self.db._conn.execute(
            "SELECT COUNT(*) FROM calendar_snapshot_adoptions WHERE snapshot_id = ? AND user_hash = ?",
            (snap_id, expected_hash),
        ).fetchone()[0]
        self.assertEqual(before_cnt, 1)

        # User B deletes all data while User A still retains the snapshot
        self.db.delete_user_data("9002", delete_created_share_codes=True)
        self.assertIsNotNone(self.db.get_calendar_snapshot(snap_id))
        self.assertGreaterEqual(self.db.get_calendar_snapshot(snap_id)["adopt_count"], 1)
        after_cnt = self.db._conn.execute(
            "SELECT COUNT(*) FROM calendar_snapshot_adoptions WHERE snapshot_id = ? AND user_hash = ?",
            (snap_id, expected_hash),
        ).fetchone()[0]
        self.assertEqual(after_cnt, 0)

    # ---------- Batch 6 final verification tests ----------
    def test_b6_direct_events_only_ics_with_include_partial_succeeds(self) -> None:
        ev_ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:picnic\r\nDTSTART;VALUE=DATE:20270201\r\nSUMMARY:School Picnic\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        url = "https://direct-ev.edu.hk/events.ics"
        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch(
                 "schedule_engine.safe_fetch_text",
                 return_value=SafeFetchResult(url, 200, "text/calendar", ev_ics),
             ):
            info = discover_school_ics(url, include_partial=True)
        self.assertEqual(info["source_type"], "ics_events")
        self.assertEqual(info["events_ics_url"], url)
        self.assertFalse(info["has_incomplete_rrule"])
        self.assertEqual([e["summary"] for e in info["external_events"]], ["School Picnic"])

    def test_b6_direct_ics_with_multivalue_byhour_keeps_cycle_days_and_flags_partial(self) -> None:
        direct_ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:d1\r\nDTSTART;VALUE=DATE:20270104\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:d2\r\nDTSTART;VALUE=DATE:20270105\r\nSUMMARY:Day 2\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:asm\r\nDTSTART;TZID=Asia/Hong_Kong:20270104T080000\r\n"
            "RRULE:FREQ=WEEKLY;BYDAY=MO;BYHOUR=8,15\r\nSUMMARY:Assembly\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        url = "https://direct-cyc.edu.hk/cycle.ics"
        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch(
                 "schedule_engine.safe_fetch_text",
                 return_value=SafeFetchResult(url, 200, "text/calendar", direct_ics),
             ):
            info = discover_school_ics(url)
        self.assertEqual(info["source_type"], "ics_cycle")
        self.assertEqual(info["cycle_days"], {"2027-01-04": 1, "2027-01-05": 2})
        self.assertTrue(info["has_incomplete_rrule"])

    def test_b6_legacy_null_external_cache_never_resurrects_revoked_cycle_holiday(self) -> None:
        cyc_url = "https://legacy.edu.hk/cycle.ics"
        ev_url = "https://legacy.edu.hk/events.ics"
        s_key = make_school_key(cyc_url)
        self.db.upsert_school(
            school_key=s_key, name="Legacy", short_name="LG",
            calendar_mode="ics", cycle_ics_url=cyc_url, events_ics_url=ev_url, cycle_length=6,
        )
        # Seed legacy migrated row: cache_events has mixed holiday, cache_external_events is NULL/None
        self.db.update_school_cache(
            s_key,
            cycle_days={"2027-01-04": 1},
            event_ranges=[{"start": "2027-01-05", "end": "2027-01-05", "summary": "Revoked Cycle Holiday", "tags": ["holiday"]}],
            external_events=None,
            synced_at_ts=1.0,
            synced_at_local="old",
        )
        self.assertIsNone(self.db.get_school(s_key)["cache_external_events"])

        cyc_v2 = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:d1\r\nDTSTART;VALUE=DATE:20270104\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )

        def _fetch(url: str, **kwargs):
            if url == cyc_url:
                return SafeFetchResult(url, 200, "text/calendar", cyc_v2)
            raise OSError("events feed unavailable")

        with patch("schedule_engine.safe_fetch_text", side_effect=_fetch):
            res = sync_school_calendar(self.db, s_key, force=True)
        self.assertTrue(res["live_ok"])
        self.assertEqual(res["event_ranges"], [])
        self.assertEqual(self.db.get_school(s_key)["last_error"], "events_feed_unavailable")

    def test_b6_empty_external_events_feed_clears_stale_external_events(self) -> None:
        html_page = (
            "<html><title>Empty Ext School</title>"
            "<a href='https://empty-ext.edu.hk/cycle.ics'>c</a>"
            "<a href='https://empty-ext.edu.hk/events.ics'>e</a></html>"
        )
        cycle_ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20270104\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20270105\r\nSUMMARY:Day 2\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        empty_ev_ics = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR"
        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch(
                 "schedule_engine.safe_fetch_text",
                 side_effect=[
                     SafeFetchResult("https://empty-ext.edu.hk/cal", 200, "text/html", html_page),
                     SafeFetchResult("https://empty-ext.edu.hk/cycle.ics", 200, "text/calendar", cycle_ics),
                     SafeFetchResult("https://empty-ext.edu.hk/events.ics", 200, "text/calendar", empty_ev_ics),
                 ],
             ):
            info = discover_school_ics("https://empty-ext.edu.hk/cal")
        self.assertEqual(info["events_ics_url"], "https://empty-ext.edu.hk/events.ics")
        self.assertEqual(info["external_events"], [])
        self.assertFalse(info["events_probe_failed"])

    def test_b6_byweekno_negative_starts_in_previous_week_year(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:previous-week-year\r\nDTSTART;VALUE=DATE:20270103\r\n"
            "RRULE:FREQ=YEARLY;BYWEEKNO=-1;BYDAY=SU;COUNT=2\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        evs = parse_ics_events(ics, "2027-01-01")
        self.assertEqual([e["start"] for e in evs], ["2027-01-03", "2028-01-02"])

    def test_b6_more_menu_redeem_opens_modal_without_attribute_error(self) -> None:
        async def _run() -> None:
            self.db.upsert_user("9101", language="en")
            view = MoreMenuView(self.db, self.cooldowns, "9101")
            inter = _MockInter("9101")
            await view._on_redeem(inter)
            self.assertEqual(len(inter.response.modals), 1)
            self.assertIsInstance(inter.response.modals[0], ShareCodeRedeemModal)
            self.assertEqual(inter.response.modals[0].lang, "en")

        asyncio.run(_run())

    def test_b6_hourly_rrule_with_byminute_flags_incomplete_parse(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nUID:hourly-ev\r\nDTSTART:20270104T080000Z\r\n"
            "RRULE:FREQ=HOURLY;INTERVAL=12;BYMINUTE=0;COUNT=6\r\nSUMMARY:School Event\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        with self.assertRaises(ValueError):
            parse_ics_events(ics, "2027-01-01")
        warns: list[str] = []
        evs = parse_ics_events(ics, "2027-01-01", incomplete_rules=warns)
        self.assertEqual(len(warns), 1)
        self.assertEqual([e["start"] for e in evs], ["2027-01-04"])

    def test_b7_failed_existing_events_feed_not_replaced_by_unrelated_empty_or_sibling_feed(self) -> None:
        html_page = (
            "<html><title>Multi Feed School</title>"
            "<a href='https://multi.edu.hk/cycle.ics'>a</a>"
            "<a href='https://multi.edu.hk/events.ics'>b</a>"
            "<a href='https://multi.edu.hk/empty.ics'>c</a></html>"
        )
        cycle_ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20270104\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20270105\r\nSUMMARY:Day 2\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        empty_ics = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR"
        other_nonempty_ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20270210\r\nSUMMARY:Unrelated Sibling\r\nEND:VEVENT\r\n"
            "END:VCALENDAR"
        )
        cyc_url = "https://multi.edu.hk/cycle.ics"
        ev_url = "https://multi.edu.hk/events.ics"
        s_key = make_school_key(cyc_url)
        orig_ev = {"start": "2027-01-20", "end": "2027-01-20", "summary": "Original Sports Day", "tags": ["holiday"]}

        # Initial directory school has cycle.ics + events.ics with isolated external cache
        dir_entry = {"name": "Multi Feed School", "short_name": "MFS", "url": "https://multi.edu.hk", "host": "multi.edu.hk", "level": "SECONDARY"}
        _save_discovered_school(
            self.db,
            "ics_cycle_ok",
            dir_entry,
            {
                "school_key": s_key,
                "name_hint": "Multi Feed School",
                "calendar_page_url": "https://multi.edu.hk/cal",
                "cycle_ics_url": cyc_url,
                "events_ics_url": ev_url,
                "cycle_length": 6,
                "cycle_days": {"2027-01-04": 1, "2027-01-05": 2},
                "event_ranges": [orig_ev],
                "external_events": [orig_ev],
            },
        )

        # Case 1: B fails while unrelated C succeeds with [] -> B is NOT replaced by C, cache preserved
        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch(
                 "schedule_engine.safe_fetch_text",
                 side_effect=[
                     SafeFetchResult("https://multi.edu.hk/cal", 200, "text/html", html_page),
                     SafeFetchResult(cyc_url, 200, "text/calendar", cycle_ics),
                     OSError("events.ics timeout"),
                     SafeFetchResult("https://multi.edu.hk/empty.ics", 200, "text/calendar", empty_ics),
                 ],
             ):
            info_empty_c = discover_school_ics("https://multi.edu.hk/cal")
        self.assertEqual(info_empty_c["events_ics_url"], "")
        self.assertTrue(info_empty_c["events_probe_failed"])
        self.assertIn(ev_url, info_empty_c["failed_probe_urls"])

        async def _rebind(info_payload: dict) -> None:
            modal = WebsiteIcsModal(self.db, self.cooldowns, "9201")
            modal._bind_school(info_payload, "Multi Feed School")

        asyncio.run(_rebind(info_empty_c))
        sch1 = self.db.get_school(s_key)
        assert sch1 is not None
        self.assertEqual(sch1["events_ics_url"], ev_url)
        self.assertEqual(sch1["cache_external_events"], [orig_ev])
        self.assertEqual(sch1["last_error"], "events_feed_unavailable")

        # Case 2: B fails while sibling C returns non-empty events -> B & its cache STILL preserved, not polluted by C
        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch(
                 "schedule_engine.safe_fetch_text",
                 side_effect=[
                     SafeFetchResult("https://multi.edu.hk/cal", 200, "text/html", html_page),
                     SafeFetchResult(cyc_url, 200, "text/calendar", cycle_ics),
                     OSError("events.ics timeout"),
                     SafeFetchResult("https://multi.edu.hk/empty.ics", 200, "text/calendar", other_nonempty_ics),
                 ],
             ):
            info_nonempty_c = discover_school_ics("https://multi.edu.hk/cal")
        _save_discovered_school(self.db, "ics_cycle_ok", dir_entry, info_nonempty_c)
        sch2 = self.db.get_school(s_key)
        assert sch2 is not None
        self.assertEqual(sch2["events_ics_url"], ev_url)
        self.assertEqual(sch2["cache_external_events"], [orig_ev])
        self.assertEqual([e["summary"] for e in sch2["cache_events"]], ["Original Sports Day"])
        self.assertEqual(sch2["last_error"], "events_feed_unavailable")

        # Case 3: B succeeds with [] while unrelated C fails -> B's stale external events ARE cleared
        with patch("schedule_engine.validate_public_https_url", side_effect=lambda u, **kw: u), \
             patch(
                 "schedule_engine.safe_fetch_text",
                 side_effect=[
                     SafeFetchResult("https://multi.edu.hk/cal", 200, "text/html", html_page),
                     SafeFetchResult(cyc_url, 200, "text/calendar", cycle_ics),
                     SafeFetchResult(ev_url, 200, "text/calendar", empty_ics),
                     OSError("unrelated c timeout"),
                 ],
             ):
            info_b_empty = discover_school_ics("https://multi.edu.hk/cal")
        _save_discovered_school(self.db, "ics_cycle_ok", dir_entry, info_b_empty)
        sch3 = self.db.get_school(s_key)
        assert sch3 is not None
        self.assertEqual(sch3["events_ics_url"], ev_url)
        self.assertEqual(sch3["cache_external_events"], [])
        self.assertEqual(sch3["cache_events"], [])
        self.assertEqual(sch3["last_error"], "")


if __name__ == "__main__":
    unittest.main()
