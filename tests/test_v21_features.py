import asyncio
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord

from ai_calendar_client import (
    get_configured_ai_providers,
    parse_calendar_file_with_capped_ai,
)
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
from tests.test_timetable_parser import _build_minimal_pdf_with_text
from timetable_parser import AI_CONVERSION_PROMPT
from ui_embeds import build_setup_dashboard_embed, build_timetable_embed
from ui_setup import (
    CalendarLibraryView,
    CalendarMenuView,
    CalibrationView,
    DmPushSettingsView,
    MoreMenuView,
    OddEvenCalendarModal,
    PasteAiJsonModal,
    PersonalMenuView,
    SetupDashboardView,
    SnapshotPreviewConfirmView,
    TimetableMenuView,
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

    def test_optin_capped_ai_cache_hit_quota_and_human_confirmation_gate(self) -> None:
        sample_bytes = b"%PDF-1.4 sample calendar bytes"
        import hashlib

        exact_sha = hashlib.sha256(sample_bytes).hexdigest()

        # 1. Default (both keys unset) -> graceful fallback to prompt mode without calling network
        with patch.dict("os.environ", {"GEMINI_API_KEY": "", "DEEPSEEK_API_KEY": ""}, clear=False):
            self.assertEqual(get_configured_ai_providers(), [])
            res_no_key = parse_calendar_file_with_capped_ai(
                self.db,
                "u_ai",
                sample_bytes,
                mime_type="application/pdf",
            )
            self.assertFalse(res_no_key["ok"])
            self.assertTrue(res_no_key["fallback_to_prompt"])
            self.assertFalse(res_no_key["ai_called"])

        # 2. Both keys set -> Gemini strictly runs FIRST; DeepSeek is not called when Gemini succeeds
        ai_json = json.dumps(
            {
                "school_name": "Gemini Verified College",
                "academic_year": "2026-27",
                "calendar_mode": "cycle",
                "cycle_length": 6,
                "anchor_date": "2026-09-02",
                "anchor_day": 1,
                "weekday_checks": [
                    {"date": "2026-09-02", "weekday": "Wed"},
                    {"date": "2026-10-15", "weekday": "Thu"},
                ],
                "holidays": [{"start": "2026-12-25", "end": "2026-12-26", "label": "Christmas"}],
            }
        )
        with patch.dict(
            "os.environ",
            {
                "GEMINI_API_KEY": "dummy-gem-key",
                "DEEPSEEK_API_KEY": "dummy-ds-key",
                "AI_USER_WEEKLY_LIMIT": "1",
                "AI_DAILY_GLOBAL_LIMIT": "5",
            },
            clear=False,
        ), patch("ai_calendar_client._call_gemini_multimodal", return_value=ai_json) as mock_gem, \
             patch("ai_calendar_client._call_deepseek_chat") as mock_ds:
            self.assertEqual(get_configured_ai_providers(), ["gemini", "deepseek"])
            res_ok = parse_calendar_file_with_capped_ai(
                self.db,
                "u_ai",
                sample_bytes,
                mime_type="application/pdf",
            )
            mock_gem.assert_called_once()
            mock_ds.assert_not_called()
            self.assertTrue(res_ok["ok"])
            self.assertTrue(res_ok["ai_called"])
            self.assertEqual(res_ok["ai_provider"], "gemini")
            self.assertTrue(res_ok["needs_confirmation"])
            self.assertEqual(res_ok["draft"]["source_sha256"], exact_sha)
            # Human confirmation gate: snapshot MUST NOT exist in DB yet!
            self.assertEqual(self.db.search_calendar_snapshots("Gemini Verified College"), [])

            # 3. Second distinct file from same user hits weekly limit (1/1) -> fallback_to_prompt!
            res_quota = parse_calendar_file_with_capped_ai(
                self.db,
                "u_ai",
                sample_bytes + b" slightly different screenshot pixel",
                mime_type="image/png",
            )
            self.assertFalse(res_quota["ok"])
            self.assertTrue(res_quota["fallback_to_prompt"])
            self.assertFalse(res_quota["ai_called"])

            # 4. Once snapshot with exact SHA-256 is saved, same file hits exact cache (0 AI calls even over quota!)
            self.db.create_calendar_snapshot(
                school_name="Gemini Verified College",
                academic_year="2026-27",
                calendar_payload=res_ok["draft"]["calendar_payload"],
                source_sha256=exact_sha,
                creator_user_id="u_ai",
            )
            res_cached = parse_calendar_file_with_capped_ai(
                self.db,
                "u_other_user",
                sample_bytes,
                mime_type="application/pdf",
            )
            self.assertTrue(res_cached["ok"])
            self.assertFalse(res_cached["ai_called"])
            self.assertEqual(res_cached["ai_provider"], "cache")
            self.assertIsNotNone(res_cached["cached_snapshot"])
            self.assertEqual(mock_gem.call_count, 1)

    def test_gemini_priority_and_deepseek_fallback_on_pdf_and_image(self) -> None:
        text_pdf_bytes = _build_minimal_pdf_with_text(
            [
                "Example Secondary School Calendar 2026-2027",
                "2026-09-02 Wednesday Day 1 First Day of Cycle",
                "2026-10-15 Thursday Normal School Day",
                "2026-12-25..2026-12-26 Christmas Holiday",
            ]
        )
        valid_ds_json = json.dumps(
            {
                "school_name": "DeepSeek Fallback School",
                "academic_year": "2026-27",
                "calendar_mode": "cycle",
                "cycle_length": 6,
                "anchor_date": "2026-09-02",
                "anchor_day": 1,
                "weekday_checks": [
                    {"date": "2026-09-02", "weekday": "Wed"},
                    {"date": "2026-10-15", "weekday": "Thu"},
                ],
                "holidays": [{"start": "2026-12-25", "end": "2026-12-26", "label": "Christmas"}],
            }
        )

        # Case A & B: Both keys set; Gemini hits 429 rate limit -> automatic failover to DeepSeek via pdfplumber text
        http_429 = urllib.error.HTTPError("https://generativelanguage.googleapis.com", 429, "Rate Limit", None, None)
        with patch.dict(
            "os.environ",
            {"GEMINI_API_KEY": "gem-k", "DEEPSEEK_API_KEY": "ds-k", "AI_USER_WEEKLY_LIMIT": "5"},
            clear=False,
        ), patch("ai_calendar_client._call_gemini_multimodal", side_effect=http_429) as mock_gem, \
             patch("ai_calendar_client._call_deepseek_chat", return_value=valid_ds_json) as mock_ds:
            res_fb = parse_calendar_file_with_capped_ai(
                self.db,
                "u_fb",
                text_pdf_bytes,
                mime_type="application/pdf",
            )
            mock_gem.assert_called_once()
            mock_ds.assert_called_once()
            # Ensure extracted PDF text actually passed to DeepSeek prompt
            self.assertIn("Example Secondary School Calendar", mock_ds.call_args[0][4])
            self.assertTrue(res_fb["ok"])
            self.assertEqual(res_fb["ai_provider"], "deepseek")
            self.assertTrue(res_fb["needs_confirmation"])
            preview_txt = build_snapshot_preview_text(
                res_fb["draft"],
                warnings=res_fb["warnings"],
                checked_weekdays=res_fb["checked_weekdays"],
                ai_used=True,
                ai_provider=res_fb["ai_provider"],
            )
            self.assertIn("DeepSeek AI 備援解析", preview_txt)

        # Case C: Only DeepSeek configured, image uploaded -> never sends image binary to text endpoint, graceful prompt fallback
        with patch.dict(
            "os.environ",
            {"GEMINI_API_KEY": "", "DEEPSEEK_API_KEY": "ds-k", "AI_USER_WEEKLY_LIMIT": "5"},
            clear=False,
        ), patch("ai_calendar_client._call_deepseek_chat") as mock_ds_img:
            self.assertEqual(get_configured_ai_providers(), ["deepseek"])
            res_img = parse_calendar_file_with_capped_ai(
                self.db,
                "u_ds_only",
                b"\x89PNG\r\n\x1a\nfakepng",
                mime_type="image/png",
            )
            mock_ds_img.assert_not_called()
            self.assertFalse(res_img["ok"])
            self.assertTrue(res_img["fallback_to_prompt"])
            self.assertIn("文字型 PDF", res_img["error"])

        # Case D: Only DeepSeek configured, text PDF uploaded -> works cleanly on DeepSeek alone
        with patch.dict(
            "os.environ",
            {"GEMINI_API_KEY": "", "DEEPSEEK_API_KEY": "ds-k", "AI_USER_WEEKLY_LIMIT": "5"},
            clear=False,
        ), patch("ai_calendar_client._call_deepseek_chat", return_value=valid_ds_json) as mock_ds_only:
            res_ds_only = parse_calendar_file_with_capped_ai(
                self.db,
                "u_ds_only",
                text_pdf_bytes + b" ",
                mime_type="application/pdf",
            )
            mock_ds_only.assert_called_once()
            self.assertTrue(res_ds_only["ok"])
            self.assertEqual(res_ds_only["ai_provider"], "deepseek")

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
            # 1. Brand-new user: hides Personal hub, hides Share/Delete, keeps quick Redeem & Demo
            v_dash_new = SetupDashboardView(self.db, "u_new", self.cooldowns)
            new_labels = [c.label for c in v_dash_new.children if isinstance(c, discord.ui.Button)]
            self.assertEqual(new_labels, ["📅 校曆設定", "📄 課表匯入", "🔗 輸分享碼"])
            self.assertEqual(v_dash_new.timeout, 1800)
            v_tt_new = TimetableMenuView(self.db, self.cooldowns, "u_new")
            self.assertEqual(v_tt_new.timeout, 1800)
            tt_new_labels = [c.label for c in v_tt_new.children if isinstance(c, discord.ui.Button)]
            self.assertEqual(tt_new_labels, ["📄 上傳 PDF", "📋 AI Prompt", "📥 貼課表 JSON", "✨ 體驗示例", "⬅️ 返回主頁"])
            self.assertNotIn("📄 PDF 方法", tt_new_labels)
            v_more_new = MoreMenuView(self.db, self.cooldowns, "u_new")
            self.assertEqual(
                [c.label for c in v_more_new.children if isinstance(c, discord.ui.Button)],
                ["🔗 輸分享碼", "⬅️ 返回主頁"],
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
                ["📅 管理校曆", "📄 課表匯入", "🔗 分享更多"],
            )
            v_tt_bound = TimetableMenuView(self.db, self.cooldowns, "u_bound_only")
            self.assertEqual(
                [c.label for c in v_tt_bound.children if isinstance(c, discord.ui.Button)],
                ["📄 上傳 PDF", "📋 AI Prompt", "📥 貼課表 JSON", "⬅️ 返回主頁"],
            )
            v_more_bound = MoreMenuView(self.db, self.cooldowns, "u_bound_only")
            self.assertEqual(
                [c.label for c in v_more_bound.children if isinstance(c, discord.ui.Button)],
                ["🔗 輸分享碼", "🗑️ 刪除資料", "⬅️ 返回主頁"],
            )
            v_cal_unbound = CalendarMenuView(self.db, self.cooldowns, "u_new")
            self.assertFalse(v_cal_unbound.is_manage_mode)
            self.assertEqual(len(v_cal_unbound.children), 5)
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
                ["📅 校曆設定", "📄 更新課表", "🔔 每晚私訊", "🔗 分享更多"],
            )
            v_tt_saved = TimetableMenuView(self.db, self.cooldowns, "u_ui")
            self.assertEqual(
                [c.label for c in v_tt_saved.children if isinstance(c, discord.ui.Button)],
                ["📄 上傳 PDF", "📋 AI Prompt", "📥 貼課表 JSON", "⏱️ 編輯鐘點", "⬅️ 返回主頁"],
            )
            v_per_no_elec = PersonalMenuView(self.db, self.cooldowns, "u_ui")
            self.assertEqual(
                [c.label for c in v_per_no_elec.children if isinstance(c, discord.ui.Button)],
                ["🔔 每晚私訊", "⬅️ 返回主頁"],
            )
            v_more_full = MoreMenuView(self.db, self.cooldowns, "u_ui")
            self.assertEqual(
                [c.label for c in v_more_full.children if isinstance(c, discord.ui.Button)],
                ["🔗 輸分享碼", "📤 生分享碼", "🗑️ 刪除資料", "⬅️ 返回主頁"],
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
                ["📅 校曆設定", "📄 更新課表", "⚙️ 個人提醒", "🔗 分享更多"],
            )
            v_per_elec = PersonalMenuView(self.db, self.cooldowns, "u_elec")
            self.assertEqual(
                [c.label for c in v_per_elec.children if isinstance(c, discord.ui.Button)],
                ["🎯 選修科", "🔔 每晚私訊", "⬅️ 返回主頁"],
            )

            # 5. CalendarLibraryView hides search when empty & hides prompt button when show_prompt_btn=False
            v_lib_empty = CalendarLibraryView(self.db, self.cooldowns, "u_ui")
            self.assertEqual(
                [c.label for c in v_lib_empty.children if isinstance(c, discord.ui.Button)],
                ["📥 貼校曆 JSON", "📋 校曆 Prompt", "⬅️ 返回主頁"],
            )
            v_lib_no_prompt = CalendarLibraryView(self.db, self.cooldowns, "u_ui", show_prompt_btn=False)
            self.assertEqual(
                [c.label for c in v_lib_no_prompt.children if isinstance(c, discord.ui.Button)],
                ["📥 貼校曆 JSON", "⬅️ 返回主頁"],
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
                ["🔎 搜尋校曆庫", "📥 貼校曆 JSON", "📋 校曆 Prompt", "⬅️ 返回主頁"],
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


if __name__ == "__main__":
    unittest.main()
