"""Round 4 audit regression tests: editors, concurrency/races, embeds, library & localization."""

from __future__ import annotations

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from bot import TimetableBotClient
from class_sync_service import (
    join_managed_class,
    publish_class_from_manager,
)
from db import CooldownManager, TimetableDB
from i18n import localize_event_text
from schedule_engine import format_date_spans
from tests.test_b2c2b_sync import _MockInter, _sample_template
from timetable_parser import parse_ai_json_timetable
from ui_class_admin import ClassAdminDashboardView, JoinClassCodeModal
from ui_embeds import build_class_admin_embed, build_setup_dashboard_embed, build_timetable_embed
from ui_setup import ElectivePickerView, apply_template_to_user
from ui_setup_common import build_share_bot_payload
from ui_setup_editors import (
    AddLessonModal,
    CustomBellModal,
    EditDayTipModal,
    EditLessonDetailModal,
    EditTimetableView,
    build_user_backup_json,
)
from ui_setup_library import CalendarSearchModal, CalendarSnapshotPickerView, PasteCalendarJsonModal


class EditorsUiI18nTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.cooldowns = CooldownManager()

    async def test_c01_manager_room_tweak_on_elective_preserves_placeholder_for_classmates(self) -> None:
        self.db.upsert_school(school_key="offline-c01", name="C01", calendar_mode="offline")
        apply_template_to_user(self.db, "mgr", _sample_template(), school_key="offline-c01")
        cls = publish_class_from_manager(self.db, "mgr")["class"]
        join_managed_class(self.db, "stu_bio", cls["join_code"])
        # Student picks BIO
        picker = ElectivePickerView(self.db, "stu_bio", self.db.get_user("stu_bio")["raw_class_template"])
        picker.selected["Elective 1"] = "BIO"
        await picker.confirm_btn.callback(_MockInter("stu_bio"))
        self.assertEqual(self.db.get_user("stu_bio")["cycle_days"]["1"][0]["subject"], "BIO")

        # Manager tweaks ONLY room on Day 1 P1 (keeping subject CHEM)
        edit = EditLessonDetailModal(self.db, self.cooldowns, "mgr", day_num=1, period_num=1)
        edit.room_input._value = "R302"
        await edit.on_submit(_MockInter("mgr"))
        self.assertEqual(self.db.get_user("mgr")["raw_class_template"]["grid"]["1"][0]["subject"], "Elective 1")
        self.assertEqual(self.db.get_user("mgr")["cycle_days"]["1"][0]["room"], "R302")

        publish_class_from_manager(self.db, "mgr", class_id=cls["class_id"])
        self.assertEqual(self.db.get_user("stu_bio")["cycle_days"]["1"][0]["subject"], "BIO")

    async def test_b02_c03_join_elective_picker_rejects_stale_v1_after_v2_publish(self) -> None:
        self.db.upsert_school(school_key="offline-c03", name="C03", calendar_mode="offline")
        apply_template_to_user(self.db, "mgr", _sample_template("ENG"), school_key="offline-c03")
        cls = publish_class_from_manager(self.db, "mgr")["class"]
        joined = join_managed_class(self.db, "stu", cls["join_code"])

        # Manager publishes v2 BEFORE ElectivePickerView is instantiated from the thread result
        apply_template_to_user(self.db, "mgr", _sample_template("MATH"))
        publish_class_from_manager(self.db, "mgr", class_id=cls["class_id"])
        self.assertEqual(self.db.get_user("stu")["synced_class_version"], 2)
        self.assertEqual(self.db.get_user("stu")["cycle_days"]["1"][1]["subject"], "MATH")

        # Picker constructed with stale v1 template & v1 user snapshot
        picker = ElectivePickerView(
            self.db, "stu", joined["template"], self.cooldowns, source_user=joined["user"]
        )
        await picker.confirm_btn.callback(_MockInter("stu"))
        # Must reject stale save — v2 MATH remains intact
        self.assertEqual(self.db.get_user("stu")["cycle_days"]["1"][1]["subject"], "MATH")

    async def test_c04_reimport_same_school_and_class_invalidates_old_editor_modals(self) -> None:
        self.db.upsert_school(school_key="offline-c04", name="C04", calendar_mode="offline")
        fixed_tpl = {
            "class_name": "4A",
            "cycle_length": 6,
            "grid": {"1": [{"period": 1, "subject": "CHEM", "teacher": "T01", "room": "C.LAB"}]},
        }
        apply_template_to_user(self.db, "u4", fixed_tpl, school_key="offline-c04")
        edit = EditLessonDetailModal(self.db, self.cooldowns, "u4", day_num=1, period_num=1)
        edit.subject_input._value = ""
        add = AddLessonModal(self.db, self.cooldowns, "u4", day_num=1)
        add.period_input._value = "3"
        add.subject_input._value = "PE"

        # Re-import same school & same class 4A where P1 is now an elective placeholder resolving to identical CHEM
        elec_tpl = {
            "class_name": "4A",
            "cycle_length": 6,
            "elective_groups": {"X1": [{"subject": "CHEM", "teacher": "T01", "room": "C.LAB"}]},
            "grid": {"1": [{"period": 1, "subject": "X1"}]},
        }
        apply_template_to_user(self.db, "u4", elec_tpl, school_key="offline-c04")
        await edit.on_submit(_MockInter("u4"))
        await add.on_submit(_MockInter("u4"))

        after = self.db.get_user("u4")
        self.assertEqual(after["raw_class_template"]["grid"]["1"][0]["subject"], "X1")
        self.assertEqual(len(after["cycle_days"]["1"]), 1)

    async def test_c05_c06_c07_editor_preserves_long_fields_blank_days_and_custom_bell_metadata(self) -> None:
        long_teacher = "ABCDEFGHIJKLMNOPQRSTUVWXY"  # 25 chars > 24 max_length
        long_tip = "A" * 205  # > 200 max_length
        tpl = {
            "class_name": "4A",
            "cycle_length": 7,
            "bell_from_source": True,
            "bell_schedule": {
                "regular": {
                    "periods": {"1": "08:30-09:15"},
                    "dismissal_hm": [9, 45],
                    "afternoon_start_period": 5,
                    "morning_label": "Custom AM",
                    "afternoon_label": "Custom PM",
                }
            },
            "grid": {"1": [{"period": 1, "subject": "ENG", "teacher": long_teacher, "room": "R101"}]},
            "day_tips": {"1": long_tip},
        }
        apply_template_to_user(self.db, "u5", tpl)

        # C-06: unbound user still sees Day 1..7 in EditTimetableView
        view = EditTimetableView(self.db, self.cooldowns, "u5", day_num=1)
        day_select = [c for c in view.children if isinstance(c, discord.ui.Select)][0]
        self.assertEqual([opt.value for opt in day_select.options], [str(i) for i in range(1, 8)])

        # C-05: editing only room keeps 25-char teacher untruncated
        edit = EditLessonDetailModal(self.db, self.cooldowns, "u5", day_num=1, period_num=1)
        edit.room_input._value = "R202"
        await edit.on_submit(_MockInter("u5"))
        self.assertEqual(self.db.get_user("u5")["cycle_days"]["1"][0]["teacher"], long_teacher)

        # C-05: submitting tip modal unchanged keeps 205-char tip untruncated
        tip_m = EditDayTipModal(self.db, self.cooldowns, "u5", day_num=1)
        await tip_m.on_submit(_MockInter("u5"))
        self.assertEqual(self.db.get_user("u5")["day_tips"]["1"], long_tip)

        # C-07: submitting CustomBellModal unchanged preserves custom dismissal_hm & labels
        bell_m = CustomBellModal(self.db, self.cooldowns, "u5")
        await bell_m.on_submit(_MockInter("u5"))
        saved_reg = self.db.get_user("u5")["bell_schedule"]["regular"]
        self.assertEqual(saved_reg["dismissal_hm"], [9, 45])
        self.assertEqual(saved_reg["morning_label"], "Custom AM")

    def test_c08_empty_cycle_day_still_renders_custom_tip(self) -> None:
        payload = {
            "kind": "single",
            "info": {
                "date": "2026-09-08",
                "weekday": "週二",
                "is_weekend": False,
                "cycle_day": 2,
                "cycle_label": "週二",
                "events": [],
                "is_holiday": False,
                "is_compressed": False,
                "is_exam": False,
                "lessons": [],
                "tip": "記得交回家长通告",
                "synced_at_local": "ok",
            },
        }
        emb = build_timetable_embed(payload, {"language": "zh-Hant", "school": {"calendar_mode": "weekly"}})
        self.assertTrue(any("記得交回家长通告" in (f.value or "") for f in emb.fields))

    async def test_c09_c10_c11_discord_limits_and_backup_roundtrip(self) -> None:
        # C-09: oversized calendar_mode error clamped <= 2000 chars
        modal = PasteCalendarJsonModal(self.db, self.cooldowns, "u9")
        modal.json_input._value = json.dumps({"school_name": "S", "calendar_mode": "x" * 2000}, separators=(",", ":"))
        inter = _MockInter("u9")
        await modal.on_submit(inter)
        self.assertLessEqual(len(inter.response.sent[-1]["content"]), 2000)

        # C-10: huge BOT_SHARE_URL cannot overflow copy_text > 2000
        with patch.dict(os.environ, {"BOT_SHARE_URL": "https://example.com/" + "a" * 1950}):
            copy_text, _, links = build_share_bot_payload(lang="en", client_id="123456789")
        self.assertLessEqual(len(copy_text), 2000)
        self.assertLessEqual(len(links["universal_url"]), 512)

        # C-11: large elective timetable backup stays <= 512 KiB and re-imports cleanly
        big_raw = json.dumps(
            {
                "grid": {"1": [{"period": 1, "subject": "X1", "note": "a" * 262145}]},
                "elective_groups": {"X1": [{"subject": "ENG"}]},
            },
            separators=(",", ":"),
        )
        parsed = parse_ai_json_timetable(big_raw)
        self.assertTrue(parsed["ok"])
        user, _ = apply_template_to_user(self.db, "u11", parsed["template"])
        backup = build_user_backup_json(user)
        self.assertLessEqual(len(backup.encode("utf-8")), 512 * 1024)
        reparsed = parse_ai_json_timetable(backup)
        self.assertTrue(reparsed["ok"], reparsed.get("error"))

    async def test_c13_c14_calendar_library_split_selects_and_strict_year_filter(self) -> None:
        # C-13: 18 directory schools + 8 snapshots -> both selects present, all 26 selectable
        dir_schools = [
            {
                "school_key": f"dir-{i}",
                "name": f"School {i}",
                "cycle_length": 6,
                "cycle_ics_url": f"https://s{i}.edu.hk/c.ics",
                "cache_cycle_days": {},
                "cache_events": [],
                "calendar_mode": "ics",
            }
            for i in range(18)
        ]
        snaps = [
            {"snapshot_id": f"CAL-00000{i}", "school_name": f"Snap {i}", "academic_year": "2026-27", "adopt_count": 1}
            for i in range(8)
        ]
        picker = CalendarSnapshotPickerView(self.db, self.cooldowns, "u13", snaps, ics_schools=dir_schools)
        selects = [c for c in picker.children if isinstance(c, discord.ui.Select)]
        self.assertEqual(len(selects), 2)
        self.assertEqual(sum(len(s.options) for s in selects), 26)

        # C-14: explicit academic_year filter does not silently return 2025-26 when searching 2026-27
        self.db.create_calendar_snapshot(
            school_name="Year Filter College",
            academic_year="2025-26",
            calendar_payload={"cycle_days": {"2025-09-02": 1}, "event_ranges": []},
        )
        sm = CalendarSearchModal(self.db, self.cooldowns, "u14")
        sm.query_input._value = "Year Filter College"
        sm.year_input._value = "2026-27"
        inter = _MockInter("u14")
        await sm.on_submit(inter)
        reply = inter.response.edits[-1] if inter.response.edits else inter.response.sent[-1]
        self.assertIn("2026-27", reply["content"])
        self.assertNotIsInstance(reply["view"], CalendarSnapshotPickerView)

    async def test_c15_c16_first_time_english_class_join_and_expired_member_recovery(self) -> None:
        # Setup manager class
        self.db.upsert_school(school_key="offline-c15", name="C15", calendar_mode="offline")
        apply_template_to_user(self.db, "mgr", _sample_template(), school_key="offline-c15")
        cls = publish_class_from_manager(self.db, "mgr")["class"]

        # C-15: brand-new English user joins via JoinClassCodeModal opened with lang_override='en'
        modal = JoinClassCodeModal(self.db, self.cooldowns, "new_en_user", lang_override="en")
        self.assertIn("Join", modal.title)
        modal.code_input._value = cls["join_code"]
        preview = _MockInter("new_en_user")
        await modal.on_submit(preview)
        await preview.response.edits[-1]["view"].confirm.callback(_MockInter("new_en_user"))
        self.assertEqual(self.db.get_user("new_en_user")["language"], "en")

        # C-16: English member /class embed title ('🏫 Synced Class — ...') recovers back to /class console
        member_emb = build_class_admin_embed(
            {
                "class_id": cls["class_id"],
                "version": 1,
                "class_name": "4A",
                "school_name": "C15",
                "class_calibration": None,
                "last_change_note": "",
            },
            role="member",
            lang="en",
        )
        self.assertIn("Synced Class", member_emb.title)
        bot = TimetableBotClient(db=self.db, cooldowns=self.cooldowns)
        fake_msg = SimpleNamespace(embeds=[member_emb], content="", components=[object()], flags=SimpleNamespace(ephemeral=True))
        fake_resp = SimpleNamespace(
            is_done=lambda: False,
            edit_message=AsyncMock(),
            send_message=AsyncMock(),
        )
        fake_inter = SimpleNamespace(
            type=discord.InteractionType.component,
            data={"custom_id": "expired_btn_1"},
            user=SimpleNamespace(id="new_en_user"),
            locale="en-US",
            message=fake_msg,
            response=fake_resp,
            context=SimpleNamespace(dm_channel=True, guild=False, private_channel=False),
            guild=None,
            guild_id=None,
            channel=SimpleNamespace(type=discord.ChannelType.private),
        )
        await bot.on_interaction(fake_inter)
        await bot.close()
        fake_resp.edit_message.assert_awaited_once()
        self.assertIsInstance(fake_resp.edit_message.call_args.kwargs["view"], ClassAdminDashboardView)

    def test_c17_c18_localize_event_text_and_non_consecutive_suspension_spans(self) -> None:
        # C-17: never drop event title or trailing '取消' for parenthetical venue
        self.assertEqual(localize_event_text("家長日 (Main Hall) 取消", "en"), "家長日 (Main Hall) 取消")
        self.assertEqual(localize_event_text("開學禮 (School Hall)", "en"), "開學禮 (School Hall)")
        self.assertEqual(localize_event_text("聖誕聯歡 (Christmas Party)", "en"), "Christmas Party")

        # C-18: non-consecutive suspended dates stay separate and offline cycle doesn't claim fixed weekdays
        self.assertEqual(format_date_spans(["2026-09-07", "2026-09-09"]), "2026-09-07, 2026-09-09")
        self.assertEqual(format_date_spans(["2026-09-07", "2026-09-08", "2026-09-10"]), "2026-09-07..2026-09-08, 2026-09-10")

        dash = build_setup_dashboard_embed(
            {
                "language": "zh-Hant",
                "calibration": {"anchor_date": "", "anchor_day": None, "suspended_dates": ["2026-09-07", "2026-09-09"]},
            },
            {"name": "Cycle School", "short_name": "CS", "calendar_mode": "offline", "cycle_length": 6},
        )
        self.assertIn("2026-09-07, 2026-09-09", dash.description)
        self.assertNotIn("星期不順延", dash.description)


if __name__ == "__main__":
    unittest.main()
