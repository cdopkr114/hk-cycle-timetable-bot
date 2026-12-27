import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord

from bot import TimetableBotClient
from calendar_parser import (
    CALENDAR_AI_CONVERSION_PROMPT,
    validate_calendar_json_with_weekday_crosscheck,
)
from db import CooldownManager, TimetableDB, infer_academic_year
from hk_holidays import get_default_bell_schedule
from schedule_engine import (
    build_user_schedule_payload,
    compute_odd_even_day,
    format_cycle_slot_label,
)
from timetable_parser import AI_CONVERSION_PROMPT
from ui_embeds import build_setup_dashboard_embed, build_timetable_embed
from ui_setup import (
    CalendarLibraryView,
    CalendarMenuView,
    CalibrationView,
    DmPushSettingsView,
    LanguagePickerView,
    MoreMenuView,
    OddEvenCalendarModal,
    PasteAiJsonModal,
    PersonalMenuView,
    SetupDashboardView,
    SnapshotPreviewConfirmView,
    TimetableMenuView,
    WeeklyCalendarModal,
    build_snapshot_preview_text,
)


class TestV21Features(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "v21.db"
        self.db = TimetableDB(self.db_path)
        self.cooldowns = CooldownManager()

    def tearDown(self) -> None:
        self.db.close()
        self.tmpdir.cleanup()

    def test_odd_even_week_engine_holidays_no_shift_custom_query_and_embed(self) -> None:
        # 2026-09-28 (Mon) = Week A; 2026-10-01 (Thu) = National Day Holiday (no shift to Fri!)
        cfg = {
            "calendar_mode": "odd_even",
            "cycle_length": 10,
            "anchor_date": "2026-09-28",
            "anchor_week": "A",
            "use_hk_holidays": True,
            "school_weekdays": [0, 1, 2, 3, 4],
            "holidays": [],
            "exams": [],
            "compressed": [],
        }
        slot_mon, _, _ = compute_odd_even_day(date(2026, 9, 28), cfg)
        slot_thu_hol, ev_hol, tags_hol = compute_odd_even_day(date(2026, 10, 1), cfg)
        slot_fri, _, _ = compute_odd_even_day(date(2026, 10, 2), cfg)
        slot_next_mon, _, _ = compute_odd_even_day(date(2026, 10, 5), cfg)
        slot_prev_fri, _, _ = compute_odd_even_day(date(2026, 9, 25), cfg)

        self.assertEqual(slot_mon, 1)  # Week A Mon
        self.assertIsNone(slot_thu_hol)
        self.assertIn("holiday", tags_hol)
        self.assertTrue(any("National Day" in e for e in ev_hol))
        self.assertEqual(slot_fri, 5)  # Week A Fri (NOT shifted to Thu slot 4!)
        self.assertEqual(slot_next_mon, 6)  # Week B Mon
        self.assertEqual(slot_prev_fri, 10)  # Previous Week B Fri (backward)
        self.assertEqual(format_cycle_slot_label(1, "odd_even"), "Week A（週一）")
        self.assertEqual(format_cycle_slot_label(8, "odd_even"), "Week B（週三）")

        self.db.upsert_school(
            school_key="oddeven-sample",
            name="Parity Secondary School",
            short_name="PSS",
            calendar_mode="odd_even",
            cycle_length=10,
            offline_config=cfg,
        )
        cycle_days = {
            str(slot): [{"period": 1, "subject": "ENG" if slot <= 5 else "MATH", "teacher": "T01", "room": "R301"}]
            for slot in range(1, 11)
        }
        self.db.upsert_user(
            "u_oe",
            school_key="oddeven-sample",
            class_name="4A",
            bell_schedule=get_default_bell_schedule("hk_7p"),
            cycle_days=cycle_days,
        )

        hkt = timezone(timedelta(hours=8))
        payload, r_cfg = build_user_schedule_payload(
            self.db,
            "u_oe",
            mode="today",
            now_dt=datetime(2026, 9, 28, 7, 30, tzinfo=hkt),
        )
        self.assertEqual(payload["info"]["cycle_label"], "Week A（週一）")
        embed = build_timetable_embed(payload, r_cfg)
        self.assertIn("Week A（週一）", embed.title or "")

        custom_b3, _ = build_user_schedule_payload(self.db, "u_oe", custom="Week B 週三")
        self.assertEqual(custom_b3["kind"], "cycle")
        self.assertEqual(custom_b3["cycle_day"], 8)
        self.assertEqual(custom_b3["cycle_label"], "Week B（週三）")

    def test_immutable_calendar_snapshot_search_adopt_and_delete_preservation(self) -> None:
        self.assertEqual(infer_academic_year(date(2026, 9, 1)), "2026-27")
        self.assertEqual(infer_academic_year(date(2027, 3, 15)), "2026-27")

        payload_v1 = {
            "cycle_days": {"2026-09-02": 1, "2026-09-03": 2},
            "event_ranges": [{"start": "2026-10-01", "end": "2026-10-01", "summary": "National Day", "tags": ["holiday"]}],
            "offline_config": {},
        }
        payload_v2 = {
            "cycle_days": {"2026-09-02": 3},
            "event_ranges": [],
            "offline_config": {},
        }
        s1 = self.db.create_calendar_snapshot(
            school_name="Alpha College",
            academic_year="2026-27",
            calendar_payload=payload_v1,
            calendar_mode="snapshot",
            cycle_length=6,
            source_url="https://alpha.edu.hk/calendar.pdf#page=1",
            source_sha256="abc123",
            creator_user_id="u_creator",
        )
        s2 = self.db.create_calendar_snapshot(
            school_name="Alpha College",
            academic_year="2026-27",
            calendar_payload=payload_v2,
            calendar_mode="snapshot",
            cycle_length=6,
            source_url="https://alpha.edu.hk/alt.pdf",
            source_sha256="def456",
            creator_user_id="u_other",
        )
        # Creating s2 MUST NOT overwrite or alter s1 (anti-poisoning immutability)
        self.assertNotEqual(s1["snapshot_id"], s2["snapshot_id"])
        s1_again = self.db.get_calendar_snapshot(s1["snapshot_id"])
        self.assertIsNotNone(s1_again)
        self.assertEqual(s1_again["calendar_payload"]["cycle_days"], {"2026-09-02": 1, "2026-09-03": 2})

        # Exact normalized URL lookup strips #fragment
        by_url = self.db.find_snapshot_by_exact_source(
            source_url="https://ALPHA.EDU.HK/calendar.pdf#top",
            academic_year="2026-27",
        )
        self.assertIsNotNone(by_url)
        self.assertEqual(by_url["snapshot_id"], s1["snapshot_id"])

        # Adopt s1 for classmate u_peer -> increments adopt_count 1 -> 2, materializes school cache
        adopted = self.db.adopt_calendar_snapshot("u_peer", s1["snapshot_id"])
        self.assertIsNotNone(adopted)
        snap_after, peer_rec = adopted
        self.assertEqual(snap_after["adopt_count"], 2)
        self.assertEqual(peer_rec["school_key"], f"snap-{s1['snapshot_id'].lower()}")

        # Re-adopting same snapshot does NOT double-count adopt_count
        adopted2 = self.db.adopt_calendar_snapshot("u_peer", s1["snapshot_id"])
        assert adopted2 is not None
        self.assertEqual(adopted2[0]["adopt_count"], 2)

        # Search ranks higher-adoption snapshot first
        found = self.db.search_calendar_snapshots("alpha.edu.hk", academic_year="2026-27")
        self.assertEqual(found[0]["snapshot_id"], s1["snapshot_id"])

        # Deleting creator preserves s1 (anonymizing creator) since u_peer still uses it,
        # while deleting u_other removes unreferenced s2!
        self.db.upsert_user("u_creator", class_name="4A")
        stats1 = self.db.delete_user_data("u_creator")
        self.assertEqual(stats1["deleted_snapshots"], 0)
        s1_preserved = self.db.get_calendar_snapshot(s1["snapshot_id"])
        self.assertIsNotNone(s1_preserved)
        self.assertEqual(s1_preserved["creator_user_id"], "")

        self.db.upsert_user("u_other", class_name="4B")
        stats2 = self.db.delete_user_data("u_other")
        self.assertEqual(stats2["deleted_snapshots"], 1)
        self.assertIsNone(self.db.get_calendar_snapshot(s2["snapshot_id"]))

    def test_weekday_crosscheck_blocks_hallucination_and_flags_warnings(self) -> None:
        # 2026-09-01 is Tuesday, 2026-10-15 is Thursday, 2027-01-04 is Monday
        valid_json = json.dumps(
            {
                "school_name": "Example Secondary School",
                "academic_year": "2026-27",
                "calendar_mode": "cycle",
                "cycle_length": 6,
                "anchor_date": "2026-09-02",
                "anchor_day": 1,
                "weekday_checks": [
                    {"date": "2026-09-01", "weekday": "Tue"},
                    {"date": "2026-10-15", "weekday": "Thu"},
                    {"date": "2027-01-04", "weekday": "週一"},
                ],
                "holidays": [
                    {"start": "2026-12-21", "end": "2027-01-01", "label": "Christmas Holiday", "weekday": "Mon"}
                ],
                "exams": [{"start": "2027-01-05", "end": "2027-01-12", "label": "Exam Week"}],
                "compressed": [],
            }
        )
        ok_res = validate_calendar_json_with_weekday_crosscheck(f"```json\n{valid_json}\n```")
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["checked_weekdays"], 4)
        self.assertEqual(ok_res["draft"]["calendar_mode"], "snapshot")

        # Hallucinated column shift: declare 2026-09-01 as Monday instead of Tuesday!
        bad_json = json.dumps(
            {
                "school_name": "Example Secondary School",
                "academic_year": "2026-27",
                "calendar_mode": "cycle",
                "cycle_length": 6,
                "weekday_checks": [
                    {"date": "2026-09-01", "weekday": "Mon"},
                    {"date": "2026-10-15", "weekday": "Thu"},
                ],
                "holidays": [{"start": "2026-12-21", "end": "2026-12-22", "label": "Christmas"}],
            }
        )
        bad_res = validate_calendar_json_with_weekday_crosscheck(bad_json)
        self.assertFalse(bad_res["ok"])
        self.assertIn("交叉校驗失敗", bad_res["error"])
        self.assertEqual(len(bad_res["mismatches"]), 1)

        # Sunday + holiday overlap emits non-fatal warnings for human preview
        warn_json = json.dumps(
            {
                "school_name": "Warn School",
                "academic_year": "2026-27",
                "cycle_days": {"2026-12-06": 1, "2026-12-25": 2},
                "holidays": [{"start": "2026-12-25", "end": "2026-12-25", "label": "Christmas"}],
            }
        )
        warn_res = validate_calendar_json_with_weekday_crosscheck(warn_json)
        self.assertTrue(warn_res["ok"])
        self.assertTrue(any("未附帶星期交叉指紋" in w for w in warn_res["warnings"]))
        self.assertTrue(any("星期日" in w for w in warn_res["warnings"]))
        self.assertTrue(any("重疊" in w for w in warn_res["warnings"]))

    def test_legacy_db_migration_and_nightly_dm_push_dispatch(self) -> None:
        # Simulate a legacy pre-v2.1 SQLite DB without dm_push_* columns
        legacy_path = Path(self.tmpdir.name) / "legacy.db"
        conn = sqlite3.connect(str(legacy_path))
        conn.executescript(
            """
            CREATE TABLE schools (
                school_key TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                short_name TEXT NOT NULL DEFAULT '',
                calendar_mode TEXT NOT NULL DEFAULT 'ics',
                calendar_page_url TEXT NOT NULL DEFAULT '',
                cycle_ics_url TEXT NOT NULL DEFAULT '',
                events_ics_url TEXT NOT NULL DEFAULT '',
                cycle_length INTEGER NOT NULL DEFAULT 6,
                offline_config_json TEXT NOT NULL DEFAULT '{}',
                cache_cycle_days_json TEXT NOT NULL DEFAULT '{}',
                cache_events_json TEXT NOT NULL DEFAULT '[]',
                synced_at_ts REAL NOT NULL DEFAULT 0,
                synced_at_local TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                cache_ttl_seconds INTEGER NOT NULL DEFAULT 21600,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE users (
                discord_user_id TEXT PRIMARY KEY,
                school_key TEXT REFERENCES schools(school_key) ON DELETE SET NULL,
                class_name TEXT NOT NULL DEFAULT '',
                homeroom TEXT NOT NULL DEFAULT '',
                electives_summary TEXT NOT NULL DEFAULT '',
                bell_schedule_json TEXT NOT NULL DEFAULT '{}',
                subjects_json TEXT NOT NULL DEFAULT '{}',
                cycle_days_json TEXT NOT NULL DEFAULT '{}',
                raw_class_template_json TEXT NOT NULL DEFAULT '{}',
                day_tips_json TEXT NOT NULL DEFAULT '{}',
                calibration_json TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO users (discord_user_id, class_name, created_at, updated_at)
            VALUES ('111', '4A', '2026-09-01T00:00:00+00:00', '2026-09-01T00:00:00+00:00');
            """
        )
        conn.commit()
        conn.close()

        migrated_db = TimetableDB(legacy_path)
        try:
            u_legacy = migrated_db.get_user("111")
            self.assertIsNotNone(u_legacy)
            self.assertFalse(u_legacy["dm_push_enabled"])
            self.assertEqual(u_legacy["dm_push_time"], "21:00")

            with self.assertRaises(ValueError):
                migrated_db.update_user_dm_push("111", enabled=True, push_time="25:99")
        finally:
            migrated_db.close()

        # Test DM push dispatch + duplicate-send prevention + Forbidden auto-disable
        self.db.upsert_school(
            school_key="dm-school",
            name="Nightly High School",
            short_name="NHS",
            calendar_mode="offline",
            cycle_length=6,
            offline_config={
                "cycle_length": 6,
                "anchor_date": "2026-12-07",
                "anchor_day": 1,
                "use_hk_holidays": True,
                "school_weekdays": [0, 1, 2, 3, 4],
                "holidays": [],
                "exams": [],
                "compressed": [],
            },
        )
        lessons = {"1": [{"period": 1, "subject": "ENG", "teacher": "T02", "room": "R301"}]}
        self.db.upsert_user(
            "1001",
            school_key="dm-school",
            class_name="4A",
            bell_schedule=get_default_bell_schedule("hk_7p"),
            cycle_days=lessons,
        )
        self.db.upsert_user(
            "1002",
            school_key="dm-school",
            class_name="4A",
            bell_schedule=get_default_bell_schedule("hk_7p"),
            cycle_days=lessons,
        )
        self.db.upsert_user(
            "1003",
            school_key="dm-school",
            class_name="4A",
            bell_schedule=get_default_bell_schedule("hk_7p"),
            cycle_days=lessons,
        )
        self.db.update_user_dm_push("1001", enabled=True, push_time="21:00")
        self.db.update_user_dm_push("1002", enabled=True, push_time="21:00")
        self.db.update_user_dm_push("1003", enabled=True, push_time="22:00")  # Not due at 21:05

        class _FakeUserOK:
            def __init__(self) -> None:
                self.sent_embeds: list[discord.Embed] = []

            async def send(self, content: str = "", *, embed: discord.Embed) -> None:
                self.sent_embeds.append(embed)

        class _FakeUserForbidden:
            async def send(self, content: str = "", *, embed: discord.Embed) -> None:
                raise discord.Forbidden(AsyncMock(status=403), "Cannot send messages to this user")

        u_ok = _FakeUserOK()
        u_forb = _FakeUserForbidden()

        async def _run() -> None:
            client = TimetableBotClient(db=self.db, cooldowns=self.cooldowns)
            hkt = timezone(timedelta(hours=8))
            now_hkt = datetime(2026, 12, 7, 21, 5, tzinfo=hkt)

            def _fake_get_user(uid_int: int):
                return u_ok if uid_int == 1001 else (u_forb if uid_int == 1002 else None)

            with patch.object(client, "get_user", side_effect=_fake_get_user):
                stats1 = await client.dispatch_due_dm_pushes(now_dt=now_hkt)
                self.assertEqual(stats1["sent"], 1)
                self.assertEqual(stats1["forbidden_disabled"], 1)
                self.assertEqual(len(u_ok.sent_embeds), 1)
                # 1002 auto-disabled after Forbidden
                self.assertFalse(self.db.get_user("1002")["dm_push_enabled"])
                # 1003 untouched because 22:00 > 21:05
                self.assertTrue(self.db.get_user("1003")["dm_push_enabled"])

                # Simulate restart/second tick on same evening -> 1001 is NOT pushed twice!
                stats2 = await client.dispatch_due_dm_pushes(now_dt=now_hkt)
                self.assertEqual(stats2["sent"], 0)
                self.assertEqual(len(u_ok.sent_embeds), 1)

                # Friday night (tomorrow is Saturday, delta_days == 3) -> quiet skip!
                fri_hkt = datetime(2026, 12, 11, 21, 5, tzinfo=hkt)
                stats_fri = await client.dispatch_due_dm_pushes(now_dt=fri_hkt)
                self.assertEqual(stats_fri["sent"], 0)
                self.assertEqual(stats_fri["skipped"], 1)

                # Sunday night (tomorrow is Monday school day, delta_days == 1) -> sends!
                sun_hkt = datetime(2026, 12, 13, 21, 5, tzinfo=hkt)
                stats_sun = await client.dispatch_due_dm_pushes(now_dt=sun_hkt)
                self.assertEqual(stats_sun["sent"], 1)
                self.assertEqual(len(u_ok.sent_embeds), 2)

            await client.close()

        asyncio.run(_run())

    def test_v21_ui_views_and_dashboard_embed_instantiate_within_discord_limits(self) -> None:
        self.db.upsert_user(
            "u_ui",
            class_name="4A",
            bell_schedule=get_default_bell_schedule("hk_7p"),
            cycle_days={"1": [{"period": 1, "subject": "ENG"}]},
        )
        self.db.update_user_dm_push("u_ui", enabled=True, push_time="21:30")
        u_rec = self.db.get_user("u_ui")
        emb = build_setup_dashboard_embed(u_rec, None)
        self.assertIn("21:30", emb.description or "")
        self.assertIn("4. 每晚私訊推送", emb.description or "")
        self.assertNotIn("鐘點／壓縮時間表", emb.description or "")
        self.assertIn("08:30–15:35", emb.description or "")

        draft = {
            "school_name": "Example Secondary School",
            "academic_year": "2026-27",
            "calendar_mode": "snapshot",
            "cycle_length": 6,
            "source_url": "https://example.edu.hk/cal.pdf",
            "calendar_payload": {"cycle_days": {}, "event_ranges": [], "offline_config": {}},
            "summary": {"cycle_days": 0, "holidays": 1, "exams": 0, "compressed": 0, "events": 0},
        }

        async def _check() -> None:
            # 1. Brand-new user: hides Personal hub, hides Share/Delete, keeps quick Redeem & Language
            v_dash_new = SetupDashboardView(self.db, "u_new", self.cooldowns)
            new_labels = [c.label for c in v_dash_new.children if isinstance(c, discord.ui.Button)]
            self.assertEqual(new_labels, ["📅 校曆設定", "📄 課表匯入", "🔗 輸分享碼", "🌐 語言"])
            self.assertEqual(v_dash_new.timeout, 1800)
            v_tt_new = TimetableMenuView(self.db, self.cooldowns, "u_new")
            self.assertEqual(v_tt_new.timeout, 1800)
            tt_new_labels = [c.label for c in v_tt_new.children if isinstance(c, discord.ui.Button)]
            self.assertEqual(tt_new_labels, ["📄上傳 PDF/JSON", "📋 AI Prompt", "📥 貼課表 JSON", "✨ 體驗示例", "⬅️ 返回主頁"])
            self.assertNotIn("📄 PDF 方法", tt_new_labels)
            v_more_new = MoreMenuView(self.db, self.cooldowns, "u_new")
            self.assertEqual(
                [c.label for c in v_more_new.children if isinstance(c, discord.ui.Button)],
                ["🔗 輸分享碼", "📣 分享機器人", "⬅️ 返回主頁"],
            )

            # 2. Bound-school-only user (no timetable yet): hides Personal hub, hides Demo & Create Share, keeps Delete
            self.db.upsert_school(
                school_key="sch_ics_ui",
                name="Example Secondary School",
                short_name="ESS",
                calendar_mode="ics",
                cycle_length=7,
            )
            self.db.upsert_user("u_bound_only", school_key="sch_ics_ui")
            emb_no_tt = build_setup_dashboard_embed(self.db.get_user("u_bound_only"), self.db.get_school("sch_ics_ui"))
            # 3. 個人選修 must NOT show ✅ before any timetable is imported
            self.assertIn("⬜ **3. 個人選修**", emb_no_tt.description or "")
            v_dash_bound = SetupDashboardView(self.db, "u_bound_only", self.cooldowns)
            self.assertEqual(v_dash_bound.open_calendar_hub.label, "📅 管理校曆")
            self.assertEqual(
                [c.label for c in v_dash_bound.children if isinstance(c, discord.ui.Button)],
                ["📅 管理校曆", "📄 課表匯入", "🔗 分享更多", "🌐 語言"],
            )
            v_tt_bound = TimetableMenuView(self.db, self.cooldowns, "u_bound_only")
            self.assertEqual(
                [c.label for c in v_tt_bound.children if isinstance(c, discord.ui.Button)],
                ["📄上傳 PDF/JSON", "📋 AI Prompt", "📥 貼課表 JSON", "⬅️ 返回主頁"],
            )
            v_more_bound = MoreMenuView(self.db, self.cooldowns, "u_bound_only")
            self.assertEqual(
                [c.label for c in v_more_bound.children if isinstance(c, discord.ui.Button)],
                ["🔗 輸分享碼", "📣 分享機器人", "🗑️ 刪除資料", "⬅️ 返回主頁"],
            )
            v_cal_unbound = CalendarMenuView(self.db, self.cooldowns, "u_new")
            self.assertFalse(v_cal_unbound.is_manage_mode)
            self.assertEqual(len(v_cal_unbound.children), 6)
            v_cal_bound = CalendarMenuView(self.db, self.cooldowns, "u_bound_only")
            self.assertTrue(v_cal_bound.is_manage_mode)
            self.assertEqual(len(v_cal_bound.children), 4)
            bound_labels = [c.label for c in v_cal_bound.children if isinstance(c, discord.ui.Button)]
            self.assertIn("🔄 刷新校曆", bound_labels)
            self.assertIn("🔀 更換校曆", bound_labels)
            self.assertNotIn("🌐 官網/.ics", bound_labels)

            # 3. Timetable user WITHOUT electives (DM push ON vs OFF) jumps straight to 🔔 每晚私訊 and offers ⏱️ 編輯鐘點
            v_dash = SetupDashboardView(self.db, "u_ui", self.cooldowns)
            self.assertEqual(v_dash.timeout, 1800)
            self.assertEqual(
                [c.label for c in v_dash.children if isinstance(c, discord.ui.Button)],
                ["📅 校曆設定", "📄 更新課表", "🔔 每晚私訊", "🔗 分享更多", "🌐 語言"],
            )
            v_tt_saved = TimetableMenuView(self.db, self.cooldowns, "u_ui")
            self.assertEqual(
                [c.label for c in v_tt_saved.children if isinstance(c, discord.ui.Button)],
                ["📄上傳 PDF/JSON", "📋 AI Prompt", "📥 貼課表 JSON", "⏱️ 編輯鐘點", "📝 微調單節", "⬅️ 返回主頁"],
            )
            v_per_no_elec = PersonalMenuView(self.db, self.cooldowns, "u_ui")
            self.assertEqual(
                [c.label for c in v_per_no_elec.children if isinstance(c, discord.ui.Button)],
                ["🔔 每晚私訊", "⬅️ 返回主頁"],
            )
            v_more_full = MoreMenuView(self.db, self.cooldowns, "u_ui")
            self.assertEqual(
                [c.label for c in v_more_full.children if isinstance(c, discord.ui.Button)],
                ["🔗 輸分享碼", "📤 生分享碼", "📣 分享機器人", "💾 匯出備份", "🗑️ 刪除資料", "⬅️ 返回主頁"],
            )
            v_dm_on = DmPushSettingsView(self.db, self.cooldowns, "u_ui")
            self.assertEqual(len(v_dm_on.children), 4)
            self.db.upsert_user("u_dm_off", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
            v_dm_off = DmPushSettingsView(self.db, self.cooldowns, "u_dm_off")
            self.assertEqual(
                [c.label for c in v_dm_off.children if isinstance(c, discord.ui.Button)],
                ["🔔 開啟每晚私訊推送", "⬅️ 返回設定主頁"],
            )

            # 4. Timetable user WITH electives shows ⚙️ 個人提醒 hub without hardcoded ⏱️ 鐘點表
            self.db.upsert_user(
                "u_elec",
                class_name="4A",
                cycle_days={"1": [{"period": 1, "subject": "CHEM"}]},
                raw_class_template={
                    "elective_groups": {"Elective 1": [{"subject": "CHEM"}, {"subject": "PHY"}]},
                    "grid": {"1": [{"period": 1, "subject": "Elective 1"}]},
                },
            )
            v_dash_elec = SetupDashboardView(self.db, "u_elec", self.cooldowns)
            self.assertEqual(
                [c.label for c in v_dash_elec.children if isinstance(c, discord.ui.Button)],
                ["📅 校曆設定", "📄 更新課表", "⚙️ 個人提醒", "🔗 分享更多", "🌐 語言"],
            )
            v_per_elec = PersonalMenuView(self.db, self.cooldowns, "u_elec")
            self.assertEqual(
                [c.label for c in v_per_elec.children if isinstance(c, discord.ui.Button)],
                ["🎯 選修科", "🔔 每晚私訊", "⬅️ 返回主頁"],
            )

            # 5. CalendarLibraryView hides search when empty, hides prompt when show_prompt_btn=False,
            #    and never exposes paid AI file-upload buttons even if API keys exist in env
            with patch.dict("os.environ", {"GEMINI_API_KEY": "unused", "DEEPSEEK_API_KEY": "unused"}, clear=False):
                v_lib_empty = CalendarLibraryView(self.db, self.cooldowns, "u_ui")
            self.assertEqual(
                [c.label for c in v_lib_empty.children if isinstance(c, discord.ui.Button)],
                ["📥 貼校曆 JSON", "📄 傳校曆 JSON", "📋 校曆 Prompt", "⬅️ 返回主頁"],
            )
            preview_txt = build_snapshot_preview_text(draft, warnings=["測試警告"], checked_weekdays=2)
            self.assertIn("JSON 驗證", preview_txt)
            self.assertIn("通過 2 個跨月星期指紋", preview_txt)
            v_lib_no_prompt = CalendarLibraryView(self.db, self.cooldowns, "u_ui", show_prompt_btn=False)
            self.assertEqual(
                [c.label for c in v_lib_no_prompt.children if isinstance(c, discord.ui.Button)],
                ["📥 貼校曆 JSON", "📄 傳校曆 JSON", "⬅️ 返回主頁"],
            )
            self.db.create_calendar_snapshot(
                school_name="Example Secondary School",
                academic_year="2026-27",
                calendar_payload={"cycle_days": {"2026-09-02": 1}, "event_ranges": []},
                creator_user_id="u_ui",
            )
            v_lib_nonempty = CalendarLibraryView(self.db, self.cooldowns, "u_ui")
            self.assertEqual(
                [c.label for c in v_lib_nonempty.children if isinstance(c, discord.ui.Button)],
                ["🔎 搜尋校曆庫", "📥 貼校曆 JSON", "📄 傳校曆 JSON", "📋 校曆 Prompt", "⬅️ 返回主頁"],
            )

            # 6. CalibrationView hides reset when no override exists and adapts labels by calendar_mode
            v_cal_none = CalibrationView(self.db, "u_bound_only", self.cooldowns)
            self.assertEqual(
                [c.label for c in v_cal_none.children if isinstance(c, discord.ui.Button)],
                ["🌀 設定今日為 Day X"],
            )
            self.db.update_user_calibration("u_bound_only", {"anchor_date": "2026-12-07", "anchor_day": 2, "cycle_length": 7})
            v_cal_ics = CalibrationView(self.db, "u_bound_only", self.cooldowns)
            self.assertEqual(
                [c.label for c in v_cal_ics.children if isinstance(c, discord.ui.Button)],
                ["🌀 設定今日為 Day X", "🔄 恢復跟隨官網校曆"],
            )
            self.db.upsert_school(
                school_key="sch_oe_ui",
                name="Parity School",
                short_name="PS",
                calendar_mode="odd_even",
                cycle_length=10,
            )
            self.db.upsert_user(
                "u_oe_cal",
                school_key="sch_oe_ui",
                calibration={"anchor_date": "2026-12-07", "anchor_day": 1, "anchor_week": "A", "cycle_length": 10},
            )
            v_cal_oe = CalibrationView(self.db, "u_oe_cal", self.cooldowns)
            self.assertEqual(
                [c.label for c in v_cal_oe.children if isinstance(c, discord.ui.Button)],
                ["🌀 設定 Week A / B", "🔄 恢復原始基準"],
            )
            v_cal_oe_menu = CalendarMenuView(self.db, self.cooldowns, "u_oe_cal")
            oe_menu_labels = [c.label for c in v_cal_oe_menu.children if isinstance(c, discord.ui.Button)]
            self.assertIn("✏️ 假期與考試", oe_menu_labels)
            self.assertNotIn("✏️ 假期與考試", bound_labels)

            # 7. Label length guard across all mobile hubs + modal/preview smoke checks
            for hub in (
                v_dash_new,
                v_dash_bound,
                v_dash,
                v_dash_elec,
                v_cal_unbound,
                v_cal_bound,
                v_tt_new,
                v_tt_bound,
                v_tt_saved,
                v_per_no_elec,
                v_per_elec,
                v_more_new,
                v_more_bound,
                v_more_full,
            ):
                for btn in hub.children:
                    self.assertIsInstance(btn, discord.ui.Button)
                    self.assertLessEqual(len(btn.label or ""), 12)

            v_prev = SnapshotPreviewConfirmView(self.db, self.cooldowns, "u_ui", draft)
            m_oe = OddEvenCalendarModal(self.db, self.cooldowns, "u_ui")
            self.assertGreaterEqual(len(v_prev.children), 2)
            self.assertGreaterEqual(len(m_oe.children), 4)

        asyncio.run(_check())

    def test_mobile_copyable_prompts_and_share_code_keep_pure_content_and_guide_embed(self) -> None:
        self.db.upsert_user("u_copy", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})

        class _DummyResp:
            def __init__(self) -> None:
                self.kwargs: dict[str, object] = {}

            async def edit_message(self, **kwargs) -> None:
                self.kwargs = kwargs

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.kwargs = {"content": content, **kwargs}

        class _DummyUser:
            id = "u_copy"

        class _DummyInter:
            def __init__(self, guild: object = None) -> None:
                self.user = _DummyUser()
                self.guild = guild
                self.response = _DummyResp()

        async def _run() -> None:
            v_tt = TimetableMenuView(self.db, self.cooldowns, "u_copy")
            inter_tt = _DummyInter()
            await v_tt._on_ai_json(inter_tt)
            tt_content = str(inter_tt.response.kwargs.get("content") or "")
            self.assertEqual(tt_content, AI_CONVERSION_PROMPT)
            self.assertLessEqual(len(tt_content), 2000)
            self.assertNotIn("Track B", tt_content)
            self.assertNotIn("```text", tt_content)
            self.assertIsInstance(inter_tt.response.kwargs.get("embed"), discord.Embed)

            v_lib = CalendarLibraryView(self.db, self.cooldowns, "u_copy")
            inter_lib = _DummyInter()
            await v_lib._on_prompt(inter_lib)
            lib_content = str(inter_lib.response.kwargs.get("content") or "")
            self.assertEqual(lib_content, CALENDAR_AI_CONVERSION_PROMPT)
            self.assertLessEqual(len(lib_content), 2000)
            self.assertNotIn("```text", lib_content)
            self.assertIsInstance(inter_lib.response.kwargs.get("embed"), discord.Embed)

            v_more = MoreMenuView(self.db, self.cooldowns, "u_copy")
            inter_share = _DummyInter(guild=None)
            await v_more._on_create_share(inter_share)
            share_content = str(inter_share.response.kwargs.get("content") or "")
            self.assertTrue(share_content.startswith("HK-"))
            self.assertNotIn("/setup", share_content)
            self.assertNotIn("\n", share_content)
            self.assertIsInstance(inter_share.response.kwargs.get("embed"), discord.Embed)
            self.assertFalse(inter_share.response.kwargs.get("ephemeral"))

            # Truncated ~4000-char JSON triggers clear Discord 4000-char guidance
            modal = PasteAiJsonModal(self.db, self.cooldowns, "u_copy")
            modal.json_input._value = '{"grid":{"1":[{"period":1,"subject":"' + ("A" * 3965)
            inter_trunc = _DummyInter()
            await modal.on_submit(inter_trunc)
            trunc_msg = str(inter_trunc.response.kwargs.get("content") or "")
            self.assertIn("4000 字上限", trunc_msg)
            self.assertIn("單行無換行格式", trunc_msg)
            self.assertIn("上傳 PDF", trunc_msg)

        asyncio.run(_run())

    def test_primary_weekly_mode_pdf_and_trilingual_localization(self) -> None:
        from hk_holidays import build_auto_day_reminders, lookup_subject_meta
        from schedule_engine import compute_weekly_day, format_cycle_slot_label
        from timetable_parser import get_ai_conversion_prompt, parse_timetable_tables

        # 1. Primary school fixed Mon-Fri PDF parsing (weekday headers + P4A + GS/PH/PS/HW)
        primary_table = [
            ["Time", "Mon", "Tue", "Wed", "Thu", "Fri"],
            ["08:20-08:55", "CHIN", "ENG", "MATH", "GS", "PH"],
            ["08:55-09:30", "PS\nSCI RM", "PE\nPLAYGROUND", "VA\nART RM", "MUS\nMUS RM", "HW"],
        ]
        parsed_pri = parse_timetable_tables([primary_table], full_text="Class: P4A  Room: 401")
        self.assertTrue(parsed_pri["ok"])
        self.assertEqual(parsed_pri["template"]["class_name"], "P4A")
        self.assertEqual(parsed_pri["template"]["cycle_length"], 5)
        self.assertEqual(parsed_pri["template"]["grid"]["4"][0]["subject"], "GS")
        self.assertEqual(parsed_pri["template"]["grid"]["5"][0]["subject"], "PH")

        # 2. Fixed weekly calendar mode: holiday on Thursday Oct 1 does NOT shift Friday (still slot 5!)
        off_cfg = {"use_hk_holidays": True, "school_weekdays": [0, 1, 2, 3, 4], "holidays": [], "exams": [], "compressed": []}
        thu_slot, thu_ev, thu_tags = compute_weekly_day(date(2026, 10, 1), off_cfg)
        self.assertIsNone(thu_slot)
        self.assertIn("holiday", thu_tags)
        self.assertTrue(any("National Day" in e for e in thu_ev))
        fri_slot, _, _ = compute_weekly_day(date(2026, 10, 2), off_cfg)
        self.assertEqual(fri_slot, 5)  # Friday stays slot 5!

        # 3. Trilingual support (zh-Hant / zh-Hans / en) across subjects, reminders, prompts, embeds, and UI buttons
        self.assertEqual(lookup_subject_meta("GS", lang="zh-Hant")["name"], "常識")
        self.assertEqual(lookup_subject_meta("GS", lang="zh-Hans")["name"], "常识")
        self.assertEqual(lookup_subject_meta("GS", lang="en")["name"], "General Studies")
        self.assertEqual(lookup_subject_meta("PH", lang="en")["name"], "Primary Humanities")
        self.assertEqual(lookup_subject_meta("PS", lang="en")["name"], "Primary Science")

        self.assertEqual(format_cycle_slot_label(3, "weekly", lang="zh-Hant"), "週三")
        self.assertEqual(format_cycle_slot_label(3, "weekly", lang="zh-Hans"), "周三")
        self.assertEqual(format_cycle_slot_label(3, "weekly", lang="en"), "Wed")

        en_rem = build_auto_day_reminders([{"period": 1, "subject": "PE", "room": "GYM"}], lang="en")
        self.assertIn("PE kit", en_rem)
        hans_rem = build_auto_day_reminders([{"period": 1, "subject": "PE", "room": "GYM"}], lang="zh-Hans")
        self.assertIn("体育服", hans_rem)

        self.assertIn("Primary/Secondary", get_ai_conversion_prompt("en"))
        self.assertIn("小学", get_ai_conversion_prompt("zh-Hans"))

        class _DummyResp:
            def __init__(self) -> None:
                self.edits: list[dict] = []

            async def edit_message(self, **kwargs) -> None:
                self.edits.append(kwargs)

        class _DummyInter:
            def __init__(self, uid: str) -> None:
                self.user = type("U", (), {"id": uid})()
                self.response = _DummyResp()

        async def _run() -> None:
            # WeeklyCalendarModal binds primary school cleanly
            wk_modal = WeeklyCalendarModal(self.db, self.cooldowns, "u_pri")
            wk_modal.school_name._value = "Example Primary School"
            wk_modal.hk_holidays._value = "Yes"
            wk_modal.custom_holidays._value = ""
            await wk_modal.on_submit(_DummyInter("u_pri"))
            u_pri = self.db.get_user("u_pri")
            sch_pri = self.db.get_school(u_pri["school_key"])
            self.assertEqual(sch_pri["calendar_mode"], "weekly")
            self.assertEqual(sch_pri["cycle_length"], 5)

            # Attach primary timetable & verify zh-Hans and en embeds + button labels (all <= 12 chars)
            self.db.upsert_user(
                "u_pri",
                class_name="P4A",
                homeroom="401",
                cycle_days={
                    "1": [{"period": 1, "time": "08:20-08:55", "subject": "GS", "room": "401"}],
                    "3": [{"period": 1, "time": "08:20-08:55", "subject": "PE", "room": "GYM"}],
                },
            )
            for lang_code, expected_title, expected_lang_btn in (
                ("zh-Hant", "香港中小學課表機器人", "🌐 語言"),
                ("zh-Hans", "香港中小学课表机器人", "🌐 语言"),
                ("en", "HK School Timetable Bot", "🌐 Language"),
            ):
                self.db.update_user_language("u_pri", lang_code)
                u_rec = self.db.get_user("u_pri")
                self.assertEqual(u_rec["language"], lang_code)
                dash_emb = build_setup_dashboard_embed(u_rec, sch_pri)
                self.assertIn(expected_title, dash_emb.title or "")

                v_dash = SetupDashboardView(self.db, "u_pri", self.cooldowns)
                labels = [c.label for c in v_dash.children if isinstance(c, discord.ui.Button)]
                self.assertIn(expected_lang_btn, labels)
                for hub in (
                    v_dash,
                    CalendarMenuView(self.db, self.cooldowns, "u_pri"),
                    CalendarMenuView(self.db, self.cooldowns, "u_pri", force_bind=True),
                    TimetableMenuView(self.db, self.cooldowns, "u_pri"),
                    MoreMenuView(self.db, self.cooldowns, "u_pri"),
                    LanguagePickerView(self.db, self.cooldowns, "u_pri"),
                ):
                    for btn in hub.children:
                        if isinstance(btn, discord.ui.Button):
                            self.assertLessEqual(len(btn.label or ""), 12)

                hkt = timezone(timedelta(hours=8))
                payload, rcfg = build_user_schedule_payload(
                    self.db,
                    "u_pri",
                    mode="next_school",
                    custom="Wed",
                    now_dt=datetime(2026, 12, 7, 10, 0, tzinfo=hkt),
                )
                tt_emb = build_timetable_embed(payload, rcfg)
                if lang_code == "en":
                    self.assertIn("Wed Full Timetable", tt_emb.title or "")
                    self.assertIn("PE kit", tt_emb.fields[-1].value)
                elif lang_code == "zh-Hans":
                    self.assertIn("周三 完整课表", tt_emb.title or "")
                    self.assertIn("体育服", tt_emb.fields[-1].value)
                else:
                    self.assertIn("週三 完整課表", tt_emb.title or "")
                    self.assertIn("體育服", tt_emb.fields[-1].value)

        asyncio.run(_run())

    def test_trilingual_zero_leak_across_all_views_modals_and_hubs(self) -> None:
        import re
        from bot import PersistentTimetableView, QuickLookupModal
        from calendar_parser import get_calendar_ai_conversion_prompt
        from ui_setup import (
            AddLessonModal,
            AiTrackBView,
            CalendarLibraryView,
            CalendarSearchModal,
            CalendarSnapshotPickerView,
            CalibrationModal,
            CalibrationView,
            ConfirmDeleteView,
            CustomBellModal,
            DmPushSettingsView,
            EditDayTipModal,
            EditLessonDetailModal,
            EditOfflineEventsModal,
            EditTimetableView,
            ElectivePickerView,
            OddEvenCalendarModal,
            OfflineCalendarModal,
            PasteAiJsonModal,
            PasteCalendarJsonModal,
            PersonalMenuView,
            ShareBotView,
            ShareCodeRedeemModal,
            SnapshotPreviewConfirmView,
            UploadTimetablePdfModal,
            WebsiteIcsModal,
            build_snapshot_preview_text,
        )

        cjk_re = re.compile(r"[\u4e00-\u9fff]")

        def _assert_no_cjk(text: str | None, ctx: str) -> None:
            s = str(text or "")
            self.assertIsNone(cjk_re.search(s), f"CJK leak in English mode ({ctx}): {s!r}")

        def _inspect_view_en(view: discord.ui.View, name: str) -> None:
            for item in view.children:
                if isinstance(item, discord.ui.Button):
                    _assert_no_cjk(item.label, f"{name}.Button")
                elif isinstance(item, discord.ui.Select):
                    _assert_no_cjk(item.placeholder, f"{name}.Select.placeholder")
                    for opt in item.options:
                        _assert_no_cjk(opt.label, f"{name}.SelectOption.label")
                        _assert_no_cjk(opt.description, f"{name}.SelectOption.desc")

        def _inspect_modal_en(modal: discord.ui.Modal, name: str) -> None:
            _assert_no_cjk(modal.title, f"{name}.title")
            self.assertLessEqual(len(modal.title), 45, f"{name}.title exceeds 45 chars")
            for item in modal.children:
                if isinstance(item, discord.ui.Label):
                    _assert_no_cjk(item.text, f"{name}.Label.text")
                    self.assertLessEqual(len(item.text), 45, f"{name}.Label.text exceeds 45 chars")
                    _assert_no_cjk(item.description, f"{name}.Label.desc")
                    comp = item.component
                    if isinstance(comp, discord.ui.TextInput):
                        _assert_no_cjk(comp.placeholder, f"{name}.TextInput.placeholder")
                        _assert_no_cjk(comp.default, f"{name}.TextInput.default")
                elif isinstance(item, discord.ui.TextInput):
                    _assert_no_cjk(item.label, f"{name}.TextInput.label")
                    _assert_no_cjk(item.placeholder, f"{name}.TextInput.placeholder")

        def _inspect_embed_en(embed: discord.Embed | None, name: str) -> None:
            if embed is None:
                return
            _assert_no_cjk(embed.title, f"{name}.title")
            _assert_no_cjk(embed.description, f"{name}.description")
            if embed.author and embed.author.name:
                _assert_no_cjk(embed.author.name, f"{name}.author")
            if embed.footer and embed.footer.text:
                _assert_no_cjk(embed.footer.text, f"{name}.footer")
            for f in embed.fields:
                _assert_no_cjk(f.name, f"{name}.field.name")
                _assert_no_cjk(f.value, f"{name}.field.value")

        class _CaptureResp:
            def __init__(self) -> None:
                self.edits: list[dict] = []
                self.sent: list[dict] = []

            async def edit_message(self, **kwargs) -> None:
                self.edits.append(kwargs)

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.sent.append({"content": content, **kwargs})

        class _Inter:
            def __init__(self, uid: str) -> None:
                self.user = type("U", (), {"id": uid})()
                self.guild = None
                self.response = _CaptureResp()

        async def _run() -> None:
            uid = "u_en_audit"
            tpl = {
                "class_name": "4A",
                "homeroom": "R301",
                "elective_groups": {
                    "X1": [
                        {"subject": "CHEM", "teacher": "T05", "room": "C.LAB"},
                        {"subject": "PHY", "teacher": "T08", "room": "P.LAB"},
                    ]
                },
                "grid": {
                    "1": [
                        {"period": 1, "time": "08:30-09:15", "subject": "ENG", "room": "R301"},
                        {"period": 2, "time": "09:15-10:00", "subject": "PE", "room": "GYM"},
                    ]
                },
            }
            self.db.upsert_school(
                school_key="weekly-audit-en",
                name="Example Primary School",
                short_name="EPS",
                calendar_mode="weekly",
                cycle_length=5,
                offline_config={"calendar_mode": "weekly", "cycle_length": 5, "use_hk_holidays": True},
            )
            self.db.upsert_user(
                uid,
                school_key="weekly-audit-en",
                class_name="4A",
                homeroom="R301",
                electives_summary="CHEM",
                cycle_days=tpl["grid"],
                raw_class_template=tpl,
                language="en",
            )
            self.db.update_user_dm_push(uid, enabled=True, push_time="21:00")

            # 1. Sub-hub banners & views in English mode (the exact bug reported by user!)
            dash = SetupDashboardView(self.db, uid, self.cooldowns)
            _inspect_view_en(dash, "SetupDashboardView")
            for cb_name in (
                "_on_open_calendar_hub",
                "_on_open_timetable_hub",
                "_on_open_personal_hub",
                "_on_open_dm_direct",
                "_on_open_more_hub",
            ):
                inter = _Inter(uid)
                await getattr(dash, cb_name)(inter)
                self.assertTrue(inter.response.edits, cb_name)
                last = inter.response.edits[-1]
                _assert_no_cjk(last.get("content"), f"SetupDashboardView.{cb_name}.content")
                if last.get("view") is not None:
                    _inspect_view_en(last["view"], f"SetupDashboardView.{cb_name}.view")

            # Unbound calendar hub banner
            self.db.upsert_user("u_en_new", language="en")
            dash_new = SetupDashboardView(self.db, "u_en_new", self.cooldowns)
            inter_new_cal = _Inter("u_en_new")
            await dash_new._on_open_calendar_hub(inter_new_cal)
            _assert_no_cjk(inter_new_cal.response.edits[-1].get("content"), "unbound_calendar_hub")
            inter_new_tt = _Inter("u_en_new")
            await dash_new._on_open_timetable_hub(inter_new_tt)
            _assert_no_cjk(inter_new_tt.response.edits[-1].get("content"), "unbound_timetable_hub")

            # 2. CalendarMenuView, CalendarLibraryView, TimetableMenuView, EditTimetableView, MoreMenuView callbacks
            cal_menu = CalendarMenuView(self.db, self.cooldowns, uid)
            for cb_name in ("_on_cal_library", "_on_calibrate", "_on_switch_calendar"):
                inter = _Inter(uid)
                await getattr(cal_menu, cb_name)(inter)
                last = inter.response.edits[-1]
                _assert_no_cjk(last.get("content"), f"CalendarMenuView.{cb_name}")
                if last.get("view"):
                    _inspect_view_en(last["view"], f"CalendarMenuView.{cb_name}.view")

            cal_lib = CalendarLibraryView(self.db, self.cooldowns, uid)
            _inspect_view_en(cal_lib, "CalendarLibraryView")
            inter_cp = _Inter(uid)
            await cal_lib._on_prompt(inter_cp)
            _assert_no_cjk(inter_cp.response.edits[-1].get("content"), "cal_prompt_content")
            _inspect_embed_en(inter_cp.response.edits[-1].get("embed"), "cal_prompt_embed")
            _assert_no_cjk(get_calendar_ai_conversion_prompt("en"), "get_calendar_ai_conversion_prompt(en)")

            tt_menu = TimetableMenuView(self.db, self.cooldowns, uid)
            inter_ai = _Inter(uid)
            await tt_menu._on_ai_json(inter_ai)
            _assert_no_cjk(inter_ai.response.edits[-1].get("content"), "tt_ai_prompt")
            _inspect_embed_en(inter_ai.response.edits[-1].get("embed"), "tt_ai_embed")
            _inspect_view_en(inter_ai.response.edits[-1].get("view"), "AiTrackBView")

            inter_ed = _Inter(uid)
            await tt_menu._on_edit_single_lesson(inter_ed)
            _inspect_embed_en(inter_ed.response.edits[-1].get("embed"), "EditTimetableView.embed")
            ed_view = inter_ed.response.edits[-1].get("view")
            _inspect_view_en(ed_view, "EditTimetableView")
            inter_back_tt = _Inter(uid)
            await ed_view._on_back_timetable(inter_back_tt)
            _assert_no_cjk(inter_back_tt.response.edits[-1].get("content"), "EditTimetableView._on_back_timetable")

            # 3. Remaining secondary views & preview text
            for v_name, v_obj in (
                ("DmPushSettingsView", DmPushSettingsView(self.db, self.cooldowns, uid)),
                ("PersonalMenuView", PersonalMenuView(self.db, self.cooldowns, uid)),
                ("MoreMenuView", MoreMenuView(self.db, self.cooldowns, uid)),
                ("ShareBotView", ShareBotView(self.db, self.cooldowns, uid, client_id="123456789012345678", in_guild=True, from_setup=True)),
                ("ConfirmDeleteView", ConfirmDeleteView(self.db, self.cooldowns, uid)),
                ("CalibrationView", CalibrationView(self.db, uid, self.cooldowns, from_setup=True)),
                ("AiTrackBView", AiTrackBView(self.db, self.cooldowns, uid)),
                ("ElectivePickerView", ElectivePickerView(self.db, uid, tpl, self.cooldowns)),
                (
                    "CalendarSnapshotPickerView",
                    CalendarSnapshotPickerView(
                        self.db,
                        self.cooldowns,
                        uid,
                        [{"snapshot_id": "CAL-TEST01", "school_name": "Example School", "academic_year": "2026-27", "adopt_count": 3}],
                    ),
                ),
                (
                    "SnapshotPreviewConfirmView",
                    SnapshotPreviewConfirmView(
                        self.db,
                        self.cooldowns,
                        uid,
                        {"school_name": "Example", "academic_year": "2026-27", "calendar_mode": "weekly", "cycle_length": 5, "calendar_payload": {}},
                    ),
                ),
                (
                    "PersistentTimetableView",
                    PersistentTimetableView(db=self.db, cooldowns=self.cooldowns, owner_id=uid, lang="en"),
                ),
            ):
                _inspect_view_en(v_obj, v_name)

            snap_prev = build_snapshot_preview_text(
                {
                    "school_name": "Example Primary School",
                    "academic_year": "2026-27",
                    "calendar_mode": "weekly",
                    "cycle_length": 5,
                    "source_url": "",
                    "summary": {"cycle_days": 5, "holidays": 1, "exams": 0, "compressed": 0, "events": 0},
                },
                checked_weekdays=3,
                lang="en",
            )
            _assert_no_cjk(snap_prev, "build_snapshot_preview_text(en)")

            # 4. ALL 16 Modals in English mode
            for m_name, m_obj in (
                ("WebsiteIcsModal", WebsiteIcsModal(self.db, self.cooldowns, uid)),
                ("OfflineCalendarModal", OfflineCalendarModal(self.db, self.cooldowns, uid)),
                ("OddEvenCalendarModal", OddEvenCalendarModal(self.db, self.cooldowns, uid)),
                ("WeeklyCalendarModal", WeeklyCalendarModal(self.db, self.cooldowns, uid)),
                ("CalendarSearchModal", CalendarSearchModal(self.db, self.cooldowns, uid)),
                ("PasteCalendarJsonModal", PasteCalendarJsonModal(self.db, self.cooldowns, uid)),
                ("ShareCodeRedeemModal", ShareCodeRedeemModal(self.db, self.cooldowns, uid)),
                ("PasteAiJsonModal", PasteAiJsonModal(self.db, self.cooldowns, uid)),
                ("UploadTimetablePdfModal", UploadTimetablePdfModal(self.db, self.cooldowns, uid)),
                ("CalibrationModal", CalibrationModal(self.db, uid, cooldowns=self.cooldowns, from_setup=True)),
                ("EditOfflineEventsModal", EditOfflineEventsModal(self.db, self.cooldowns, uid)),
                ("EditLessonDetailModal", EditLessonDetailModal(self.db, self.cooldowns, uid, day_num=1, period_num=1)),
                ("AddLessonModal", AddLessonModal(self.db, self.cooldowns, uid, day_num=1)),
                ("EditDayTipModal", EditDayTipModal(self.db, self.cooldowns, uid, day_num=1)),
                ("CustomBellModal", CustomBellModal(self.db, self.cooldowns, uid)),
                ("QuickLookupModal", QuickLookupModal(self.db, self.cooldowns, uid)),
            ):
                _inspect_modal_en(m_obj, m_name)

            # 5. Timetable Embeds in English mode (single + week + cycle + unconfigured)
            hkt = timezone(timedelta(hours=8))
            for q_mode, q_custom in (("next_school", ""), ("week", ""), ("next_school", "Mon")):
                payload, rcfg = build_user_schedule_payload(
                    self.db,
                    uid,
                    mode=q_mode,
                    custom=q_custom,
                    now_dt=datetime(2026, 12, 7, 10, 0, tzinfo=hkt),
                )
                _inspect_embed_en(build_timetable_embed(payload, rcfg), f"timetable_embed({q_mode},{q_custom})")

            unconf_emb = build_timetable_embed({"kind": "unconfigured", "language": "en"}, None)
            _inspect_embed_en(unconf_emb, "unconfigured_embed(en)")

            # 6. Simplified Chinese (zh-Hans) cleanliness check (zero stray Traditional chars!)
            self.db.update_user_language(uid, "zh-Hans")
            dash_sc = SetupDashboardView(self.db, uid, self.cooldowns)
            inter_sc_tt = _Inter(uid)
            await dash_sc._on_open_timetable_hub(inter_sc_tt)
            sc_tt_txt = inter_sc_tt.response.edits[-1].get("content") or ""
            self.assertIn("课表导入", sc_tt_txt)
            self.assertIn("编辑钟点", sc_tt_txt)
            for stray in ("課", "曆", "設", "訊", "檔", "匯", "庫", "備", "將", "狀", "驟", "薦", "銷", "湊"):
                self.assertNotIn(stray, sc_tt_txt)
            sc_cal_prompt = get_calendar_ai_conversion_prompt("zh-Hans")
            self.assertIn("单行紧凑", sc_cal_prompt)
            for stray in ("曆", "湊", "備", "將", "狀", "驟"):
                self.assertNotIn(stray, sc_cal_prompt)

            # 7. Pre-scanned live .ics schools directory search (bilingual) & 1-tap binding via CalendarLibraryView
            self.db.upsert_school(
                school_key="example-ics-school",
                name="Example Government Secondary School",
                short_name="EGSS",
                calendar_mode="ics",
                calendar_page_url="https://www.example.edu.hk/calendar",
                cycle_ics_url="https://calendar.google.com/calendar/ical/example/public/basic.ics",
                cycle_length=6,
            )
            self.db.update_school_cache(
                "example-ics-school",
                cycle_days={"2026-12-07": 1, "2026-12-08": 2},
                event_ranges=[],
                synced_at_ts=1796000000.0,
                synced_at_local="2026-12-07 10:00 HKT",
            )
            self.db.upsert_school(
                school_key="example-bilingual-school",
                name="示例官立中學 (Example Bilingual School)",
                short_name="示例官立中學",
                calendar_mode="ics",
                calendar_page_url="https://www.bilingual.edu.hk/calendar",
                cycle_ics_url="https://calendar.google.com/calendar/ical/bilingual/public/basic.ics",
                cycle_length=6,
            )
            self.assertEqual(self.db.count_ics_schools(), 2)
            self.assertEqual(len(self.db.search_ics_schools("示例官立")), 1)
            found_ics = self.db.search_ics_schools("Example Government")
            self.assertEqual(len(found_ics), 1)
            self.assertEqual(found_ics[0]["school_key"], "example-ics-school")

            # Also test events-only .ics (Primary weekly) & official web_calendar (Secondary offline) directory schools
            self.db.upsert_school(
                school_key="example-events-pri",
                name="Example Events Primary School",
                short_name="EEPS",
                calendar_mode="weekly",
                calendar_page_url="https://www.eeps.edu.hk/cal",
                events_ics_url="https://calendar.google.com/calendar/ical/eeps/public/basic.ics",
                cycle_length=5,
                offline_config={"calendar_mode": "weekly", "cycle_length": 5, "use_hk_holidays": True},
            )
            self.db.update_school_cache(
                "example-events-pri",
                cycle_days={},
                event_ranges=[{"start": "2026-12-09", "end": "2026-12-09", "summary": "School Holiday", "tags": ["holiday"]}],
                synced_at_ts=time.time(),
                synced_at_local="2026-12-07 10:00 HKT",
            )
            self.db.upsert_school(
                school_key="example-web-sec",
                name="Example Web Secondary School",
                short_name="EWSS",
                calendar_mode="offline",
                calendar_page_url="https://www.ewss.edu.hk/calendar.php",
                cycle_length=6,
                offline_config={"calendar_mode": "offline", "cycle_length": 6, "use_hk_holidays": True},
            )
            dir_counts = self.db.count_directory_schools()
            self.assertEqual(dir_counts["ics_cycle"], 2)
            self.assertEqual(dir_counts["ics_events"], 1)
            self.assertEqual(dir_counts["web_calendar"], 1)
            ordered_dir = self.db.search_directory_schools("Example")
            # Priority order: cycle .ics first, then events .ics, then web_calendar
            self.assertTrue(ordered_dir[0]["cycle_ics_url"])
            self.assertEqual(ordered_dir[-2]["school_key"], "example-events-pri")
            self.assertEqual(ordered_dir[-1]["school_key"], "example-web-sec")

            self.db.update_user_language(uid, "en")
            lib_view = CalendarLibraryView(self.db, self.cooldowns, uid)
            self.assertTrue(any(isinstance(c, discord.ui.Button) and "Search" in (c.label or "") for c in lib_view.children))
            en_only_dir = [s for s in ordered_dir if s["school_key"] != "example-bilingual-school"]
            picker_ics = CalendarSnapshotPickerView(self.db, self.cooldowns, uid, [], ics_schools=en_only_dir)
            _inspect_view_en(picker_ics, "CalendarSnapshotPickerView(all3)")
            for pick_key in ("ics:example-ics-school", "ics:example-events-pri", "ics:example-web-sec"):
                inter_pick = _Inter(uid)
                inter_pick.data = {"values": [pick_key]}
                await picker_ics._on_select(inter_pick)
                _assert_no_cjk(inter_pick.response.edits[-1].get("content"), f"bind_{pick_key}")

            # Verify hybrid events-only .ics holiday actually pauses Primary weekly classes on 2026-12-09
            self.db.bind_existing_school(uid, "example-events-pri")
            p_hol, _ = build_user_schedule_payload(
                self.db,
                uid,
                mode="next_school",
                custom="2026-12-09",
                now_dt=datetime(2026, 12, 7, 10, 0, tzinfo=hkt),
            )
            self.assertTrue(p_hol["info"]["is_holiday"])
            self.assertIsNone(p_hol["info"]["cycle_day"])

        asyncio.run(_run())

    def test_wave7_wave8_upload_calendar_label_and_calibration_modes(self) -> None:
        import types
        from ui_setup import CalibrationModal, DmPushSettingsView
        from ui_setup_library import UploadCalendarJsonModal

        # 1. EN UploadCalendarJsonModal label is never truncated mid-word
        self.db.upsert_user("u_en_lbl", language="en")
        up_m = UploadCalendarJsonModal(self.db, self.cooldowns, "u_en_lbl")
        lbl_txt = up_m.children[0].text
        self.assertLessEqual(len(lbl_txt), 45)
        self.assertIn("4K limit", lbl_txt)
        self.assertFalse(lbl_txt.endswith("limi"))

        # 2. CalibrationModal accepts max_user_day on ics_events_only / web_calendar_only schools
        self.db.upsert_school(
            school_key="ev-only-cal",
            name="Events Only School",
            short_name="EOS",
            calendar_mode="offline",
            cycle_length=0,
            offline_config={"directory_source": "ics_events_only"},
        )
        self.db.upsert_user(
            "u_ev_cal",
            school_key="ev-only-cal",
            class_name="4A",
            cycle_days={str(d): [{"period": 1, "subject": "ENG"}] for d in range(1, 9)},
        )

        class _MockResp:
            def __init__(self) -> None:
                self.sent: list[dict] = []
                self.edits: list[dict] = []

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.sent.append({"content": content, **kwargs})

            async def edit_message(self, content: str = "", **kwargs) -> None:
                self.edits.append({"content": content, **kwargs})

            def is_done(self) -> bool:
                return False

        async def _run() -> None:
            cal_m = CalibrationModal(self.db, "u_ev_cal", cooldowns=self.cooldowns, from_setup=False)
            cal_m.actual_day._value = "Day 8"
            cal_m.anchor_date._value = "2026-12-07"
            inter = types.SimpleNamespace(user=types.SimpleNamespace(id="u_ev_cal"), response=_MockResp(), message=None)
            await cal_m.on_submit(inter)
            self.assertEqual(self.db.get_user("u_ev_cal")["calibration"]["anchor_day"], 8)

            # 3. DmPushSettingsView handles missing user cleanly without AssertionError
            self.db.upsert_user("u_dm_gone", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
            dm_v = DmPushSettingsView(self.db, self.cooldowns, "u_dm_gone")
            toggle_btn = dm_v.children[0]
            self.db.delete_user_data("u_dm_gone")
            inter_gone = types.SimpleNamespace(user=types.SimpleNamespace(id="u_dm_gone"), response=_MockResp(), message=None)
            await toggle_btn.callback(inter_gone)
            self.assertEqual(len(inter_gone.response.sent), 1)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
