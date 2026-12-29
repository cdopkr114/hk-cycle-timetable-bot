import asyncio
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord

from bot import (
    PersistentTimetableView,
    QuickLookupModal,
    TimetableBotClient,
    _check_card_owner,
    _extract_card_cursor,
    rotate_log_file_if_needed,
)
from db import CooldownManager, TimetableDB
from hk_holidays import BELL_PRESETS, get_default_bell_schedule
from timetable_parser import parse_ai_json_timetable
from ui_embeds import build_timetable_embed
from ui_setup import (
    AddLessonModal,
    CalendarMenuView,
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
    MoreMenuView,
    OfflineCalendarModal,
    SetupDashboardView,
    ShareCodeRedeemModal,
    TimetableMenuView,
    UploadTimetablePdfModal,
    WebsiteIcsModal,
    apply_demo_profile,
    build_user_backup_json,
)


class TestUIAndBot(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = TimetableDB(Path(self.tmpdir.name) / "ui.db")
        self.cooldowns = CooldownManager()

    def tearDown(self) -> None:
        self.db.close()
        self.tmpdir.cleanup()

    def test_modals_compute_today_dynamically_per_instantiation(self) -> None:
        hkt = timezone(timedelta(hours=8))

        async def _check() -> None:
            with patch("ui_setup.get_local_now", return_value=datetime(2026, 12, 6, 10, 0, tzinfo=hkt)):
                cal1 = CalibrationModal(self.db, "u1")
                off1 = OfflineCalendarModal(self.db, self.cooldowns, "u1")
            with patch("ui_setup.get_local_now", return_value=datetime(2027, 1, 15, 10, 0, tzinfo=hkt)):
                cal2 = CalibrationModal(self.db, "u1")
                off2 = OfflineCalendarModal(self.db, self.cooldowns, "u1")

            self.assertEqual(cal1.anchor_date.default, "2026-12-06")
            self.assertEqual(cal2.anchor_date.default, "2027-01-15")
            self.assertIn("2026-12-06", off1.anchor_info.placeholder or "")
            self.assertIn("2027-01-15", off2.anchor_info.placeholder or "")

        asyncio.run(_check())

    def test_elective_picker_preserves_custom_bell_schedule_and_cooldowns(self) -> None:
        bell_8p = get_default_bell_schedule("hk_8p")
        tpl = {
            "class_name": "4A",
            "homeroom": "R301",
            "elective_groups": {
                "Elective 1": [
                    {"subject": "CHEM", "teacher": "T05", "room": "C.LAB"},
                    {"subject": "PHY", "teacher": "T09", "room": "P.LAB"},
                ]
            },
            "grid": {
                "1": [{"period": 1, "subject": "Elective 1"}],
            },
        }
        self.db.upsert_user("u_bell", class_name="4A", bell_schedule=bell_8p, raw_class_template=tpl)

        class _DummyResponse:
            def __init__(self) -> None:
                self.edited = False

            async def edit_message(self, **kwargs) -> None:
                self.edited = True

        class _DummyUser:
            id = "u_bell"

        class _DummyInteraction:
            user = _DummyUser()
            response = _DummyResponse()

        async def _run() -> None:
            view = ElectivePickerView(self.db, "u_bell", tpl, self.cooldowns)
            self.assertIs(view.cooldowns, self.cooldowns)
            view.selected["Elective 1"] = "PHY"
            await view.confirm_btn.callback(_DummyInteraction())
            saved = self.db.get_user("u_bell")
            self.assertIsNotNone(saved)
            self.assertEqual(saved["electives_summary"], "PHY")
            self.assertEqual(saved["bell_schedule"], bell_8p)

        asyncio.run(_run())

    def test_setup_hook_global_vs_dev_guild_sync_and_idempotency(self) -> None:
        async def _noop() -> None:
            return None

        async def _run() -> None:
            # 1. Production mode (dev_guild_id=None): global sync once, zero duplicate guild sync
            prod_client = TimetableBotClient(db=self.db, cooldowns=self.cooldowns, dev_guild_id=None)
            with patch.object(prod_client.tree, "sync", new_callable=AsyncMock) as mock_sync, \
                 patch.object(prod_client.tree, "copy_global_to") as mock_copy, \
                 patch.object(prod_client, "periodic_ics_refresh_loop", side_effect=_noop):
                await prod_client.setup_hook()
                await prod_client.setup_hook()  # Second call must NOT re-sync!
                mock_sync.assert_awaited_once_with()
                mock_copy.assert_not_called()
                await prod_client.close()

            # 2. Dev guild mode: sync ONLY to dev_guild_id (never also global, preventing duplicates)
            dev_client = TimetableBotClient(db=self.db, cooldowns=self.cooldowns, dev_guild_id=123456789)
            with patch.object(dev_client.tree, "sync", new_callable=AsyncMock) as mock_sync, \
                 patch.object(dev_client.tree, "copy_global_to") as mock_copy, \
                 patch.object(dev_client, "periodic_ics_refresh_loop", side_effect=_noop):
                await dev_client.setup_hook()
                mock_copy.assert_called_once()
                mock_sync.assert_awaited_once()
                _, kwargs = mock_sync.call_args
                self.assertIsInstance(kwargs.get("guild"), discord.Object)
                self.assertEqual(kwargs["guild"].id, 123456789)
                await dev_client.close()

        asyncio.run(_run())

    def test_elective_picker_unique_values_for_same_subject_and_demo_dynamic_tips(self) -> None:
        tpl_dup = {
            "class_name": "4A",
            "homeroom": "R301",
            "elective_groups": {
                "Elective 1": [
                    {"subject": "CHEM", "teacher": "T05", "room": "C.LAB1"},
                    {"subject": "CHEM", "teacher": "T12", "room": "C.LAB2"},
                    {"subject": "PHY", "teacher": "T08", "room": "P.LAB"},
                ]
            },
            "grid": {"1": [{"period": 1, "subject": "Elective 1"}]},
        }

        class _DummyResponse:
            async def edit_message(self, **kwargs) -> None:
                return None

        class _DummyUser:
            id = "u_demo"

        class _DummyInteraction:
            user = _DummyUser()
            response = _DummyResponse()

        async def _run() -> None:
            picker = ElectivePickerView(self.db, "u_demo", tpl_dup, self.cooldowns)
            selects = [it for it in picker.children if isinstance(it, discord.ui.Select)]
            self.assertEqual(len(selects), 1)
            vals = [opt.value for opt in selects[0].options]
            self.assertEqual(vals, ["CHEM#1", "CHEM#2", "PHY"])
            self.assertEqual(len(vals), len(set(vals)))

            # Demo profile starts with CHEM (Day 1 has R302 override tip, Day 3 has PE tip); switching to PHY drops CHEM tip!
            rec_chem = apply_demo_profile(self.db, "u_demo")
            self.assertIn("CHEM", rec_chem["day_tips"].get("1", ""))
            self.assertIn("體育課", rec_chem["day_tips"].get("3", ""))

            demo_picker = ElectivePickerView(self.db, "u_demo", rec_chem["raw_class_template"], self.cooldowns)
            demo_picker.selected["Elective 1"] = "PHY"
            await demo_picker.confirm_btn.callback(_DummyInteraction())
            rec_phy = self.db.get_user("u_demo")
            self.assertIsNotNone(rec_phy)
            self.assertNotIn("CHEM", rec_phy["day_tips"].get("1", ""))
            self.assertNotIn("化學", rec_phy["day_tips"].get("4", ""))
            self.assertIn("體育課", rec_phy["day_tips"].get("3", ""))

        asyncio.run(_run())

    def test_setup_subviews_back_navigation_and_strict_calibration_validation(self) -> None:
        self.db.upsert_user(
            "u_cal",
            class_name="4A",
            cycle_days={
                "1": [{"period": 1, "subject": "ENG"}],
                "2": [{"period": 1, "subject": "MATH"}],
            },
        )

        class _DummyResponse:
            def __init__(self) -> None:
                self.last_msg = ""
                self.edited = False

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.last_msg = content

            async def edit_message(self, content: str = "", **kwargs) -> None:
                self.edited = True
                self.last_msg = content

        class _DummyUser:
            id = "u_cal"

        class _DummyInteraction:
            def __init__(self) -> None:
                self.user = _DummyUser()
                self.response = _DummyResponse()

        async def _run() -> None:
            bell_modal = CustomBellModal(self.db, self.cooldowns, "u_cal")
            bell_modal.regular_input._value = "08:10-08:50\n08:55-09:35\n11:00-11:45"
            bell_modal.compressed_input._value = "08:10-08:40\n08:40-09:10\n09:25-09:55"
            bell_inter = _DummyInteraction()
            await bell_modal.on_submit(bell_inter)
            self.assertTrue(bell_inter.response.edited)
            self.assertIn("08:10–11:45", bell_inter.response.last_msg)
            u_saved = self.db.get_user("u_cal")
            self.assertIsNotNone(u_saved)
            self.assertEqual(u_saved["bell_schedule"]["regular"]["dismissal_hm"], [11, 45])
            self.assertEqual(u_saved["bell_schedule"]["compressed"]["dismissal_hm"], [9, 55])

            cal_setup_view = CalibrationView(self.db, "u_cal", self.cooldowns, from_setup=True)
            self.assertTrue(any(getattr(it, "label", "") == "⬅️ 返回設定主頁" for it in cal_setup_view.children))

            # Anchor date cannot also be inside suspended_dates
            modal = CalibrationModal(self.db, "u_cal")
            modal.actual_day._value = "2"
            modal.anchor_date._value = "2026-09-02"
            modal.suspended_dates._value = "2026-09-02..2026-09-03"
            inter = _DummyInteraction()
            await modal.on_submit(inter)
            self.assertIn("不能同時列為停課日", inter.response.last_msg)

        asyncio.run(_run())

    def test_embed_clamps_oversized_events_and_fields(self) -> None:
        huge_event = "A" * 5000
        huge_tip = "T" * 2000
        payload = {
            "kind": "single",
            "heading_prefix": "📅 今天",
            "relative_label": "今天",
            "info": {
                "date": "2026-12-07",
                "weekday": "週一",
                "cycle_day": 1,
                "calibration_applied": False,
                "is_compressed": False,
                "is_exam": False,
                "is_holiday": False,
                "is_weekend": False,
                "events": [huge_event for _ in range(10)],
                "lessons": [{"period": 1, "time": "08:15-09:00", "subject": "ENG", "teacher": "T02", "room": "R301"}],
                "tip": huge_tip,
                "synced_at_local": "2026-12-07 08:00 HKT",
            },
        }
        embed = build_timetable_embed(payload, {})
        self.assertLessEqual(len(embed.description or ""), 4096)
        for field in embed.fields:
            self.assertLessEqual(len(field.name), 256)
            self.assertLessEqual(len(field.value), 1024)

    def test_persistent_view_user_install_ownership_and_error_tracking(self) -> None:
        async def _noop() -> None:
            return None

        async def _run() -> None:
            client = TimetableBotClient(db=self.db, cooldowns=self.cooldowns, dev_guild_id=None)

            # 1. Persistent view requirements: timeout=None, fixed custom_ids, is_persistent() == True
            view = PersistentTimetableView(db=self.db, cooldowns=self.cooldowns)
            self.assertIsNone(view.timeout)
            self.assertTrue(view.is_persistent())
            cids = {getattr(it, "custom_id", None) for it in view.children}
            self.assertEqual(
                cids,
                {
                    "hk_tt:mode_select",
                    "hk_tt:prev_day",
                    "hk_tt:next_day",
                    "hk_tt:quick_lookup",
                    "hk_tt:quick_calibrate",
                    "hk_tt:publish_card",
                },
            )
            sel_default = [it for it in view.children if isinstance(it, discord.ui.Select)][0]
            self.assertEqual(len(sel_default.options), 6)
            self.assertIn("refresh", [o.value for o in sel_default.options])

            # Context-pruned views hide irrelevant controls on offline / DM / unconfigured cards
            view_offline_dm = PersistentTimetableView(
                db=self.db,
                cooldowns=self.cooldowns,
                calendar_mode="offline",
                show_publish=False,
            )
            cids_off = {getattr(it, "custom_id", None) for it in view_offline_dm.children}
            self.assertEqual(
                cids_off,
                {
                    "hk_tt:mode_select",
                    "hk_tt:prev_day",
                    "hk_tt:next_day",
                    "hk_tt:quick_lookup",
                    "hk_tt:quick_calibrate",
                },
            )
            sel_off = [it for it in view_offline_dm.children if isinstance(it, discord.ui.Select)][0]
            self.assertNotIn("refresh", [o.value for o in sel_off.options])

            view_unconf = PersistentTimetableView(
                db=self.db,
                cooldowns=self.cooldowns,
                calendar_mode="unconfigured",
                show_publish=False,
                show_calibrate=False,
            )
            cids_unconf = {getattr(it, "custom_id", None) for it in view_unconf.children}
            self.assertEqual(cids_unconf, {"hk_tt:mode_select"})
            sel_unconf = [it for it in view_unconf.children if isinstance(it, discord.ui.Select)][0]
            self.assertNotIn("refresh", [o.value for o in sel_unconf.options])

            # hk_8p compressed dismissal matches Period 8 end time (12:45)
            p8_preset = BELL_PRESETS["hk_8p"]
            self.assertEqual(p8_preset["compressed"]["dismissal_hm"], [12, 45])
            self.assertIn("12:45", p8_preset["label"])
            self.assertNotIn("13:05", p8_preset["label"])
            self.assertIn("12:45", p8_preset["compressed"]["summary_note"])
            self.assertTrue(p8_preset["compressed"]["periods"]["8"].endswith("12:45"))

            # 2. All 4 slash commands enable Discord User Install + all contexts
            cmds = {c.name: c for c in client.tree.get_commands()}
            for name in ("setup", "timetable", "calibrate", "share"):
                self.assertIn(name, cmds)
                cmd = cmds[name]
                self.assertTrue(cmd.allowed_installs and cmd.allowed_installs.user and cmd.allowed_installs.guild)
                self.assertTrue(
                    cmd.allowed_contexts
                    and cmd.allowed_contexts.guild
                    and cmd.allowed_contexts.dm_channel
                    and cmd.allowed_contexts.private_channel
                )
            # /setup takes zero optional slash parameters so mobile users can launch immediately and follow guided buttons
            self.assertEqual(cmds["setup"].parameters, [])

            # 3. setup_hook registers persistent view once without duplication
            with patch.object(client.tree, "sync", new_callable=AsyncMock), \
                 patch.object(client, "periodic_ics_refresh_loop", side_effect=_noop):
                await client.setup_hook()
                await client.setup_hook()
                self.assertEqual(len(client.persistent_views), 1)

            # 4. Card ownership check works via message.interaction_metadata after restarts
            class _UserObj:
                def __init__(self, uid: int) -> None:
                    self.id = uid

            class _MetaObj:
                def __init__(self, uid: int) -> None:
                    self.user = _UserObj(uid)

            class _MsgObj:
                def __init__(self, uid: int) -> None:
                    self.interaction_metadata = _MetaObj(uid)

            class _InterObj:
                def __init__(self, caller: int, owner: int) -> None:
                    self.user = _UserObj(caller)
                    self.message = _MsgObj(owner)

            self.assertTrue(_check_card_owner(_InterObj(1001, 1001)))
            self.assertFalse(_check_card_owner(_InterObj(9999, 1001)))

            # 5. Global error handler returns ERR-XXXX and sends ephemeral tracking message
            class _FakeResp:
                def __init__(self) -> None:
                    self.sent = ""
                    self.ephemeral = False

                def is_done(self) -> bool:
                    return False

                async def send_message(self, content: str = "", *, ephemeral: bool = False) -> None:
                    self.sent = content
                    self.ephemeral = ephemeral

            class _ErrInter:
                command = cmds["timetable"]

                def __init__(self) -> None:
                    self.response = _FakeResp()

            err_inter = _ErrInter()
            with patch("sys.stderr"):
                err_id = await client._on_app_command_error(
                    err_inter,
                    discord.app_commands.AppCommandError("boom"),
                )
            self.assertTrue(err_id.startswith("ERR-"))
            self.assertIn(err_id, err_inter.response.sent)
            self.assertTrue(err_inter.response.ephemeral)
            await client.close()

        asyncio.run(_run())

    def test_website_ics_modal_and_refresh_use_thinking_defer_with_followup_fallback(self) -> None:
        fake_ics = {
            "school_key": "example-edu-hk",
            "name_hint": "Example Secondary School",
            "calendar_page_url": "https://example.edu.hk/cal",
            "cycle_ics_url": "https://example.edu.hk/cycle.ics",
            "events_ics_url": "",
            "cycle_length": 6,
            "cycle_days": {"2026-09-01": 1},
            "event_ranges": [],
            "cycle_days_count": 1,
            "events_count": 0,
        }

        class _FakeResp:
            def __init__(self) -> None:
                self.defer_calls: list[tuple[bool, bool]] = []
                self.done = False

            def is_done(self) -> bool:
                return self.done

            async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
                self.defer_calls.append((ephemeral, thinking))
                self.done = True

            async def send_message(self, content: str = "", *, ephemeral: bool = False) -> None:
                self.done = True

        class _FakeFollowup:
            def __init__(self) -> None:
                self.sent_calls: list[dict] = []

            async def send(self, content: str = "", **kwargs) -> None:
                self.sent_calls.append({"content": content, **kwargs})

        class _FakeInter:
            def __init__(self, uid: str, *, guild: object | None, fail_edit: bool = False) -> None:
                self.user = types.SimpleNamespace(id=uid)
                self.guild = guild
                self.response = _FakeResp()
                self.followup = _FakeFollowup()
                self.edit_calls: list[dict] = []
                self._fail_edit = fail_edit

            async def edit_original_response(self, **kwargs) -> None:
                if self._fail_edit:
                    raise discord.HTTPException(
                        types.SimpleNamespace(status=404, reason="Not Found"),
                        {"code": 10008, "message": "Unknown Message"},
                    )
                self.edit_calls.append(kwargs)

        async def _run() -> None:
            # 1. Server channel (guild present): ephemeral thinking defer + edit_original_response
            modal_guild = WebsiteIcsModal(self.db, self.cooldowns, "u_ics_guild")
            modal_guild.url_input._value = "example.edu.hk"
            modal_guild.school_name_input._value = ""
            inter_guild = _FakeInter("u_ics_guild", guild=object())

            with patch("ui_setup.discover_school_ics", return_value=fake_ics):
                await modal_guild.on_submit(inter_guild)

            self.assertEqual(inter_guild.response.defer_calls, [(False, False)])
            self.assertEqual(len(inter_guild.edit_calls), 1)
            self.assertIn("✅", inter_guild.edit_calls[0]["content"])
            self.assertIsInstance(inter_guild.edit_calls[0]["view"], SetupDashboardView)
            user_rec = self.db.get_user("u_ics_guild")
            self.assertIsNotNone(user_rec)
            self.assertEqual(user_rec["school_key"], "example-edu-hk")

            # 2. DM (guild=None) + HTTPException on edit_original_response -> falls back to followup.send cleanly
            modal_dm = WebsiteIcsModal(self.db, self.cooldowns, "u_ics_dm")
            modal_dm.url_input._value = "example.edu.hk"
            modal_dm.school_name_input._value = ""
            inter_dm = _FakeInter("u_ics_dm", guild=None, fail_edit=True)

            with patch("ui_setup.discover_school_ics", return_value=fake_ics):
                await modal_dm.on_submit(inter_dm)

            self.assertEqual(inter_dm.response.defer_calls, [(False, False)])
            self.assertEqual(len(inter_dm.followup.sent_calls), 1)
            fb_call = inter_dm.followup.sent_calls[0]
            self.assertFalse(fb_call["ephemeral"])
            self.assertIn("✅", fb_call["content"])
            self.assertIsInstance(fb_call["view"], SetupDashboardView)
            self.assertIsNotNone(fb_call.get("embed"))
            self.assertIsNotNone(fb_call.get("view"))

            # 3. CalendarMenuView._on_refresh also uses Type 6 in-place defer()
            cal_view = CalendarMenuView(self.db, self.cooldowns, "u_ics_guild")
            inter_refresh = _FakeInter("u_ics_guild", guild=object())
            sync_res = {
                "live_ok": True,
                "cycle_days_count": 1,
                "event_ranges_count": 0,
                "synced_at_local": "2026-12-06 23:54 HKT",
            }
            with patch("ui_setup.sync_school_calendar", return_value=sync_res):
                await cal_view._on_refresh(inter_refresh)

            self.assertEqual(inter_refresh.response.defer_calls, [(False, False)])
            self.assertEqual(len(inter_refresh.edit_calls), 1)
            self.assertIn("✅", inter_refresh.edit_calls[0]["content"])

        asyncio.run(_run())

    def test_upload_timetable_pdf_modal_file_upload_component_and_routes(self) -> None:
        class _FakeAttachment:
            def __init__(self, filename: str, content_type: str, data: bytes, size: int | None = None) -> None:
                self.filename = filename
                self.content_type = content_type
                self._data = data
                self.size = len(data) if size is None else size

            async def read(self) -> bytes:
                return self._data

        class _FakeResp:
            def __init__(self) -> None:
                self.defer_calls: list[tuple[bool, bool]] = []
                self.sent_msgs: list[tuple[str, bool]] = []
                self.done = False

            def is_done(self) -> bool:
                return self.done

            async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
                self.defer_calls.append((ephemeral, thinking))
                self.done = True

            async def send_message(self, content: str = "", *, ephemeral: bool = False) -> None:
                self.sent_msgs.append((content, ephemeral))
                self.done = True

        class _FakeInter:
            def __init__(self, uid: str, *, guild: object | None) -> None:
                self.user = types.SimpleNamespace(id=uid)
                self.guild = guild
                self.response = _FakeResp()
                self.edit_calls: list[dict] = []

            async def edit_original_response(self, **kwargs) -> None:
                self.edit_calls.append(kwargs)

        async def _run() -> None:
            # 1. Modal serializes with Discord Label (type 18) + FileUpload (type 19)
            modal = UploadTimetablePdfModal(self.db, self.cooldowns, "u_pdf_modal")
            payload = modal.to_dict()
            self.assertEqual(payload["components"][0]["type"], 18)
            inner = payload["components"][0]["component"]
            self.assertEqual(inner["type"], 19)
            self.assertEqual(inner["min_values"], 1)
            self.assertEqual(inner["max_values"], 1)
            self.assertTrue(inner["required"])

            # 2. Image screenshot gets redirected to AI Prompt cleanly
            modal.pdf_upload._values = [_FakeAttachment("timetable.png", "image/png", b"PNG")]
            inter_img = _FakeInter("u_pdf_modal", guild=object())
            await modal.on_submit(inter_img)
            self.assertEqual(len(inter_img.response.sent_msgs), 1)
            self.assertIn("AI Prompt", inter_img.response.sent_msgs[0][0])

            # 3. Oversized PDF (> 2 MB) is rejected before deferring
            modal.pdf_upload._values = [_FakeAttachment("huge.pdf", "application/pdf", b"%PDF", size=3 * 1024 * 1024)]
            inter_big = _FakeInter("u_pdf_modal", guild=object())
            await modal.on_submit(inter_big)
            self.assertEqual(len(inter_big.response.sent_msgs), 1)
            self.assertIn("2 MB", inter_big.response.sent_msgs[0][0])
            self.assertEqual(inter_big.response.defer_calls, [])

            # 4. Valid PDF parses via local pdfplumber and opens ElectivePickerView when electives exist
            fake_pdf_parsed = {
                "ok": True,
                "warnings": [],
                "template": {
                    "class_name": "4A",
                    "homeroom": "R301",
                    "cycle_length": 6,
                    "elective_groups": {
                        "Elective 1": [
                            {"subject": "CHEM", "teacher": "T05", "room": "C.LAB"},
                            {"subject": "PHY", "teacher": "T08", "room": "P.LAB"},
                        ]
                    },
                    "grid": {
                        "1": [
                            {"period": 1, "subject": "Elective 1"},
                            {"period": 2, "subject": "ENG", "teacher": "T02", "room": "R301"},
                        ]
                    },
                },
            }
            modal_ok = UploadTimetablePdfModal(self.db, CooldownManager(), "u_pdf_modal")
            modal_ok.pdf_upload._values = [_FakeAttachment("4A.pdf", "application/pdf", b"%PDF-1.4 mock")]
            inter_pdf = _FakeInter("u_pdf_modal", guild=object())
            with patch("ui_setup.parse_timetable_pdf", return_value=fake_pdf_parsed):
                await modal_ok.on_submit(inter_pdf)

            self.assertEqual(inter_pdf.response.defer_calls, [(False, False)])
            self.assertEqual(len(inter_pdf.edit_calls), 1)
            self.assertIn("PDF 課表解析成功", inter_pdf.edit_calls[0]["content"])
            self.assertIsInstance(inter_pdf.edit_calls[0]["view"], ElectivePickerView)

            # 5. Valid .json file upload also works inside the same modal
            json_bytes = (
                '{"class_name":"4A","homeroom":"R301","cycle_length":6,'
                '"cycle_days":{"1":[{"period":1,"subject":"ENG","teacher":"T02","room":"R301"}]}}'
            ).encode("utf-8")
            modal_json = UploadTimetablePdfModal(self.db, CooldownManager(), "u_json_modal")
            modal_json.pdf_upload._values = [_FakeAttachment("4A.json", "application/json", json_bytes)]
            inter_json = _FakeInter("u_json_modal", guild=None)
            await modal_json.on_submit(inter_json)

            self.assertEqual(inter_json.response.defer_calls, [(False, False)])
            self.assertEqual(len(inter_json.edit_calls), 1)
            self.assertIn("JSON 課表匯入成功", inter_json.edit_calls[0]["content"])
            self.assertIsInstance(inter_json.edit_calls[0]["view"], SetupDashboardView)

        asyncio.run(_run())

    def test_calibration_clear_on_school_switch_custom_bell_share_and_owner_guards(self) -> None:
        import warnings

        class _SimpleResp:
            def __init__(self) -> None:
                self.msgs: list[str] = []
                self.edits: list[dict] = []
                self.deferred = False

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.msgs.append(content)

            async def edit_message(self, content: str = "", **kwargs) -> None:
                self.edits.append({"content": content, **kwargs})

            async def defer(self, **kwargs) -> None:
                self.deferred = True

        class _SimpleInter:
            def __init__(self, uid: str, *, guild: object | None = None, values: list[str] | None = None) -> None:
                self.user = types.SimpleNamespace(id=uid)
                self.guild = guild
                self.response = _SimpleResp()
                self.data = {"values": values or []}

            async def edit_original_response(self, **kwargs) -> None:
                self.response.edits.append(kwargs)

        async def _run() -> None:
            # 1. Demo -> calibrate -> WebsiteIcsModal clears stale calibration
            apply_demo_profile(self.db, "u_sw")
            self.db.update_user_calibration("u_sw", {"anchor_date": "2026-09-03", "anchor_day": 4, "cycle_length": 6})
            self.assertIsNotNone(self.db.get_user("u_sw")["calibration"])

            fake_ics = {
                "school_key": "fresh-ics-school",
                "name_hint": "Fresh ICS School",
                "calendar_page_url": "https://fresh.edu.hk/cal",
                "cycle_ics_url": "https://fresh.edu.hk/c.ics",
                "events_ics_url": "",
                "cycle_length": 6,
                "cycle_days": {"2026-09-03": 1},
                "event_ranges": [],
                "cycle_days_count": 1,
                "events_count": 0,
            }
            m_ics = WebsiteIcsModal(self.db, CooldownManager(), "u_sw")
            m_ics.url_input._value = "fresh.edu.hk"
            m_ics.school_name_input._value = ""
            inter_sw = _SimpleInter("u_sw", guild=object())
            with patch("ui_setup.discover_school_ics", return_value=fake_ics):
                await m_ics.on_submit(inter_sw)
            self.assertIsNone(self.db.get_user("u_sw")["calibration"])

            # 2. CustomBellModal sets bell_from_source=True so ShareCode overwrites recipient's Demo bell
            self.db.upsert_user(
                "u_leader",
                school_key="fresh-ics-school",
                class_name="4A",
                cycle_days={"1": [{"period": 1, "subject": "ENG"}]},
                raw_class_template={
                    "class_name": "4A",
                    "cycle_length": 6,
                    "bell_from_source": False,
                    "grid": {"1": [{"period": 1, "subject": "ENG"}]},
                },
            )
            bell_m = CustomBellModal(self.db, CooldownManager(), "u_leader")
            bell_m.regular_input._value = "08:05-08:50"
            bell_m.compressed_input._value = ""
            await bell_m.on_submit(_SimpleInter("u_leader"))

            more_v = MoreMenuView(self.db, CooldownManager(), "u_leader")
            inter_mk = _SimpleInter("u_leader")
            await more_v._on_create_share(inter_mk)
            share_code = inter_mk.response.msgs[0]

            apply_demo_profile(self.db, "u_mate")
            self.db.update_user_calibration("u_mate", {"anchor_date": "2026-09-03", "anchor_day": 5, "cycle_length": 6})
            redeem_m = ShareCodeRedeemModal(self.db, CooldownManager(), "u_mate")
            redeem_m.code_input._value = share_code
            from tests.test_b2c2b_sync import _MockInter
            preview = _MockInter("u_mate")
            await redeem_m.on_submit(preview)
            await preview.response.edits[-1]["view"].confirm.callback(_SimpleInter("u_mate"))
            mate = self.db.get_user("u_mate")
            self.assertIsNone(mate["calibration"])
            self.assertEqual(mate["bell_schedule"]["regular"]["periods"]["1"], "08:05-08:50")

            # 3. CalibrationModal on odd_even maps '2' -> Week B and emits zero DeprecationWarnings
            self.db.upsert_school(
                school_key="oe-sch",
                name="OddEven College",
                short_name="OEC",
                calendar_mode="odd_even",
                cycle_length=10,
            )
            self.db.upsert_user("u_oe", school_key="oe-sch", class_name="4A")
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", DeprecationWarning)
                cal_oe = CalibrationModal(self.db, "u_oe")
            self.assertEqual([w for w in caught if issubclass(w.category, DeprecationWarning)], [])
            cal_oe.actual_day._value = "2"
            cal_oe.anchor_date._value = "2026-09-07"
            cal_oe.suspended_dates._value = ""
            await cal_oe.on_submit(_SimpleInter("u_oe"))
            self.assertEqual(self.db.get_user("u_oe")["calibration"]["anchor_week"], "B")

            # 4. Owner checks on _ElectiveGroupSelect, ConfirmDeleteView.cancel_btn, and _check_card_owner
            tpl_e = {
                "class_name": "4A",
                "elective_groups": {"E1": [{"subject": "CHEM"}, {"subject": "PHY"}]},
                "grid": {"1": [{"period": 1, "subject": "E1"}]},
            }
            ep_view = ElectivePickerView(self.db, "u_owner", tpl_e, self.cooldowns)
            sel_item = [c for c in ep_view.children if isinstance(c, discord.ui.Select)][0]
            sel_item._selected_values = ["PHY"]
            intruder = _SimpleInter("u_intruder")
            await sel_item.callback(intruder)
            self.assertEqual(ep_view.selected["E1"], "CHEM")
            self.assertTrue(any("本人" in m for m in intruder.response.msgs))

            del_view = ConfirmDeleteView(self.db, self.cooldowns, "u_owner")
            intruder_del = _SimpleInter("u_intruder")
            await del_view.cancel_btn.callback(intruder_del)
            self.assertEqual(del_view.user_id, "u_owner")
            self.assertEqual(intruder_del.response.edits, [])
            self.assertTrue(any("本人" in m for m in intruder_del.response.msgs))

            # Unattributed legacy card in a guild rejects non-owners; 1-on-1 DM allows
            unattr_guild = types.SimpleNamespace(
                user=types.SimpleNamespace(id=123),
                guild=object(),
                message=types.SimpleNamespace(interaction_metadata=None),
            )
            unattr_dm = types.SimpleNamespace(
                user=types.SimpleNamespace(id=123),
                guild=None,
                channel=types.SimpleNamespace(type=discord.ChannelType.private),
                message=types.SimpleNamespace(interaction_metadata=None),
            )
            self.assertFalse(_check_card_owner(unattr_guild, None))
            self.assertTrue(_check_card_owner(unattr_dm, None))

            # 5. Late-night DM push enable marks today pushed so it won't fire 30s later tonight
            self.db.upsert_user("u_late_dm", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
            dm_v = DmPushSettingsView(self.db, self.cooldowns, "u_late_dm")
            hkt = timezone(timedelta(hours=8))
            with patch("ui_setup.get_local_now", return_value=datetime(2026, 12, 7, 21, 15, tzinfo=hkt)):
                await dm_v._on_toggle(_SimpleInter("u_late_dm"))
            self.assertEqual(self.db.get_user("u_late_dm")["dm_last_pushed_date"], "2026-12-07")
            self.assertEqual(self.db.list_due_dm_push_users("2026-12-07", "21:16"), [])

            # 6. Log rotation copies to .1 and truncates in-place
            fake_log = Path(self.tmpdir.name) / "bot.log"
            fake_log.write_bytes(b"X" * 2048)
            self.assertTrue(rotate_log_file_if_needed(fake_log, max_bytes=1024))
            self.assertEqual(fake_log.stat().st_size, 0)
            self.assertEqual((Path(self.tmpdir.name) / "bot.log.1").stat().st_size, 2048)

        asyncio.run(_run())

    def test_card_day_step_quick_lookup_offline_events_single_lesson_and_backup_roundtrip(self) -> None:
        class _Resp:
            def __init__(self) -> None:
                self.sent: list[dict] = []
                self.edits: list[dict] = []
                self.deferred = False

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.sent.append({"content": content, **kwargs})

            async def edit_message(self, content: str = "", **kwargs) -> None:
                self.edits.append({"content": content, **kwargs})

            async def defer(self, **kwargs) -> None:
                self.deferred = True

        class _Inter:
            def __init__(self, uid: str, *, message: object | None = None, guild: object | None = None) -> None:
                self.user = types.SimpleNamespace(id=uid)
                self.guild = guild
                self.message = message
                self.response = _Resp()

            async def edit_original_response(self, **kwargs) -> None:
                self.response.edits.append(kwargs)

        async def _run() -> None:
            apply_demo_profile(self.db, "u_opt")

            # 1. EditOfflineEventsModal pre-fills and saves holidays/exams/compressed dates
            ev_modal = EditOfflineEventsModal(self.db, self.cooldowns, "u_opt")
            ev_modal.holidays_input._value = "2026-12-21..2027-01-01 聖誕假期"
            ev_modal.exams_input._value = "2027-01-04..2027-01-12 上學期考試"
            ev_modal.compressed_input._value = "2026-12-18 聖誕聯歡壓縮課表"
            inter_ev = _Inter("u_opt")
            await ev_modal.on_submit(inter_ev)
            self.assertIn("校曆特別日程已更新", inter_ev.response.edits[0]["content"])
            sch = self.db.get_school(self.db.get_user("u_opt")["school_key"])
            self.assertIsNotNone(sch)
            self.assertEqual(len(sch["offline_config"]["exams"]), 1)
            self.assertEqual(len(sch["offline_config"]["compressed"]), 1)

            # 2. Visual EditTimetableView + pre-filled EditLessonDetailModal / AddLessonModal / EditDayTipModal
            tt_menu = TimetableMenuView(self.db, self.cooldowns, "u_opt")
            inter_open_ed = _Inter("u_opt")
            await tt_menu._on_edit_single_lesson(inter_open_ed)
            self.assertIsInstance(inter_open_ed.response.edits[0]["view"], EditTimetableView)
            self.assertIn("Day 1", inter_open_ed.response.edits[0]["embed"].title)

            # Pre-filled EditLessonDetailModal loads existing subject/teacher/room and stays on EditTimetableView
            ed_modal = EditLessonDetailModal(self.db, self.cooldowns, "u_opt", day_num=1, period_num=2)
            self.assertTrue(bool(ed_modal.subject_input.default))
            ed_modal.subject_input._value = "PHY"
            ed_modal.teacher_input._value = "T09"
            ed_modal.room_input._value = "P.LAB"
            inter_ed = _Inter("u_opt")
            await ed_modal.on_submit(inter_ed)
            self.assertIsInstance(inter_ed.response.edits[0]["view"], EditTimetableView)
            self.assertEqual(inter_ed.response.edits[0]["view"].day_num, 1)
            u_after = self.db.get_user("u_opt")
            p2 = [x for x in u_after["cycle_days"]["1"] if x["period"] == 2][0]
            self.assertEqual(p2["subject"], "PHY")
            self.assertEqual(p2["teacher"], "T09")
            self.assertEqual(p2["room"], "P.LAB")

            # Pre-filled EditDayTipModal sets tip and stays on Day 2
            tip_modal = EditDayTipModal(self.db, self.cooldowns, "u_opt", day_num=2)
            tip_modal.tip_input._value = "記得帶計算機！"
            inter_tip = _Inter("u_opt")
            await tip_modal.on_submit(inter_tip)
            self.assertIsInstance(inter_tip.response.edits[0]["view"], EditTimetableView)
            self.assertEqual(self.db.get_user("u_opt")["day_tips"]["2"], "記得帶計算機！")
            tip_modal2 = EditDayTipModal(self.db, self.cooldowns, "u_opt", day_num=2)
            self.assertEqual(tip_modal2.tip_input.default, "記得帶計算機！")

            # Leaving subject blank deletes P2 (making it free), then AddLessonModal suggests P2 automatically!
            del_modal = EditLessonDetailModal(self.db, self.cooldowns, "u_opt", day_num=1, period_num=2)
            del_modal.subject_input._value = ""
            del_modal.teacher_input._value = ""
            del_modal.room_input._value = ""
            await del_modal.on_submit(_Inter("u_opt"))
            self.assertFalse(any(x["period"] == 2 for x in self.db.get_user("u_opt")["cycle_days"]["1"]))

            add_modal = AddLessonModal(self.db, self.cooldowns, "u_opt", day_num=1)
            self.assertEqual(add_modal.period_input.default, "2")
            add_modal.period_input._value = "2"
            add_modal.subject_input._value = "BIO"
            add_modal.teacher_input._value = "T11"
            add_modal.room_input._value = "B.LAB"
            inter_add = _Inter("u_opt")
            await add_modal.on_submit(inter_add)
            self.assertIsInstance(inter_add.response.edits[0]["view"], EditTimetableView)
            p2_new = [x for x in self.db.get_user("u_opt")["cycle_days"]["1"] if x["period"] == 2][0]
            self.assertEqual(p2_new["subject"], "BIO")
            self.assertEqual(p2_new["room"], "B.LAB")

            # 3. Backup JSON export round-trips cleanly via parse_ai_json_timetable
            more_v = MoreMenuView(self.db, self.cooldowns, "u_opt")
            inter_exp = _Inter("u_opt", guild=None)
            await more_v._on_export_backup(inter_exp)
            self.assertIsInstance(inter_exp.response.sent[0]["file"], discord.File)
            raw_backup = build_user_backup_json(self.db.get_user("u_opt"))
            parsed_bk = parse_ai_json_timetable(raw_backup)
            self.assertTrue(parsed_bk["ok"])
            self.assertEqual(parsed_bk["template"]["day_tips"]["2"], "記得帶計算機！")

            # 4. Persistent card ◀️/▶️ stepping + QuickLookupModal
            msg_date = types.SimpleNamespace(
                embeds=[types.SimpleNamespace(footer=types.SimpleNamespace(text="📅 2026-12-07 · 🌐 離線"))],
                flags=types.SimpleNamespace(ephemeral=False),
                interaction_metadata=types.SimpleNamespace(user=types.SimpleNamespace(id="u_opt")),
            )
            self.assertEqual(_extract_card_cursor(msg_date)[0], "date")
            pt_view = PersistentTimetableView(db=self.db, cooldowns=self.cooldowns, owner_id="u_opt")
            inter_nxt = _Inter("u_opt", message=msg_date)
            await pt_view.next_day_btn.callback(inter_nxt)
            self.assertIn("📅 2026-12-08", inter_nxt.response.edits[0]["embed"].footer.text)

            msg_cycle = types.SimpleNamespace(
                embeds=[types.SimpleNamespace(footer=types.SimpleNamespace(text="🏷️ Day 1 · 🌐 離線"))],
                flags=types.SimpleNamespace(ephemeral=False),
                interaction_metadata=types.SimpleNamespace(user=types.SimpleNamespace(id="u_opt")),
            )
            inter_prev_cyc = _Inter("u_opt", message=msg_cycle)
            await pt_view.prev_day_btn.callback(inter_prev_cyc)
            self.assertIn("🏷️ Day 6", inter_prev_cyc.response.edits[0]["embed"].footer.text)

            ql = QuickLookupModal(self.db, self.cooldowns, "u_opt")
            ql.query_input._value = "Day 2"
            inter_ql = _Inter("u_opt", message=msg_date)
            await ql.on_submit(inter_ql)
            self.assertIn("Day 2", inter_ql.response.edits[0]["embed"].title)

        asyncio.run(_run())

    def test_slash_command_trilingual_translator_payloads(self) -> None:
        import re
        from bot import TimetableTranslator

        cjk_re = re.compile(r"[\u4e00-\u9fff]")

        async def _run() -> None:
            client = TimetableBotClient(db=self.db, cooldowns=self.cooldowns, dev_guild_id=None)
            translator = TimetableTranslator()
            await client.tree.set_translator(translator)

            cmds = {c.name: c for c in client.tree.get_commands()}
            for name in ("setup", "timetable", "calibrate", "share"):
                payload = await cmds[name].get_translated_payload(client.tree, translator)
                desc_locs = payload.get("description_localizations") or {}
                self.assertIn("en-US", desc_locs, f"{name} missing en-US description")
                self.assertIn("en-GB", desc_locs, f"{name} missing en-GB description")
                self.assertIn("zh-CN", desc_locs, f"{name} missing zh-CN description")
                self.assertIn("zh-TW", desc_locs, f"{name} missing zh-TW description")
                self.assertIsNone(cjk_re.search(desc_locs["en-US"]), f"{name} en-US description leaked CJK")
                self.assertLessEqual(len(desc_locs["en-US"]), 100)
                self.assertLessEqual(len(desc_locs["zh-CN"]), 100)

            tt_payload = await cmds["timetable"].get_translated_payload(client.tree, translator)
            opts = tt_payload.get("options") or []
            self.assertEqual(len(opts), 3)
            en_param_names = [o["name_localizations"]["en-US"] for o in opts]
            zh_cn_param_names = [o["name_localizations"]["zh-CN"] for o in opts]
            self.assertEqual(en_param_names, ["option", "date", "private"])
            self.assertEqual(zh_cn_param_names, ["选项", "指定日期", "仅自己可见"])
            for o in opts:
                self.assertIsNone(cjk_re.search(o["description_localizations"]["en-US"]))
                for ch in o.get("choices") or []:
                    ch_locs = ch.get("name_localizations") or {}
                    self.assertIn("en-US", ch_locs)
                    self.assertIn("zh-CN", ch_locs)
                    self.assertIsNone(cjk_re.search(ch_locs["en-US"]), f"choice leaked CJK: {ch_locs['en-US']}")
                    self.assertNotIn("曆", ch_locs["zh-CN"])
                    self.assertNotIn("課", ch_locs["zh-CN"])
            await client.close()

        asyncio.run(_run())

    def test_audit_fixes_dup_refresh_fork_isolation_hybrid_ics_weekly_cal_en_tips_and_elective_memory(self) -> None:
        import re
        from schedule_engine import build_user_schedule_payload
        from ui_setup import CalendarMenuView, EditOfflineEventsModal

        cjk_re = re.compile(r"[\u4e00-\u9fff]")

        class _CaptureResp:
            def __init__(self) -> None:
                self.edits: list[dict] = []
                self.sent: list[dict] = []

            async def edit_message(self, content: str = "", **kwargs) -> None:
                self.edits.append({"content": content, **kwargs})

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.sent.append({"content": content, **kwargs})

        class _Inter:
            def __init__(self, uid: str) -> None:
                self.user = types.SimpleNamespace(id=uid)
                self.guild = None
                self.response = _CaptureResp()

        async def _run() -> None:
            # 1. No duplicate Refresh button when an 'ics' school also has events_ics_url
            self.db.upsert_school(
                school_key="dual-ics-school",
                name="Example Dual ICS School",
                short_name="EDIS",
                calendar_mode="ics",
                cycle_ics_url="https://calendar.google.com/calendar/ical/cycle/public/basic.ics",
                events_ics_url="https://calendar.google.com/calendar/ical/events/public/basic.ics",
                cycle_length=6,
            )
            self.db.upsert_user("u_dual_ics", school_key="dual-ics-school", class_name="4A")
            cal_view = CalendarMenuView(self.db, self.cooldowns, "u_dual_ics")
            refresh_btns = [
                it for it in cal_view.children
                if isinstance(it, discord.ui.Button) and "刷新" in (it.label or "")
            ]
            self.assertEqual(len(refresh_btns), 1)

            # 2. Copy-on-write fork isolation: editing holidays on a public directory school never mutates shared row
            self.db.upsert_school(
                school_key="public-dir-web",
                name="Public Directory Secondary School",
                short_name="PDSS",
                calendar_mode="offline",
                calendar_page_url="https://www.pdss.edu.hk/calendar",
                cycle_length=6,
                offline_config={"calendar_mode": "offline", "cycle_length": 6, "directory_source": "web_calendar", "holidays": []},
            )
            self.db.upsert_user("u_dir_a", school_key="public-dir-web", class_name="4A")
            self.db.upsert_user("u_dir_b", school_key="public-dir-web", class_name="4B")

            edit_ev = EditOfflineEventsModal(self.db, self.cooldowns, "u_dir_a")
            edit_ev.holidays_input._value = "2026-12-18 校慶特別假"
            edit_ev.exams_input._value = ""
            edit_ev.compressed_input._value = ""
            await edit_ev.on_submit(_Inter("u_dir_a"))

            pub_after = self.db.get_school("public-dir-web")
            self.assertEqual(pub_after["offline_config"]["holidays"], [])
            self.assertEqual(self.db.get_user("u_dir_b")["school_key"], "public-dir-web")
            forked_key = self.db.get_user("u_dir_a")["school_key"]
            self.assertTrue(forked_key.startswith("fork-"))
            self.assertEqual(len(self.db.get_school(forked_key)["offline_config"]["holidays"]), 1)
            self.assertEqual(self.db.count_directory_schools()["web_calendar"], 1)

            # 3. Hybrid events-only .ics school keeps Refresh in card dropdown & shows live events .ics sync banner
            self.db.upsert_school(
                school_key="hybrid-ev-sec",
                name="Hybrid Events Secondary School",
                short_name="HESS",
                calendar_mode="offline",
                events_ics_url="https://calendar.google.com/calendar/ical/hess/public/basic.ics",
                cycle_length=6,
                offline_config={"calendar_mode": "offline", "cycle_length": 6, "anchor_date": "2026-12-07", "anchor_day": 1},
            )
            self.db.upsert_user(
                "u_hybrid",
                school_key="hybrid-ev-sec",
                class_name="4A",
                cycle_days={"1": [{"period": 1, "subject": "ENG"}]},
            )
            fake_sync = {
                "synced_at_ts": 1796000000.0,
                "synced_at_local": "2026-12-07 10:00 HKT",
                "cycle_days_count": 0,
                "event_ranges_count": 12,
                "cycle_days": {},
                "event_ranges": [],
                "live_ok": True,
                "last_error": "",
            }
            with patch("schedule_engine.sync_school_calendar", return_value=fake_sync):
                p_hyb, rcfg_hyb = build_user_schedule_payload(self.db, "u_hybrid", mode="refresh")
            self.assertTrue(p_hyb["has_live_ics"])
            pt_hyb = PersistentTimetableView(
                db=self.db,
                cooldowns=self.cooldowns,
                owner_id="u_hybrid",
                calendar_mode=p_hyb["calendar_mode"],
                has_live_ics=p_hyb["has_live_ics"],
            )
            sel_hyb = [it for it in pt_hyb.children if isinstance(it, discord.ui.Select)][0]
            self.assertIn("refresh", [o.value for o in sel_hyb.options])
            emb_hyb = build_timetable_embed(p_hyb, rcfg_hyb)
            self.assertIn("已即時同步官網活動 `.ics`", emb_hyb.description or "")
            self.assertNotIn("無需依賴學校官網", emb_hyb.description or "")

            # 4. Primary fixed weekly calibration marks suspended days without asking for Day X or printing 'Day None'
            self.db.upsert_school(
                school_key="pri-weekly-cal",
                name="Example Primary School",
                short_name="EPS",
                calendar_mode="weekly",
                cycle_length=5,
                offline_config={"calendar_mode": "weekly", "cycle_length": 5, "use_hk_holidays": True},
            )
            self.db.upsert_user(
                "u_pri_cal",
                school_key="pri-weekly-cal",
                class_name="P4A",
                cycle_days={"1": [{"period": 1, "subject": "CHIN"}]},
            )
            cal_m_wk = CalibrationModal(self.db, "u_pri_cal", cooldowns=self.cooldowns, from_setup=True)
            self.assertEqual(len(cal_m_wk.children), 1)
            cal_m_wk.suspended_dates._value = "2026-12-07"
            inter_wk = _Inter("u_pri_cal")
            await cal_m_wk.on_submit(inter_wk)
            dash_emb = inter_wk.response.edits[-1]["embed"]
            self.assertIn("2026-12-07", dash_emb.description or "")
            self.assertNotIn("Day None", dash_emb.description or "")
            p_susp, _ = build_user_schedule_payload(self.db, "u_pri_cal", mode="next_school", custom="2026-12-07")
            self.assertTrue(p_susp["info"]["is_holiday"])
            self.assertIsNone(p_susp["info"]["cycle_day"])

            # 5. Auto-generated elective room-override & PE tips dynamically localize in English (zero CJK leak!)
            apply_demo_profile(self.db, "u_en_tips")
            self.db.update_user_language("u_en_tips", "en")
            for day_q in ("Day 1", "Day 3"):
                p_en, rcfg_en = build_user_schedule_payload(self.db, "u_en_tips", mode="next_school", custom=day_q)
                emb_en = build_timetable_embed(p_en, rcfg_en)
                for fld in emb_en.fields:
                    self.assertIsNone(cjk_re.search(fld.name), f"CJK leak in field name ({day_q}): {fld.name}")
                    self.assertIsNone(cjk_re.search(fld.value), f"CJK leak in field value ({day_q}): {fld.value}")

            # 6. ElectivePickerView remembers previously chosen electives & strips personal choice from share codes
            tpl_mem = {
                "class_name": "4A",
                "homeroom": "R301",
                "elective_groups": {
                    "Elective 1": [
                        {"subject": "CHEM", "teacher": "T05", "room": "C.LAB1"},
                        {"subject": "CHEM", "teacher": "T12", "room": "C.LAB2"},
                        {"subject": "PHY", "teacher": "T08", "room": "P.LAB"},
                    ],
                    "Elective 2": [
                        {"subject": "ICT", "teacher": "T06", "room": "COMP"},
                        {"subject": "HIST", "teacher": "T07", "room": "R305"},
                    ],
                },
                "grid": {"1": [{"period": 1, "subject": "Elective 1"}, {"period": 2, "subject": "Elective 2"}]},
            }
            self.db.upsert_user("u_mem", class_name="4A", raw_class_template=tpl_mem)
            picker1 = ElectivePickerView(self.db, "u_mem", tpl_mem, self.cooldowns)
            picker1.selected["Elective 1"] = "CHEM#2"
            picker1.selected["Elective 2"] = "HIST"
            await picker1.confirm_btn.callback(_Inter("u_mem"))

            saved_mem = self.db.get_user("u_mem")
            picker2 = ElectivePickerView(self.db, "u_mem", saved_mem["raw_class_template"], self.cooldowns)
            self.assertEqual(picker2.selected["Elective 1"], "CHEM#2")
            self.assertEqual(picker2.selected["Elective 2"], "HIST")
            sels2 = [it for it in picker2.children if isinstance(it, discord.ui.Select)]
            def_ids = [[o.value for o in s.options if o.default] for s in sels2]
            self.assertEqual(def_ids, [["CHEM#2"], ["HIST"]])

            more_mem = MoreMenuView(self.db, self.cooldowns, "u_mem")
            inter_sc = _Inter("u_mem")
            await more_mem._on_create_share(inter_sc)
            share_code = inter_sc.response.sent[-1]["content"]
            redeemed_sc = self.db.redeem_share_code(share_code)
            self.assertNotIn("selected_electives", redeemed_sc["payload"]["template"])

        asyncio.run(_run())

    def test_share_bot_feature_links_trilingual_public_post_and_cooldown(self) -> None:
        import re
        from ui_setup import ShareBotView, build_bot_share_links, build_share_bot_payload

        cjk_re = re.compile(r"[\u4e00-\u9fff]")

        class _CaptureResp:
            def __init__(self) -> None:
                self.edits: list[dict] = []
                self.sent: list[dict] = []

            async def edit_message(self, content: str = "", **kwargs) -> None:
                self.edits.append({"content": content, **kwargs})

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.sent.append({"content": content, **kwargs})

        class _Inter:
            def __init__(self, uid: str, *, guild: object = None, app_id: int = 123456789012345678) -> None:
                self.user = types.SimpleNamespace(id=uid)
                self.guild = guild
                self.client = types.SimpleNamespace(application_id=app_id, user=types.SimpleNamespace(id=app_id))
                self.response = _CaptureResp()

        async def _run() -> None:
            links = build_bot_share_links("123456789012345678")
            self.assertIn("integration_type=1", links["user_install_url"])
            self.assertIn("integration_type=0", links["guild_invite_url"])
            self.assertIn("client_id=123456789012345678", links["universal_url"])

            # 1. Open Share Bot from MoreMenuView inside a guild channel
            self.db.upsert_user("u_share_bot", class_name="4A", language="zh-Hans")
            more_v = MoreMenuView(self.db, self.cooldowns, "u_share_bot")
            inter_open = _Inter("u_share_bot", guild=object())
            await more_v._on_share_bot(inter_open)
            opened = inter_open.response.edits[-1]
            self.assertIn("123456789012345678", opened["content"])
            self.assertNotIn("曆", opened["content"])
            self.assertNotIn("課", opened["content"])
            sv = opened["view"]
            self.assertIsInstance(sv, ShareBotView)
            link_btns = [c for c in sv.children if isinstance(c, discord.ui.Button) and c.style == discord.ButtonStyle.link]
            self.assertEqual(len(link_btns), 2)

            # 2. Post public card to channel + enforce 30s anti-spam cooldown
            inter_pub = _Inter("u_share_bot", guild=object())
            await sv._on_post_public(inter_pub)
            pub_sent = inter_pub.response.sent[-1]
            self.assertFalse(pub_sent["ephemeral"])
            pub_view = pub_sent["view"]
            self.assertTrue(all(c.style == discord.ButtonStyle.link for c in pub_view.children if isinstance(c, discord.ui.Button)))

            inter_pub2 = _Inter("u_share_bot", guild=object())
            await sv._on_post_public(inter_pub2)
            self.assertTrue(inter_pub2.response.sent[-1]["ephemeral"])
            self.assertIn("⏳", inter_pub2.response.sent[-1]["content"])

            # 3. English mode has zero CJK leak in copy text, embed, and buttons
            self.db.update_user_language("u_share_bot", "en")
            en_txt, en_emb, _ = build_share_bot_payload(lang="en", client_id="123456789012345678", public_card=False)
            self.assertIsNone(cjk_re.search(en_txt))
            self.assertIsNone(cjk_re.search(en_emb.title or ""))
            self.assertIsNone(cjk_re.search(en_emb.description or ""))
            self.assertIsNone(cjk_re.search((en_emb.footer.text if en_emb.footer else "") or ""))
            sv_en = ShareBotView(self.db, self.cooldowns, "u_share_bot", client_id="123456789012345678", in_guild=True, from_setup=True)
            for c in sv_en.children:
                if isinstance(c, discord.ui.Button):
                    self.assertIsNone(cjk_re.search(c.label or ""), f"CJK leak in ShareBotView button: {c.label}")

        asyncio.run(_run())

    def test_round2_audit_fixes_stale_tip_weekday_lookup_timetable_only_footer_and_zh_hans(self) -> None:
        import os
        import re
        from datetime import datetime, timedelta, timezone
        from i18n import to_zh_hans
        from schedule_engine import build_user_schedule_payload
        from timetable_parser import resolve_template_with_electives
        from ui_setup import EditLessonDetailModal, build_bot_share_links

        cjk_re = re.compile(r"[\u4e00-\u9fff]")

        class _R:
            async def edit_message(self, **kw) -> None:
                return None

        async def _run() -> None:
            # 1. Editing/deleting PE in EditLessonDetailModal clears stale auto-tip (zero stale PE & zero EN CJK leak!)
            apply_demo_profile(self.db, "u_r2_tip")
            self.db.update_user_language("u_r2_tip", "en")
            u_before = self.db.get_user("u_r2_tip")
            for item in list(u_before["cycle_days"]["3"]):
                if item["subject"] == "PE":
                    mod = EditLessonDetailModal(self.db, self.cooldowns, "u_r2_tip", day_num=3, period_num=item["period"])
                    mod.subject_input._value = "ENG"
                    await mod.on_submit(types.SimpleNamespace(user=types.SimpleNamespace(id="u_r2_tip"), response=_R()))
            p3, rcfg3 = build_user_schedule_payload(self.db, "u_r2_tip", mode="next_school", custom="Day 3")
            self.assertNotIn("PE", p3["tip"])
            self.assertIsNone(cjk_re.search(p3["tip"]), f"Stale CJK leak after edit: {p3['tip']!r}")

            # 2. Querying '週一' / 'Mon' on a rotating Cycle school resolves to nearest upcoming Monday date (NOT Day 1!)
            self.db.upsert_school(
                school_key="r2-cycle-sec",
                name="Example Cycle Secondary",
                short_name="ECS",
                calendar_mode="offline",
                cycle_length=6,
                offline_config={"calendar_mode": "offline", "cycle_length": 6, "anchor_date": "2026-12-07", "anchor_day": 3},
            )
            self.db.upsert_user(
                "u_r2_cyc",
                school_key="r2-cycle-sec",
                class_name="4A",
                cycle_days={str(i): [{"period": 1, "subject": f"S{i}"}] for i in range(1, 7)},
            )
            hkt = timezone(timedelta(hours=8))
            p_mon, _ = build_user_schedule_payload(
                self.db,
                "u_r2_cyc",
                mode="next_school",
                custom="週一",
                now_dt=datetime(2026, 12, 6, 10, 0, tzinfo=hkt),  # Sunday -> next Monday is 2026-12-07 (Day 3!)
            )
            self.assertEqual(p_mon["kind"], "single")
            self.assertEqual(p_mon["info"]["date"], "2026-12-07")
            self.assertEqual(p_mon["info"]["cycle_day"], 3)

            # 3. Timetable-only user (no school bound yet) keeps ◀️ / ▶️ / 🔎 Lookup buttons while hiding Calibrate & Refresh
            self.db.upsert_user("u_r2_ttonly", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}], "3": [{"period": 1, "subject": "MATH"}]})
            p_to, _ = build_user_schedule_payload(self.db, "u_r2_ttonly", mode="next_school")
            self.assertEqual(p_to["calendar_mode"], "timetable_only")
            v_to = PersistentTimetableView(
                db=self.db,
                cooldowns=self.cooldowns,
                owner_id="u_r2_ttonly",
                calendar_mode=p_to["calendar_mode"],
                has_live_ics=p_to["has_live_ics"],
                show_publish=False,
                show_calibrate=False,
            )
            cids_to = {getattr(it, "custom_id", None) for it in v_to.children}
            self.assertIn("hk_tt:quick_lookup", cids_to)
            self.assertIn("hk_tt:next_day", cids_to)
            self.assertNotIn("hk_tt:quick_calibrate", cids_to)

            # 4. Primary Weekly & Odd-Even slot card footers show localized slot label & _extract_card_cursor parses them
            self.db.upsert_school(
                school_key="r2-pri-wk",
                name="Example Primary",
                short_name="EP",
                calendar_mode="weekly",
                cycle_length=5,
                offline_config={"calendar_mode": "weekly", "cycle_length": 5},
            )
            self.db.upsert_user(
                "u_r2_pri",
                school_key="r2-pri-wk",
                class_name="P4A",
                cycle_days={"1": [{"period": 1, "subject": "CHIN"}], "3": [{"period": 1, "subject": "MATH"}]},
                language="en",
            )
            p_wk, rcfg_wk = build_user_schedule_payload(self.db, "u_r2_pri", mode="next_school", custom="Mon")
            emb_wk = build_timetable_embed(p_wk, rcfg_wk)
            self.assertIn("🏷️ Mon", emb_wk.footer.text)
            self.assertNotIn("Day 1", emb_wk.footer.text)
            self.assertEqual(_extract_card_cursor(types.SimpleNamespace(embeds=[emb_wk])), ("cycle", 1))
            oe_msg = types.SimpleNamespace(embeds=[types.SimpleNamespace(footer=types.SimpleNamespace(text="🏷️ Week B (Wed) · 🌐 OK"))])
            self.assertEqual(_extract_card_cursor(oe_msg), ("cycle", 8))

            # 5. Elective resolution strips unrelated other-subject override notes; zh-Hans idioms & BOT_SHARE_URL guard
            tpl_clean = {
                "class_name": "4A",
                "elective_groups": {
                    "Elective 1": [
                        {"subject": "BIO", "teacher": "T01", "room": "B.LAB"},
                        {"subject": "CHEM", "teacher": "T02", "room": "C.LAB"},
                    ]
                },
                "grid": {
                    "1": [
                        {
                            "period": 1,
                            "subject": "Elective 1",
                            "note": "含特例課室覆蓋(CHEM→R302)",
                            "room_override": {"CHEM": "R302"},
                        }
                    ]
                },
            }
            res_bio = resolve_template_with_electives(tpl_clean, {"Elective 1": "BIO"})
            self.assertEqual(res_bio["cycle_days"]["1"][0]["note"], "")

            self.assertEqual(to_zh_hans("介面語言"), "界面语言")
            self.assertEqual(to_zh_hans("允許來自伺服器成員的私人訊息"), "允许来自服务器成员的私信")
            with patch.dict(os.environ, {"BOT_SHARE_URL": "not a valid url"}):
                safe_links = build_bot_share_links("123456789012345678")
                self.assertTrue(safe_links["universal_url"].startswith("https://discord.com/oauth2/authorize"))

        asyncio.run(_run())

    def test_round3_audit_fixes_weekly_snapshot_dir_isolation_footer_i18n_ai_weekday_keys_summer_date_and_view_timeout(self) -> None:
        import json as _json
        import re
        from calendar_parser import validate_calendar_json_with_weekday_crosscheck
        from schedule_engine import build_user_schedule_payload, sync_school_calendar

        cjk_re = re.compile(r"[\u4e00-\u9fff]")
        hkt = timezone(timedelta(hours=8))

        # 1. Calendar snapshot JSON accepts Primary 'weekly' mode without anchor_date / cycle_days
        weekly_json = _json.dumps(
            {
                "school_name": "Example Primary School",
                "academic_year": "2026-2027",
                "calendar_mode": "weekly",
                "holidays": [{"start": "2026-12-21", "end": "2027-01-01", "summary": "Christmas Holiday"}],
                "events": [{"date": "2026-10-16", "weekday": "Fri", "summary": "Sports Day", "tags": ["holiday"]}],
            },
            ensure_ascii=False,
        )
        cal_res = validate_calendar_json_with_weekday_crosscheck(weekly_json)
        self.assertTrue(cal_res["ok"], cal_res.get("error"))
        cal_obj = cal_res["draft"]
        self.assertEqual(cal_obj["calendar_mode"], "weekly")
        self.assertEqual(cal_obj["cycle_length"], 5)
        self.assertEqual(cal_obj["calendar_payload"]["offline_config"]["calendar_mode"], "weekly")

        # 2. Adopted snapshot & private user-created schools stay excluded from public directory counts & searches
        self.db.upsert_school(
            school_key="example-public-sec",
            name="Example Public Secondary",
            short_name="EPS",
            calendar_mode="ics",
            cycle_ics_url="https://example.edu.hk/cal.ics",
            offline_config={"directory_source": "ics_cycle"},
        )
        snap = self.db.create_calendar_snapshot(
            school_name="Example Primary School",
            academic_year="2026-2027",
            calendar_mode="weekly",
            cycle_length=5,
            source_url="https://example.edu.hk/calendar.pdf",
            calendar_payload=cal_obj["calendar_payload"],
            creator_user_id="u_r3_owner",
        )
        adopted_pair = self.db.adopt_calendar_snapshot("u_r3_owner", snap["snapshot_id"])
        self.assertIsNotNone(adopted_pair)
        _, adopted_user = adopted_pair
        adopted_weekly_key = adopted_user["school_key"]
        self.assertTrue(adopted_weekly_key.startswith("snap-"))
        for priv_key in ("fork-r3-1", "offline-r3-1", "weekly-r3-1", "oddeven-r3-1"):
            self.db.upsert_school(
                school_key=priv_key,
                name=f"Example Private {priv_key}",
                short_name="PRV",
                calendar_mode="offline",
                calendar_page_url="https://example.edu.hk/private",
                cycle_length=6,
            )
        dir_counts = self.db.count_directory_schools()
        self.assertEqual(dir_counts["total"], 1)
        dir_rows = self.db.search_directory_schools("Example", limit=20)
        self.assertEqual([r["school_key"] for r in dir_rows], ["example-public-sec"])
        ics_rows = self.db.search_ics_schools("Example", limit=20)
        self.assertEqual([r["school_key"] for r in ics_rows], ["example-public-sec"])

        # 3. Snapshot footer synced_at_local is properly localized in English and Simplified Chinese
        snap_cycle = self.db.create_calendar_snapshot(
            school_name="Example Snapshot College",
            academic_year="2026-2027",
            calendar_mode="snapshot",
            cycle_length=6,
            calendar_payload={"cycle_days": {"2026-12-07": 1}, "event_ranges": [], "offline_config": {}},
            creator_user_id="u_r3_owner",
        )
        adopted_snap_pair = self.db.adopt_calendar_snapshot("u_r3_en", snap_cycle["snapshot_id"])
        self.assertIsNotNone(adopted_snap_pair)
        adopted_snap_key = adopted_snap_pair[1]["school_key"]
        sync_en = sync_school_calendar(self.db, adopted_snap_key, lang="en")
        sync_sc = sync_school_calendar(self.db, adopted_snap_key, lang="zh-Hans")
        self.assertTrue(sync_en["synced_at_local"].startswith("Calendar Snapshot "))
        self.assertIsNone(cjk_re.search(sync_en["synced_at_local"]))
        self.assertTrue(sync_sc["synced_at_local"].startswith("校历快照 "))
        self.assertNotIn("曆", sync_sc["synced_at_local"])

        self.db.upsert_user(
            "u_r3_en",
            school_key=adopted_snap_key,
            class_name="4A",
            cycle_days={"1": [{"period": 1, "subject": "ENG"}]},
            language="en",
        )
        p_snap_en, rcfg_en = build_user_schedule_payload(
            self.db,
            "u_r3_en",
            mode="next_school",
            custom="2026-12-07",
            now_dt=datetime(2026, 12, 7, 8, 0, tzinfo=hkt),
        )
        emb_snap_en = build_timetable_embed(p_snap_en, rcfg_en)
        self.assertIn("Calendar Snapshot", emb_snap_en.footer.text)
        self.assertIsNone(cjk_re.search(emb_snap_en.footer.text))

        # 4. parse_ai_json_timetable accepts Primary weekday & Odd/Even Week A/B keys
        pri_ai_json = _json.dumps(
            {
                "class_name": "P4A",
                "cycle_length": 5,
                "cycle_days": {
                    "Mon": [{"period": 1, "subject": "CHIN"}],
                    "週二": [{"period": 1, "subject": "ENG"}],
                    "星期三": [{"period": 1, "subject": "MATH"}],
                    "Thursday": [{"period": 1, "subject": "GS"}],
                    "周五": [{"period": 1, "subject": "PE"}],
                },
            },
            ensure_ascii=False,
        )
        parsed_pri = parse_ai_json_timetable(pri_ai_json)
        self.assertTrue(parsed_pri["ok"], parsed_pri.get("error"))
        self.assertEqual(sorted(parsed_pri["template"]["grid"].keys()), ["1", "2", "3", "4", "5"])
        self.assertEqual(parsed_pri["template"]["grid"]["5"][0]["subject"], "PE")

        oe_ai_json = _json.dumps(
            {
                "class_name": "4A",
                "cycle_length": 10,
                "cycle_days": {
                    "Week A Mon": [{"period": 1, "subject": "CHIN"}],
                    "單週週五": [{"period": 1, "subject": "ENG"}],
                    "B3": [{"period": 1, "subject": "MATH"}],
                    "Week B (Fri)": [{"period": 1, "subject": "BIO"}],
                },
            },
            ensure_ascii=False,
        )
        parsed_oe = parse_ai_json_timetable(oe_ai_json)
        self.assertTrue(parsed_oe["ok"], parsed_oe.get("error"))
        self.assertEqual(parsed_oe["template"]["grid"]["1"][0]["subject"], "CHIN")
        self.assertEqual(parsed_oe["template"]["grid"]["5"][0]["subject"], "ENG")
        self.assertEqual(parsed_oe["template"]["grid"]["8"][0]["subject"], "MATH")
        self.assertEqual(parsed_oe["template"]["grid"]["10"][0]["subject"], "BIO")
        self.assertFalse(parse_ai_json_timetable('{"cycle_days":{"15":[{"period":1,"subject":"ENG"}]}}')["ok"])
        self.assertFalse(parse_ai_json_timetable('{"cycle_days":{"SunFoo":[{"period":1,"subject":"ENG"}]}}')["ok"])

        # 5. Summer MM-DD year inference maps July/Aug queries for '09-01' to upcoming September
        self.db.upsert_user(
            "u_r3_summer",
            school_key=adopted_weekly_key,
            class_name="P4A",
            cycle_days={"1": [{"period": 1, "subject": "CHIN"}], "3": [{"period": 1, "subject": "MATH"}]},
        )
        p_aug_sep, _ = build_user_schedule_payload(
            self.db,
            "u_r3_summer",
            mode="next_school",
            custom="09-01",
            now_dt=datetime(2027, 8, 25, 10, 0, tzinfo=hkt),
        )
        self.assertEqual(p_aug_sep["info"]["date"], "2027-09-01")
        p_aug_jan, _ = build_user_schedule_payload(
            self.db,
            "u_r3_summer",
            mode="next_school",
            custom="01-05",
            now_dt=datetime(2027, 8, 25, 10, 0, tzinfo=hkt),
        )
        self.assertEqual(p_aug_jan["info"]["date"], "2028-01-05")
        p_mar_sep, _ = build_user_schedule_payload(
            self.db,
            "u_r3_summer",
            mode="next_school",
            custom="09-01",
            now_dt=datetime(2027, 3, 15, 10, 0, tzinfo=hkt),
        )
        self.assertEqual(p_mar_sep["info"]["date"], "2026-09-01")

        # 6. PersistentTimetableView supports global timeout=None while per-message views use bounded timeout=900
        async def _check_views() -> None:
            v_global = PersistentTimetableView(db=self.db, cooldowns=self.cooldowns)
            self.assertIsNone(v_global.timeout)
            self.assertTrue(v_global.is_persistent())

            v_msg = PersistentTimetableView(db=self.db, cooldowns=self.cooldowns, owner_id="u_r3_summer", timeout=900)
            self.assertEqual(v_msg.timeout, 900)

            edits: list[dict] = []

            class _StepInter:
                user = types.SimpleNamespace(id="u_r3_summer")
                guild = None
                message = types.SimpleNamespace(
                    embeds=[types.SimpleNamespace(footer=types.SimpleNamespace(text="📅 2027-09-01 · 🌐 OK"))],
                    flags=types.SimpleNamespace(ephemeral=False),
                    interaction_metadata=types.SimpleNamespace(user=types.SimpleNamespace(id="u_r3_summer")),
                )

                class response:
                    @staticmethod
                    async def defer(**kwargs) -> None:
                        return None

                @staticmethod
                async def edit_original_response(**kwargs) -> None:
                    edits.append(kwargs)

            await v_msg.next_day_btn.callback(_StepInter())
            self.assertEqual(len(edits), 1)
            self.assertEqual(edits[0]["view"].timeout, 900)

        asyncio.run(_check_views())

    def test_round4_audit_fixes_snapshot_cow_pruning_elective_tips_compressed_extra_and_i18n_errors(self) -> None:
        import json as _json
        import re
        from calendar_parser import validate_calendar_json_with_weekday_crosscheck
        from schedule_engine import build_user_schedule_payload, sync_school_calendar
        from ssrf_guard import FetchBlockedError
        from ui_setup import EditOfflineEventsModal, apply_template_to_user

        cjk_re = re.compile(r"[\u4e00-\u9fff]")
        hkt = timezone(timedelta(hours=8))

        class _R4Resp:
            def __init__(self) -> None:
                self.edits: list[dict] = []
                self.sent: list[dict] = []

            async def edit_message(self, content: str = "", **kwargs) -> None:
                self.edits.append({"content": content, **kwargs})

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.sent.append({"content": content, **kwargs})

        class _R4Inter:
            def __init__(self, uid: str) -> None:
                self.user = types.SimpleNamespace(id=uid)
                self.guild = None
                self.response = _R4Resp()

        async def _run() -> None:
            # 1. Weekly snapshot preserves footer, forces CoW fork on edit, prunes deleted snapshot holidays, and protects demo
            wk_json = _json.dumps(
                {
                    "school_name": "Example Primary School",
                    "academic_year": "2026-2027",
                    "calendar_mode": "weekly",
                    "holidays": [{"start": "2026-12-21", "end": "2026-12-24", "label": "School Winter Break"}],
                    "special_events": [{"start": "2026-10-16", "end": "2026-10-16", "label": "School Open Day"}],
                },
                ensure_ascii=False,
            )
            cal_res = validate_calendar_json_with_weekday_crosscheck(wk_json)
            self.assertTrue(cal_res["ok"], cal_res.get("error"))
            draft = cal_res["draft"]
            snap = self.db.create_calendar_snapshot(
                school_name=draft["school_name"],
                academic_year="2026-2027",
                calendar_mode=draft["calendar_mode"],
                cycle_length=draft["cycle_length"],
                calendar_payload=draft["calendar_payload"],
                creator_user_id="u_r4_a",
            )
            self.assertEqual(snap["academic_year"], "2026-27")
            self.assertEqual(len(self.db.search_calendar_snapshots("Example Primary", academic_year="2026-2027")), 1)
            self.assertEqual(len(self.db.search_calendar_snapshots("Example Primary", academic_year="2026/27")), 1)

            adopted_a = self.db.adopt_calendar_snapshot("u_r4_a", snap["snapshot_id"])
            assert adopted_a is not None
            snap_skey = adopted_a[1]["school_key"]
            self.assertTrue(self.db.is_school_shared_or_directory(snap_skey, exclude_user_id="u_r4_a"))
            sync_wk_en = sync_school_calendar(self.db, snap_skey, lang="en")
            self.assertTrue(sync_wk_en["synced_at_local"].startswith("Calendar Snapshot CAL-"))

            self.db.upsert_user(
                "u_r4_a",
                school_key=snap_skey,
                class_name="P4A",
                cycle_days={"1": [{"period": 1, "subject": "CHIN"}], "5": [{"period": 1, "subject": "PE"}]},
            )
            # Clear the holiday via EditOfflineEventsModal -> forks to fork-* and removes stale holiday cache_event
            ev_modal = EditOfflineEventsModal(self.db, self.cooldowns, "u_r4_a")
            ev_modal.holidays_input._value = ""
            ev_modal.exams_input._value = ""
            ev_modal.compressed_input._value = ""
            await ev_modal.on_submit(_R4Inter("u_r4_a"))
            u_a_after = self.db.get_user("u_r4_a")
            self.assertTrue(u_a_after["school_key"].startswith("fork-"))
            # Another user adopting the same snapshot does not affect u_r4_a's fork
            self.db.adopt_calendar_snapshot("u_r4_b", snap["snapshot_id"])
            p_dec21, _ = build_user_schedule_payload(
                self.db,
                "u_r4_a",
                mode="next_school",
                custom="2026-12-21",
                now_dt=datetime(2026, 12, 21, 8, 0, tzinfo=hkt),
            )
            self.assertFalse(p_dec21["info"]["is_holiday"])
            self.assertEqual(p_dec21["info"]["cycle_day"], 1)
            # Non-holiday special event survives pruning
            p_oct16, _ = build_user_schedule_payload(
                self.db,
                "u_r4_a",
                mode="next_school",
                custom="2026-10-16",
                now_dt=datetime(2026, 10, 16, 8, 0, tzinfo=hkt),
            )
            self.assertTrue(any("Open Day" in ev for ev in p_oct16["info"]["events"]))

            apply_demo_profile(self.db, "u_r4_demo")
            self.assertTrue(self.db.is_school_shared_or_directory("demo-example-school", exclude_user_id="u_r4_demo"))

            # 2. ElectivePickerView preserves user-authored custom day_tips while refreshing auto-tips
            tpl_e = {
                "class_name": "4A",
                "elective_groups": {
                    "Elective 1": [
                        {"subject": "CHEM", "teacher": "T01", "room": "C.LAB"},
                        {"subject": "BIO", "teacher": "T02", "room": "B.LAB"},
                    ]
                },
                "grid": {
                    "1": [{"period": 1, "subject": "Elective 1"}],
                    "2": [{"period": 1, "subject": "MATH"}],
                },
            }
            apply_template_to_user(self.db, "u_r4_elec", tpl_e)
            u_el = self.db.get_user("u_r4_elec")
            custom_tips = dict(u_el["day_tips"])
            custom_tips["2"] = "記得帶計算機與作文簿！"
            self.db.upsert_user("u_r4_elec", day_tips=custom_tips)
            ep_v = ElectivePickerView(self.db, "u_r4_elec", tpl_e, self.cooldowns)
            ep_v.selected["Elective 1"] = "BIO"
            await ep_v.confirm_btn.callback(_R4Inter("u_r4_elec"))
            u_el_after = self.db.get_user("u_r4_elec")
            self.assertEqual(u_el_after["day_tips"]["2"], "記得帶計算機與作文簿！")
            self.assertIn("B.LAB", u_el_after["day_tips"]["1"])

            # 3. Compressed timetable renders extra periods outside compressed.sections (never drops P8)
            self.db.upsert_school(
                school_key="r4-cmp-sch",
                name="Example Compressed College",
                short_name="ECC",
                calendar_mode="offline",
                cycle_length=6,
                offline_config={
                    "cycle_length": 6,
                    "anchor_date": "2026-12-07",
                    "anchor_day": 1,
                    "compressed": [{"start": "2026-12-07", "end": "2026-12-07", "label": "Compressed Day"}],
                },
            )
            self.db.upsert_user(
                "u_r4_cmp",
                school_key="r4-cmp-sch",
                class_name="4A",
                cycle_days={
                    "1": [
                        {"period": 1, "subject": "ENG", "room": "R301"},
                        {"period": 8, "subject": "M2", "room": "R405"},
                    ]
                },
                language="en",
            )
            p_cmp, rcfg_cmp = build_user_schedule_payload(
                self.db,
                "u_r4_cmp",
                mode="next_school",
                custom="2026-12-07",
                now_dt=datetime(2026, 12, 7, 8, 0, tzinfo=hkt),
            )
            emb_cmp = build_timetable_embed(p_cmp, rcfg_cmp)
            all_field_txt = "\n".join(f"{f.name}\n{f.value}" for f in emb_cmp.fields)
            self.assertIn("ENG", all_field_txt)
            self.assertIn("M2", all_field_txt)
            self.assertIn("Other Periods", all_field_txt)

            # 4. parse_ai_json_timetable normalizes day_tips keys & backup JSON computes cycle_length from max slot
            ai_tips_json = _json.dumps(
                {
                    "class_name": "4A",
                    "cycle_days": {
                        "Mon": [{"period": 1, "subject": "ENG"}],
                        "Week B (Wed)": [{"period": 1, "subject": "VA"}],
                    },
                    "day_tips": {
                        "Mon": "記得帶課本",
                        "Week B (Wed)": "記得帶畫具",
                    },
                },
                ensure_ascii=False,
            )
            parsed_tips = parse_ai_json_timetable(ai_tips_json)
            self.assertTrue(parsed_tips["ok"], parsed_tips.get("error"))
            self.assertEqual(parsed_tips["template"]["day_tips"], {"1": "記得帶課本", "8": "記得帶畫具"})

            sparse_user = {
                "class_name": "4A",
                "cycle_days": {"1": [{"period": 1, "subject": "ENG"}], "6": [{"period": 1, "subject": "MATH"}]},
                "raw_class_template": {"cycle_length": 6},
            }
            bk_obj = _json.loads(build_user_backup_json(sparse_user))
            self.assertEqual(bk_obj["cycle_length"], 6)

            # 5. sync_school_calendar localizes Traditional fetcher errors for en & zh-Hans
            self.db.upsert_school(
                school_key="r4-err-ics",
                name="Example Error College",
                short_name="EEC",
                calendar_mode="ics",
                cycle_ics_url="https://example.edu.hk/cal.ics",
                cycle_length=6,
            )
            cf_err = FetchBlockedError(
                "cloudflare",
                "該學校官網啟用了 Cloudflare 防爬蟲盾（HTTP 403/503），建議直接使用離線循環周推算。",
            )
            with patch("schedule_engine.safe_fetch_text", side_effect=cf_err):
                res_en = sync_school_calendar(self.db, "r4-err-ics", force=True, lang="en")
                res_sc = sync_school_calendar(self.db, "r4-err-ics", force=True, lang="zh-Hans")
            self.assertFalse(res_en["live_ok"])
            self.assertIsNone(cjk_re.search(res_en["last_error"]))
            self.assertIn("Cloudflare", res_en["last_error"])
            self.assertNotIn("網", res_sc["last_error"])
            self.assertNotIn("啟", res_sc["last_error"])

        asyncio.run(_run())

    def test_round5_network_ics_db_and_holidays_fixes(self) -> None:
        import http.client
        from datetime import date
        from pathlib import Path
        from hk_holidays import lookup_subject_meta
        from i18n import to_zh_hans
        from ics_utils import (
            _classify_event_tags,
            _extract_candidate_ics_urls,
            _extract_cycle_days_from_events,
            _parse_ics_date_value,
            parse_ics_events,
        )
        from ssrf_guard import FetchBlockedError, safe_fetch_text, validate_public_https_url

        # #10a: Percent-encode non-ASCII and spaces in URLs
        norm_url = validate_public_https_url("https://example.edu.hk/行事曆 2026.ics", resolve_dns=False)
        self.assertNotIn(" ", norm_url)
        self.assertIn("%20", norm_url)
        self.assertTrue(norm_url.isascii())

        # #30: RemoteDisconnected wrapped as FetchBlockedError("network_error")
        with patch("ssrf_guard._resolve_and_verify_public_ips", return_value=[(2, "93.184.216.34")]):
            with patch("urllib.request.OpenerDirector.open", side_effect=http.client.RemoteDisconnected("closed")):
                with self.assertRaises(FetchBlockedError) as ctx:
                    safe_fetch_text("https://example.edu.hk/cal.ics")
        self.assertEqual(ctx.exception.reason_code, "network_error")

        # #13: Malformed calendar dates never crash; T240000 rolls over safely
        self.assertIsNone(_parse_ics_date_value("DTSTART;VALUE=DATE", "20260230")[0])
        self.assertEqual(_parse_ics_date_value("DTSTART", "20260901T240000")[0], date(2026, 9, 2))

        # #14: TZID=Etc/UTC converts UTC->HKT; multi-day range summaries ignored
        self.assertEqual(_parse_ics_date_value("DTSTART;TZID=Etc/UTC", "20260901T160000")[0], date(2026, 9, 2))
        cycle_map = _extract_cycle_days_from_events(
            [
                {"start": "2026-09-02", "end": "2026-09-02", "summary": "Day 1 - Day 6"},
                {"start": "2026-09-03", "end": "2026-09-05", "summary": "Day 2"},
                {"start": "2026-09-07", "end": "2026-09-07", "summary": "Day 3"},
            ]
        )
        self.assertEqual(cycle_map, {"2026-09-07": 3})

        # #33: Exclude mailto: emails while keeping explicit googleCalendarId
        html_doc = (
            '<a href="mailto:school@gmail.com">Contact</a>'
            '<script>var googleCalendarId = "calfeed123@gmail.com";</script>'
        )
        cands = _extract_candidate_ics_urls("https://example.edu.hk/cal", html_doc)
        self.assertFalse(any("school%40gmail.com" in u for u in cands))
        self.assertTrue(any("calfeed123%40gmail.com" in u for u in cands))

        # #37: Nested VALARM SUMMARY does not overwrite VEVENT SUMMARY
        ics_valarm = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART;VALUE=DATE:20260908\r\n"
            "DTEND;VALUE=DATE:20260909\r\n"
            "SUMMARY:Day 4\r\n"
            "BEGIN:VALARM\r\n"
            "ACTION:DISPLAY\r\n"
            "SUMMARY:Alarm Reminder\r\n"
            "END:VALARM\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        parsed_ev = parse_ics_events(ics_valarm)
        self.assertEqual(len(parsed_ev), 1)
        self.assertEqual(parsed_ev[0]["summary"], "Day 4")

        # #39: Tight holiday & exam keyword classification
        tags_party = _classify_event_tags("Christmas Party (Compressed Timetable)")
        self.assertIn("compressed", tags_party)
        self.assertNotIn("holiday", tags_party)
        self.assertNotIn("exam", _classify_event_tags("Timetable Example Notice"))
        self.assertIn("holiday", _classify_event_tags("Christmas Holiday"))
        self.assertIn("exam", _classify_event_tags("First Term Exam"))

        # #12c: Improved Simplified Chinese phrase dictionary
        self.assertEqual(
            to_zh_hans("瀏覽器儲存格陣列連接埠逾時重新導向位址回傳"),
            "浏览器单元格数组端口超时重定向地址返回",
        )

        # #36: HK subject metadata order (CES before ECON) + literature/LWL
        self.assertIn("Citizenship", lookup_subject_meta("公民、經濟與社會", lang="en")["name"])
        self.assertEqual(lookup_subject_meta("中國文學", lang="en")["name"], "Chinese Lit.")
        self.assertEqual(lookup_subject_meta("英國文學", lang="en")["name"], "Eng. Lit.")
        self.assertEqual(lookup_subject_meta("全方位學習", lang="en")["name"], "Life-wide Learning")

        # #1, #19, #26, #27b, #35: DB isolation, unbind, source URL, microsecond backups, community snapshot protection
        self.db.upsert_school(
            school_key="user-private-ics",
            name="Private Submitted School",
            short_name="PSS",
            calendar_mode="ics",
            cycle_ics_url="https://example.edu.hk/p.ics",
            offline_config={"user_submitted_ics": True},
        )
        self.db.upsert_school(
            school_key="demo-example-school",
            name="Example Secondary School",
            short_name="ESS",
            calendar_mode="offline",
        )
        self.assertEqual(self.db.search_directory_schools("Private Submitted"), [])
        self.assertEqual(self.db.search_directory_schools("Example Secondary"), [])
        self.assertEqual(self.db.count_ics_schools(), 0)

        self.db.upsert_user("u_unbind", school_key="user-private-ics", class_name="4A")
        self.assertEqual(self.db.get_user("u_unbind")["school_key"], "user-private-ics")
        self.db.upsert_user("u_unbind", school_key="")
        self.assertIsNone(self.db.get_user("u_unbind")["school_key"])

        self.assertEqual(
            self.db.normalize_source_url("www.example.edu.hk/cal/")[0],
            "https://www.example.edu.hk/cal",
        )

        bk_dir = Path(self.tmpdir.name) / "bk_collision"
        b1 = self.db.backup_to(bk_dir)
        b2 = self.db.backup_to(bk_dir)
        self.assertNotEqual(b1, b2)
        self.assertTrue(b1.exists() and b2.exists())

        snap = self.db.create_calendar_snapshot(
            school_name="Shared Community College",
            academic_year="2026-27",
            calendar_payload={"cycle_days": {"2026-09-02": 1}, "event_ranges": []},
            creator_user_id="u_creator",
        )
        self.db.adopt_calendar_snapshot("u_creator", snap["snapshot_id"])
        self.db.adopt_calendar_snapshot("u_peer", snap["snapshot_id"])
        self.db.delete_user_data("u_creator")
        kept = self.db.get_calendar_snapshot(snap["snapshot_id"])
        self.assertIsNotNone(kept)
        self.assertEqual(kept["creator_user_id"], "")

        # #5a: PRIVACY.md matches 180-day share code TTL
        privacy_txt = (Path(__file__).resolve().parent.parent / "PRIVACY.md").read_text(encoding="utf-8")
        self.assertIn("180", privacy_txt)

    def test_round5_schedule_engine_and_calendar_parser_fixes(self) -> None:
        import json
        from datetime import date
        from calendar_parser import validate_calendar_json_with_weekday_crosscheck
        from hk_holidays import get_default_bell_schedule
        from schedule_engine import (
            build_user_schedule_payload,
            compute_live_lesson_status,
            compute_odd_even_day,
            find_next_school_day,
            get_day_info,
            parse_date_ranges_text,
            sync_school_calendar,
        )
        from ssrf_guard import FetchBlockedError

        hkt = timezone(timedelta(hours=8))

        # #7: Calibrated .ics and snapshot schools honor HK public holidays
        self.db.upsert_school(
            school_key="cal-hk-hol",
            name="Example Cal School",
            short_name="ECS",
            calendar_mode="ics",
            cycle_ics_url="https://example.edu.hk/cal.ics",
            cycle_length=6,
        )
        self.db.upsert_user(
            "u_cal_hol",
            school_key="cal-hk-hol",
            class_name="4A",
            cycle_days={"1": [{"period": 1, "subject": "ENG"}]},
        )
        self.db.update_user_calibration("u_cal_hol", {"anchor_date": "2026-12-24", "anchor_day": 1, "cycle_length": 6})
        # Exercise calibrated fallback without relying on DNS or an external server.
        with patch("schedule_engine.safe_fetch_text", side_effect=FetchBlockedError("timeout", "timeout")):
            p_xmas, _ = build_user_schedule_payload(
                self.db,
                "u_cal_hol",
                mode="next_school",
                custom="2026-12-25",
                now_dt=datetime(2026, 12, 24, 9, 0, tzinfo=hkt),
            )
        self.assertIsNone(p_xmas["info"]["cycle_day"])
        self.assertTrue(p_xmas["info"]["is_holiday"])

        # #8: Uncalibrated .ics clears cycle_day on holiday/exam; sync saves cycle_days if events_url fails
        self.db.upsert_school(
            school_key="ics-partial",
            name="Partial ICS School",
            short_name="PIS",
            calendar_mode="ics",
            cycle_ics_url="https://example.edu.hk/cycle.ics",
            events_ics_url="https://example.edu.hk/events.ics",
            cycle_length=6,
        )
        ics_ok = (
            "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\n"
            "DTSTART;VALUE=DATE:20261207\r\nDTEND;VALUE=DATE:20261208\r\nSUMMARY:Day 2\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )

        def _fake_fetch(url: str, **kwargs):
            if "events" in url:
                raise FetchBlockedError("network_error", "timeout")
            return types.SimpleNamespace(body=ics_ok)

        with patch("schedule_engine.safe_fetch_text", side_effect=_fake_fetch):
            sync_res = sync_school_calendar(self.db, "ics-partial", force=True)
        self.assertTrue(sync_res["live_ok"])
        self.assertEqual(sync_res["cycle_days_count"], 1)
        sch_after = self.db.get_school("ics-partial")
        self.assertEqual(sch_after["cache_cycle_days"].get("2026-12-07"), 2)

        # #8 holiday/exam overrides cycle_day in uncalibrated .ics
        cfg_hol_override = {
            "school": {"calendar_mode": "ics", "cycle_length": 6, "offline_config": {}},
            "cycle_days": {"2": [{"period": 1, "subject": "ENG"}]},
            "bell_schedule": get_default_bell_schedule("hk_7p"),
        }
        cal_hol_override = {
            "cycle_days": {"2026-12-07": 2},
            "event_ranges": [{"start": "2026-12-07", "end": "2026-12-07", "summary": "First Term Exam", "tags": ["exam"]}],
        }
        info_ex = get_day_info(cfg_hol_override, date(2026, 12, 7), cal_hol_override)
        self.assertIsNone(info_ex["cycle_day"])
        self.assertTrue(info_ex["is_exam"])

        # #16: Expanded queries (week:YYYY-MM-DD, Week B (Wed), 單週 週一, Cycle Day 3, 第3日, Day III, Day B)
        self.db.upsert_school(
            school_key="oe-query-sch",
            name="Example OE School",
            short_name="EOS",
            calendar_mode="odd_even",
            cycle_length=10,
            offline_config={"anchor_date": "2026-12-06", "anchor_week": "A", "use_hk_holidays": True},
        )
        self.db.upsert_user(
            "u_oe_q",
            school_key="oe-query-sch",
            class_name="4A",
            cycle_days={str(i): [{"period": 1, "subject": f"S{i}"}] for i in range(1, 11)},
        )
        now_mon = datetime(2026, 12, 7, 9, 0, tzinfo=hkt)
        p_wk, _ = build_user_schedule_payload(self.db, "u_oe_q", mode="next_school", custom="week:2026-12-14", now_dt=now_mon)
        self.assertEqual(p_wk["kind"], "week")
        self.assertEqual(p_wk["start_date"], "2026-12-14")
        self.assertEqual(p_wk["today_iso"], "2026-12-07")

        for q_txt, exp_day in (
            ("Week B (Wed)", 8),
            ("單週 週一", 1),
            ("Cycle Day 3", 3),
            ("第3日", 3),
            ("Day III", 3),
            ("Day B", 2),
        ):
            pq, _ = build_user_schedule_payload(self.db, "u_oe_q", mode="next_school", custom=q_txt, now_dt=now_mon)
            self.assertEqual(pq["kind"], "cycle", f"Query failed: {q_txt} -> {pq}")
            self.assertEqual(pq["cycle_day"], exp_day, f"Query wrong day: {q_txt}")

        # #29: Weekend anchor_date (Sunday 2026-12-06) aligns FORWARD to Monday 2026-12-07 = Week A (slot 1)
        slot_mon, _, _ = compute_odd_even_day(
            date(2026, 12, 7),
            {"anchor_date": "2026-12-06", "anchor_week": "A"},
        )
        self.assertEqual(slot_mon, 1)

        # #20: Non-zero-padded dates in offline_config never crash
        slot_np, _, _ = compute_odd_even_day(date(2026, 9, 2), {"anchor_date": "2026-9-1", "anchor_week": "A"})
        self.assertEqual(slot_np, 3)

        # #31: Full-width Chinese punctuation splits date ranges cleanly
        ranges_zh = parse_date_ranges_text("2026-12-21 聖誕，2026-12-22 假期；2026-12-23 活動", strict=True)
        self.assertEqual(len(ranges_zh), 3)

        # #32b & #10b: calendar_parser accepts "Day 1"/"D2" and redirects pasted Timetable JSON
        cal_json_str = json.dumps(
            {
                "school_name": "Example Secondary",
                "academic_year": "2026-27",
                "calendar_mode": "offline",
                "cycle_length": 6,
                "anchor_date": "2026-09-02",
                "anchor_day": "D2",
                "cycle_days": {"2026-09-02": "Day 2"},
                "weekday_checks": [{"date": "2026-09-02", "weekday": "Wed"}],
            }
        )
        cal_ok = validate_calendar_json_with_weekday_crosscheck(cal_json_str)
        self.assertTrue(cal_ok["ok"], cal_ok.get("error"))
        self.assertEqual(cal_ok["draft"]["calendar_payload"]["cycle_days"]["2026-09-02"], 2)

        wrong_tt = validate_calendar_json_with_weekday_crosscheck('{"class_name":"4A","grid":{"1":[{"period":1,"subject":"ENG"}]}}')
        self.assertFalse(wrong_tt["ok"])
        self.assertIn("貼課表 JSON", wrong_tt["error"])

        # #42b & #43c: zh-Hans deduplication in live status & string dismissal_hm safety
        live_sc = compute_live_lesson_status(
            [{"period": 1, "time": "08:30-09:15", "subject": "視覺藝術", "room": "ART"}],
            "2026-12-07",
            datetime(2026, 12, 7, 8, 45, tzinfo=hkt),
            lang="zh-Hans",
        )
        self.assertIsNotNone(live_sc)
        self.assertIn("视觉艺术", live_sc["banner"])
        self.assertNotIn("視覺藝術", live_sc["banner"])
        self.assertEqual(live_sc["banner"].count("视觉艺术"), 1)

        cfg_str_hm = {
            "school": {"calendar_mode": "weekly", "cycle_length": 5, "offline_config": {"use_hk_holidays": True}},
            "cycle_days": {"1": [{"period": 1, "subject": "ENG"}]},
            "bell_schedule": {"regular": {"dismissal_hm": ["15", "35"], "periods": {"1": "08:30-09:15"}}},
        }
        nxt_res = find_next_school_day(cfg_str_hm, datetime(2026, 12, 7, 16, 0, tzinfo=hkt), {"cycle_days": {}, "event_ranges": []})
        self.assertEqual(nxt_res["info"]["date"], "2026-12-08")

    def test_round5_timetable_parser_fixes(self) -> None:
        from timetable_parser import (
            _normalize_group_key,
            _parse_elective_legend_table,
            _parse_lesson_cell,
            format_bell_periods_text,
            parse_ai_json_timetable,
            parse_bell_periods_text,
            parse_period_and_time,
            parse_timetable_tables,
        )

        # #41: Simplified elective group keys; E1 English / E101 not swallowed as empty elective slots
        self.assertEqual(_normalize_group_key("选修组1"), "elective1")
        e1_eng = _parse_lesson_cell("E1 English\nT02\nR301", elective_group_keys={"elective1"})
        self.assertIsNotNone(e1_eng)
        self.assertEqual(e1_eng["teacher"], "T02")
        self.assertEqual(e1_eng["room"], "R301")
        self.assertNotEqual(e1_eng["subject"], "Elective 1")
        e101 = _parse_lesson_cell("E101\nT02\nR301", elective_group_keys=set())
        self.assertEqual(e101["subject"], "E101")

        # #15 & #43a: Period cap 16, trailing break note never misread as Period 10, gapped bells round-trip
        self.assertEqual(parse_period_and_time("P14 16:00-16:40"), (14, "16:00-16:40"))
        bells_note = parse_bell_periods_text("08:30-09:15 (10 min break)\n09:25-10:10")
        self.assertEqual(bells_note, {"1": "08:30-09:15", "2": "09:25-10:10"})
        gapped_txt = format_bell_periods_text({"1": "08:30-09:15", "3": "10:00-10:45"})
        self.assertEqual(gapped_txt, "P1 08:30-09:15\nP3 10:00-10:45")
        self.assertEqual(parse_bell_periods_text(gapped_txt), {"1": "08:30-09:15", "3": "10:00-10:45"})

        # #2: Multi-word English subjects + Chinese teachers & special rooms
        va_cell = _parse_lesson_cell("Visual Arts\nMs Wong\nArt Room", elective_group_keys=set())
        self.assertEqual((va_cell["subject"], va_cell["teacher"], va_cell["room"]), ("VA", "Ms Wong", "Art Room"))
        chis_cell = _parse_lesson_cell("Chinese History Mr Chan R301", elective_group_keys=set())
        self.assertEqual((chis_cell["subject"], chis_cell["teacher"], chis_cell["room"]), ("CHIS", "Mr Chan", "R301"))
        zh_cell = _parse_lesson_cell("中文 陳老師 操場", elective_group_keys=set())
        self.assertEqual((zh_cell["subject"], zh_cell["teacher"], zh_cell["room"]), ("中文", "陳老師", "操場"))

        # #25: Compact elective legend with spaces around slash parses room cleanly
        legend = _parse_elective_legend_table([["Elective 1: CHEM (T05 / C.LAB), PHY (T08 / P.LAB)"]])
        self.assertEqual(
            legend["Elective 1"],
            [
                {"subject": "CHEM", "teacher": "T05", "room": "C.LAB"},
                {"subject": "PHY", "teacher": "T08", "room": "P.LAB"},
            ],
        )

        # #6 & #32a: Blank-period RECESS row never deletes Period 2; duplicate periods deduplicated
        tbl_recess = [
            ["Period", "Day 1", "Day 2", "Day 3"],
            ["1\n08:30-09:15", "ENG\nT01\nR301", "MATH\nT02\nR301", "CHIN\nT03\nR301"],
            ["2\n09:15-10:00", "SCI\nT04\nR301", "PE\nT05\nGYM", "VA\nT06\nART"],
            ["", "RECESS", "RECESS", "RECESS"],
            ["2\n09:15-10:00", "DUP\nT99\nR999", "DUP\nT99\nR999", "DUP\nT99\nR999"],
            ["3\n10:15-11:00", "ICT\nT07\nCOMP1", "HIST\nT08\nR301", "GEOG\nT09\nR301"],
        ]
        res_tbl = parse_timetable_tables([tbl_recess])
        self.assertTrue(res_tbl["ok"], res_tbl.get("error"))
        day1_periods = [x["period"] for x in res_tbl["template"]["grid"]["1"]]
        self.assertEqual(day1_periods, [1, 2, 3])
        self.assertEqual(res_tbl["template"]["grid"]["1"][1]["subject"], "SCI")

        # #32a & #10b in parse_ai_json_timetable
        dup_json = parse_ai_json_timetable(
            '{"cycle_days":{"1":[{"period":1,"subject":"ENG"},{"period":1,"subject":"MATH"}]}}'
        )
        self.assertTrue(dup_json["ok"])
        self.assertEqual(len(dup_json["template"]["grid"]["1"]), 1)

        cal_paste = parse_ai_json_timetable(
            '{"school_name":"Example School","academic_year":"2026-27","holidays":[{"start":"2026-12-25","end":"2026-12-25","label":"Christmas"}]}'
        )
        self.assertFalse(cal_paste["ok"])
        self.assertIn("貼校曆 JSON", cal_paste["error"])

    def test_round5_ui_embeds_setup_and_bot_fixes(self) -> None:
        import json
        from datetime import date
        from bot import _extract_card_cursor, _resolve_interaction_lang
        from hk_holidays import get_default_bell_schedule
        from schedule_engine import build_user_schedule_payload
        from ui_embeds import _enforce_embed_budget, _format_lesson_row
        from ui_setup import (
            CalibrationModal,
            DmPushSettingsView,
            ElectivePickerView,
            MoreMenuView,
            OfflineCalendarModal,
            SetupDashboardView,
            UploadCalendarJsonModal,
            WebsiteIcsModal,
            apply_template_to_user,
        )
        from ui_setup_common import handle_ui_error
        from ui_setup_editors import AddLessonModal, EditLessonDetailModal, EditTimetableView
        from ui_setup_library import SnapshotPreviewConfirmView

        hkt = timezone(timedelta(hours=8))

        class _MockResp:
            def __init__(self) -> None:
                self.sent: list[dict] = []
                self.edits: list[dict] = []
                self.deferred = False

            def is_done(self) -> bool:
                return self.deferred or bool(self.sent) or bool(self.edits)

            async def defer(self, **kwargs) -> None:
                self.deferred = True

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.sent.append({"content": content, **kwargs})

            async def edit_message(self, **kwargs) -> None:
                self.edits.append(kwargs)

        class _MockInter:
            def __init__(self, uid: str, *, guild: object | None = object(), message: object = None, locale: str = "zh-TW") -> None:
                self.user = types.SimpleNamespace(id=uid)
                self.guild = guild
                self.message = message
                self.locale = locale
                self.type = discord.InteractionType.component
                self.data: dict = {}
                self.response = _MockResp()
                self.followup_sent: list[dict] = []
                self.followup = types.SimpleNamespace(send=self._followup_send)
                self.orig_edits: list[dict] = []

            async def _followup_send(self, content: str = "", **kwargs) -> None:
                self.followup_sent.append({"content": content, **kwargs})

            async def edit_original_response(self, **kwargs) -> None:
                self.orig_edits.append(kwargs)

        async def _run() -> None:
            # #34: Embed 6000-char safety budget
            big_emb = discord.Embed(title="T" * 200, description="D" * 3400)
            for i in range(6):
                big_emb.add_field(name=f"F{i}", value="V" * 900, inline=False)
            self.assertGreater(len(big_emb), 6000)
            _enforce_embed_budget(big_emb, max_total=5900)
            self.assertLessEqual(len(big_emb), 5900)

            # #42b: _format_lesson_row zh-Hans deduplication
            row_sc = _format_lesson_row({"period": 1, "subject": "視覺藝術", "room": "ART"}, {"student": {"homeroom": "R301"}}, lang="zh-Hans")
            self.assertIn("视觉艺术", row_sc)
            self.assertNotIn("視覺藝術", row_sc)
            self.assertEqual(row_sc.count("视觉艺术"), 1)

            # #9: Uncalibrated directory offline school shows calibration hint
            self.db.upsert_school(
                school_key="dir-uncal-off",
                name="Uncalibrated College",
                short_name="UC",
                calendar_mode="offline",
                cycle_length=6,
                offline_config={"directory_source": "hk_official"},
            )
            self.db.upsert_user("u_uncal", school_key="dir-uncal-off", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
            p_unc, cfg_unc = build_user_schedule_payload(self.db, "u_uncal", mode="next_school", now_dt=datetime(2026, 12, 7, 8, 0, tzinfo=hkt))
            emb_unc = build_timetable_embed(p_unc, cfg_unc)
            self.assertIn("🌀", emb_unc.description or "")

            # #28 & #11c: Week card cursor + ±7d stepping + en compact chain + accurate Today badge
            self.db.upsert_school(
                school_key="wk-step-sch",
                name="Week Step School",
                short_name="WSS",
                calendar_mode="weekly",
                cycle_length=5,
                offline_config={"use_hk_holidays": True},
            )
            self.db.upsert_user(
                "u_wkstep",
                school_key="wk-step-sch",
                class_name="P4A",
                cycle_days={str(i): [{"period": 1, "subject": "MATH"}] for i in range(1, 6)},
                language="en",
            )
            p_w1, cfg_w1 = build_user_schedule_payload(self.db, "u_wkstep", mode="week", now_dt=datetime(2026, 12, 7, 8, 0, tzinfo=hkt))
            emb_w1 = build_timetable_embed(p_w1, cfg_w1)
            self.assertIn("📆 2026-12-07", emb_w1.footer.text or "")
            self.assertIn("`MATH`", emb_w1.fields[0].value)
            self.assertNotIn("數學", emb_w1.fields[0].value)
            self.assertEqual(_extract_card_cursor(types.SimpleNamespace(embeds=[emb_w1])), ("week", date(2026, 12, 7)))

            view_tt = PersistentTimetableView(db=self.db, cooldowns=self.cooldowns, owner_id="u_wkstep", active_mode="week", lang="en")
            msg_w1 = types.SimpleNamespace(
                embeds=[emb_w1],
                flags=types.SimpleNamespace(ephemeral=True),
                interaction_metadata=types.SimpleNamespace(user=types.SimpleNamespace(id="u_wkstep")),
            )
            inter_wstep = _MockInter("u_wkstep", message=msg_w1)
            with patch("ui_timetable_views.get_local_now", return_value=datetime(2026, 12, 7, 8, 0, tzinfo=hkt)):
                await view_tt._step_day(inter_wstep, 1)
            next_wk_emb = inter_wstep.orig_edits[0]["embed"]
            self.assertIn("📆 2026-12-14", next_wk_emb.footer.text or "")
            self.assertNotIn("Today", next_wk_emb.fields[0].name)

            # #24: publish_card_btn strips footer prompt & enforces 15s cooldown
            inter_pub1 = _MockInter("u_wkstep", message=msg_w1)
            await view_tt.publish_card_btn.callback(inter_pub1)
            self.assertEqual(len(inter_pub1.response.sent), 1)
            pub_footer = inter_pub1.response.sent[0]["embed"].footer.text or ""
            self.assertNotIn("Use menu below", pub_footer)
            inter_pub2 = _MockInter("u_wkstep", message=msg_w1)
            await view_tt.publish_card_btn.callback(inter_pub2)
            self.assertTrue(inter_pub2.response.sent[0]["ephemeral"])

            # #27a, #43b, #32a: Delete last lesson marks day explicitly empty; AddLesson accepts 节; EditTimetable deduplicates periods
            self.db.upsert_user(
                "u_ed5",
                school_key="wk-step-sch",
                class_name="4A",
                cycle_days={
                    "1": [{"period": 1, "subject": "ENG"}, {"period": 1, "subject": "ENG"}],
                    "2": [{"period": 1, "subject": "MATH"}],
                },
            )
            ed_view = EditTimetableView(self.db, self.cooldowns, "u_ed5", day_num=1)
            period_sel = [c for c in ed_view.children if isinstance(c, discord.ui.Select)][1]
            self.assertEqual([o.value for o in period_sel.options], ["p:1", "add"])

            del_modal = EditLessonDetailModal(self.db, self.cooldowns, "u_ed5", day_num=2, period_num=1)
            del_modal.subject_input._value = ""
            await del_modal.on_submit(_MockInter("u_ed5"))
            self.assertEqual(self.db.get_user("u_ed5")["cycle_days"]["2"], [])

            add_modal = AddLessonModal(self.db, self.cooldowns, "u_ed5", day_num=1)
            add_modal.period_input._value = "第3节"
            add_modal.subject_input._value = "PE"
            await add_modal.on_submit(_MockInter("u_ed5"))
            self.assertTrue(any(it["period"] == 3 for it in self.db.get_user("u_ed5")["cycle_days"]["1"]))

            # #3: apply_template_to_user preserves prior selected_electives & custom day_tips
            tpl_e = {
                "class_name": "4A",
                "homeroom": "R301",
                "cycle_length": 6,
                "elective_groups": {
                    "Elective 1": [{"subject": "CHEM"}, {"subject": "PHY"}],
                },
                "grid": {"1": [{"period": 1, "subject": "Elective 1"}]},
            }
            apply_template_to_user(self.db, "u_pres", tpl_e, school_key="wk-step-sch")
            self.db.upsert_user(
                "u_pres",
                electives_summary="PHY",
                raw_class_template={**tpl_e, "selected_electives": {"Elective 1": "PHY"}},
                day_tips={"1": "Bring lab coat"},
            )
            rec_after, _ = apply_template_to_user(self.db, "u_pres", tpl_e)
            self.assertEqual(rec_after["electives_summary"], "PHY")
            self.assertEqual(rec_after["day_tips"].get("1"), "Bring lab coat")

            # #18: MoreMenuView._on_create_share strips personal day_tips & selected_electives
            more_v = MoreMenuView(self.db, self.cooldowns, "u_pres")
            inter_sh = _MockInter("u_pres")
            await more_v._on_create_share(inter_sh)
            code_created = inter_sh.response.sent[0]["content"]
            redeemed = self.db.redeem_share_code(code_created)
            self.assertEqual(redeemed["payload"]["template"].get("day_tips"), {})
            self.assertNotIn("selected_electives", redeemed["payload"]["template"])
            self.assertNotIn("electives_summary", redeemed["payload"]["template"])

            # #11a,b: ElectivePickerView populates > 4 groups and clamps long names
            tpl_5g = {
                "class_name": "4A",
                "elective_groups": {f"Elective {i}": [{"subject": f"SUBJ{i}_" + "X" * 110}] for i in range(1, 6)},
                "grid": {"1": [{"period": i, "subject": f"Elective {i}"} for i in range(1, 6)]},
            }
            ep_v = ElectivePickerView(self.db, "u_pres", tpl_5g, self.cooldowns)
            self.assertEqual(len(ep_v.selected), 5)
            selects = [c for c in ep_v.children if isinstance(c, discord.ui.Select)]
            self.assertEqual(len(selects), 4)
            self.assertLessEqual(len(selects[0].options[0].label), 100)

            # #40: OfflineCalendarModal never overwrites a school shared with another user
            off_m1 = OfflineCalendarModal(self.db, self.cooldowns, "u_owner_sh")
            off_m1.school_name._value = "Shared Academy"
            off_m1.cycle_len._value = "6"
            off_m1.anchor_info._value = "2026-12-07 Day 1"
            off_m1.hk_holidays._value = "是"
            off_m1.custom_holidays._value = ""
            await off_m1.on_submit(_MockInter("u_owner_sh"))
            k_orig = self.db.get_user("u_owner_sh")["school_key"]
            self.db.upsert_user("u_classmate_sh", school_key=k_orig, class_name="4A")
            off_m2 = OfflineCalendarModal(self.db, self.cooldowns, "u_owner_sh")
            off_m2.school_name._value = "Shared Academy"
            off_m2.cycle_len._value = "7"
            off_m2.anchor_info._value = "2026-12-07 Day 1"
            off_m2.hk_holidays._value = "是"
            off_m2.custom_holidays._value = ""
            await off_m2.on_submit(_MockInter("u_owner_sh"))
            k_new = self.db.get_user("u_owner_sh")["school_key"]
            self.assertNotEqual(k_new, k_orig)
            self.assertEqual(self.db.get_school(k_orig)["cycle_length"], 6)

            # #10b: UploadCalendarJsonModal parses .json file via Type 6 defer()
            cal_file_bytes = json.dumps(
                {
                    "school_name": "Upload File College",
                    "academic_year": "2026-27",
                    "calendar_mode": "offline",
                    "cycle_length": 6,
                    "cycle_days": {"2026-09-02": 1},
                    "weekday_checks": [{"date": "2026-09-02", "weekday": "Wed"}],
                }
            ).encode("utf-8")

            class _FakeCalAtt:
                filename = "calendar.json"
                content_type = "application/json"
                size = len(cal_file_bytes)

                async def read(self) -> bytes:
                    return cal_file_bytes

            up_cal = UploadCalendarJsonModal(self.db, self.cooldowns, "u_pres")
            up_cal.file_upload._values = [_FakeCalAtt()]
            inter_upcal = _MockInter("u_pres")
            await up_cal.on_submit(inter_upcal)
            self.assertTrue(inter_upcal.response.deferred)
            self.assertIsInstance(inter_upcal.orig_edits[0]["view"], SnapshotPreviewConfirmView)

            # #32b: CalibrationModal accepts "Day 3"
            cal_m = CalibrationModal(self.db, "u_owner_sh", from_setup=True)
            cal_m.actual_day._value = "Day 3"
            cal_m.anchor_date._value = "2026-12-08"
            cal_m.suspended_dates._value = ""
            await cal_m.on_submit(_MockInter("u_owner_sh"))
            self.assertEqual(self.db.get_user("u_owner_sh")["calibration"]["anchor_day"], 3)

            # #4a,b: DmPushSettingsView warns when no school & clears dm_last_push_date when moving later
            self.db.upsert_user("u_dm5", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
            dm_v = DmPushSettingsView(self.db, self.cooldowns, "u_dm5")
            inter_dmt = _MockInter("u_dm5")
            with patch("ui_setup.get_local_now", return_value=datetime(2026, 12, 7, 21, 5, tzinfo=hkt)):
                await dm_v._on_toggle(inter_dmt)
            self.assertIn("尚未綁定學校校曆", inter_dmt.response.edits[0]["content"])
            inter_dms = _MockInter("u_dm5")
            inter_dms.data = {"values": ["22:00"]}
            with patch("ui_setup.get_local_now", return_value=datetime(2026, 12, 7, 21, 5, tzinfo=hkt)):
                await inter_dmt.response.edits[0]["view"]._on_select_time(inter_dms)
            self.assertEqual(self.db.get_user("u_dm5")["dm_last_pushed_date"], "")

            # #4c & #17: dispatch_due_dm_pushes sends tomorrow even with late evening bell & isolates exceptions
            self.db.upsert_user(
                "9001",
                school_key="wk-step-sch",
                class_name="4A",
                bell_schedule={"regular": {"dismissal_hm": [22, 30], "periods": {"1": "08:30-22:30"}}},
                cycle_days={str(i): [{"period": 1, "subject": "ENG"}] for i in range(1, 6)},
            )
            self.db.upsert_user(
                "9002",
                school_key="wk-step-sch",
                class_name="4A",
                cycle_days={str(i): [{"period": 1, "subject": "MATH"}] for i in range(1, 6)},
            )
            self.db.update_user_dm_push("9001", enabled=True, push_time="21:00")
            self.db.update_user_dm_push("9002", enabled=True, push_time="21:00")
            dm_sent_ids: list[int] = []

            class _FakeDMTarget:
                def __init__(self, uid_i: int) -> None:
                    self.uid_i = uid_i

                async def send(self, content: str = "", *, embed: discord.Embed) -> None:
                    dm_sent_ids.append(self.uid_i)

            client = TimetableBotClient(db=self.db, cooldowns=self.cooldowns)
            real_build = build_user_schedule_payload

            def _boom_first(db_arg, uid_arg, **kwargs):
                if str(uid_arg) == "9002":
                    raise RuntimeError("corrupt_user_state")
                return real_build(db_arg, uid_arg, **kwargs)

            with patch("bot.build_user_schedule_payload", side_effect=_boom_first):
                with patch.object(client, "get_user", side_effect=lambda x: _FakeDMTarget(x)):
                    st = await client.dispatch_due_dm_pushes(now_dt=datetime(2026, 12, 7, 21, 5, tzinfo=hkt))
            self.assertEqual(st["sent"], 1)
            self.assertEqual(st["errors"], 1)
            self.assertEqual(dm_sent_ids, [9001])

            # #21: Expired /setup button auto-revives via on_interaction
            inter_exp_owner = _MockInter(
                "u_pres",
                guild=object(),
                message=types.SimpleNamespace(id=12345, flags=types.SimpleNamespace(ephemeral=True), interaction_metadata=None),
            )
            inter_exp_owner.data = {"custom_id": "expired_setup_btn_xyz", "component_type": 2}
            await client.on_interaction(inter_exp_owner)
            self.assertEqual(len(inter_exp_owner.response.edits), 1)
            self.assertIsInstance(inter_exp_owner.response.edits[0]["view"], SetupDashboardView)

            inter_exp_other = _MockInter(
                "u_stranger",
                guild=object(),
                message=types.SimpleNamespace(
                    id=12346,
                    flags=types.SimpleNamespace(ephemeral=False),
                    interaction_metadata=types.SimpleNamespace(user=types.SimpleNamespace(id="u_pres")),
                ),
            )
            inter_exp_other.data = {"custom_id": "expired_public_btn", "component_type": 2}
            await client.on_interaction(inter_exp_other)
            self.assertEqual(len(inter_exp_other.response.sent), 1)
            self.assertTrue(inter_exp_other.response.sent[0]["ephemeral"])

            # #23: handle_ui_error sanitizes raw Python exception text
            inter_err = _MockInter("u_pres", locale="en-US")
            err_code = await handle_ui_error(self.db, inter_err, RuntimeError("secret_sql_column_leak"), source="Test")
            self.assertTrue(err_code.startswith("ERR-"))
            self.assertNotIn("secret_sql_column_leak", inter_err.response.sent[0]["content"])
            self.assertIn(err_code, inter_err.response.sent[0]["content"])

            # #42a: _resolve_interaction_lang follows Discord locale for new users
            self.assertEqual(_resolve_interaction_lang(self.db, _MockInter("brand_new_en", locale="en-US")), "en")
            self.assertEqual(_resolve_interaction_lang(self.db, _MockInter("brand_new_sc", locale="zh-CN")), "zh-Hans")
            self.assertEqual(_resolve_interaction_lang(self.db, _MockInter("brand_new_tc", locale="zh-TW")), "zh-Hant")

            # #38: UnconfiguredView.open_setup_btn on public guild message replies ephemerally
            slash_tt = client.tree.get_command("timetable")
            self.assertIsNotNone(slash_tt)
            # Invoke via slash_timetable for an unconfigured user to obtain UnconfiguredView
            inter_new = _MockInter("brand_new_en", guild=object(), locale="en-US")
            await slash_tt.callback(inter_new)
            unconf_view = inter_new.followup_sent[0]["view"]
            inter_pub_click = _MockInter(
                "brand_new_en",
                guild=object(),
                message=types.SimpleNamespace(flags=types.SimpleNamespace(ephemeral=False)),
                locale="en-US",
            )
            await unconf_view.open_setup_btn.callback(inter_pub_click)
            self.assertEqual(len(inter_pub_click.response.edits), 0)
            self.assertEqual(len(inter_pub_click.response.sent), 1)
            self.assertTrue(inter_pub_click.response.sent[0]["ephemeral"])
            self.assertIn("Setup Wizard", inter_pub_click.response.sent[0]["embed"].title)

        asyncio.run(_run())

    def test_round6_network_ics_db_calendar_and_parser_fixes(self) -> None:
        import json
        import os
        import stat
        import urllib.error
        from datetime import date, timezone as _tz
        from pathlib import Path
        from calendar_parser import validate_calendar_json_with_weekday_crosscheck
        from hk_holidays import lookup_subject_meta
        from i18n import localize_event_text
        from ics_utils import (
            _classify_event_tags,
            _extract_cycle_days_from_events,
            _find_same_origin_calendar_subpages,
            _parse_ics_date_value,
            parse_ics_events,
        )
        from schedule_engine import (
            build_user_schedule_payload,
            compute_live_lesson_status,
            discover_school_ics,
            find_next_school_day,
            get_day_info,
            parse_date_ranges_text,
            sync_school_calendar,
            _build_date_lookup,
        )
        from ssrf_guard import FetchBlockedError, _decode_response_bytes, safe_fetch_text
        from timetable_parser import (
            _extract_metadata_from_text,
            _parse_elective_legend_table,
            _parse_lesson_cell,
            parse_ai_json_timetable,
            resolve_template_with_electives,
        )

        hkt = timezone(timedelta(hours=8))

        # #4: Big5 HTML decoding & reachable TimeoutError mapping
        big5_html = '<html><head><meta charset="big5"></head><body>香港中學行事曆</body></html>'.encode("big5")
        self.assertIn("香港中學行事曆", _decode_response_bytes(big5_html, "text/html"))

        with patch("ssrf_guard._resolve_and_verify_public_ips", return_value=[(2, "93.184.216.34")]):
            with patch("urllib.request.OpenerDirector.open", side_effect=TimeoutError("read timed out")):
                with self.assertRaises(FetchBlockedError) as ctx_t1:
                    safe_fetch_text("https://example.edu.hk/cal.ics")
            self.assertEqual(ctx_t1.exception.reason_code, "timeout")
            with patch(
                "urllib.request.OpenerDirector.open",
                side_effect=urllib.error.URLError(TimeoutError("connect timed out")),
            ):
                with self.assertRaises(FetchBlockedError) as ctx_t2:
                    safe_fetch_text("https://example.edu.hk/cal.ics")
            self.assertEqual(ctx_t2.exception.reason_code, "timeout")

        # #7 & #24c: IANA TZID conversion, case-insensitive VEVENT, Simplified holidays, Day A-F & Sports Day rejection, Simplified subpage
        self.assertEqual(_parse_ics_date_value('DTSTART;TZID="America/New_York"', "20260901T200000")[0], date(2026, 9, 2))
        lower_ics = (
            "begin:vcalendar\r\nbegin:vevent\r\n"
            "dtstart;value=date:20260908\r\ndtend;value=date:20260909\r\nsummary:Day 4\r\n"
            "end:vevent\r\nend:vcalendar\r\n"
        )
        self.assertEqual(parse_ics_events(lower_ics)[0]["summary"], "Day 4")
        self.assertIn("holiday", _classify_event_tags("教师发展日"))
        self.assertIn("holiday", _classify_event_tags("School Off"))
        cyc_clean = _extract_cycle_days_from_events(
            [
                {"start": "2026-09-02", "end": "2026-09-02", "summary": "Day A - Day F"},
                {"start": "2026-09-03", "end": "2026-09-03", "summary": "Day 1 of Sports Day"},
                {"start": "2026-09-04", "end": "2026-09-04", "summary": "Day 3"},
            ]
        )
        self.assertEqual(cyc_clean, {"2026-09-04": 3})
        subpages = _find_same_origin_calendar_subpages(
            "https://example.edu.hk/",
            '<a href="/sc/cal.html">学校校历</a>',
        )
        self.assertIn("https://example.edu.hk/sc/cal.html", subpages)

        # #1 & #22: Single-feed combined .ics extracts both cycle_days and non-cycle events; Phase 3 respects budget
        combined_ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20260902\r\nDTEND;VALUE=DATE:20260903\r\nSUMMARY:Day 1\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20260903\r\nDTEND;VALUE=DATE:20260904\r\nSUMMARY:Day 2\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20260904\r\nDTEND;VALUE=DATE:20260905\r\nSUMMARY:Day 3\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20260907\r\nDTEND;VALUE=DATE:20260908\r\nSUMMARY:Day 4\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20260908\r\nDTEND;VALUE=DATE:20260909\r\nSUMMARY:Day 5\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20260909\r\nDTEND;VALUE=DATE:20260910\r\nSUMMARY:Day 6\r\nEND:VEVENT\r\n"
            "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20261015\r\nDTEND;VALUE=DATE:20261016\r\nSUMMARY:Sports Day\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        with patch("ssrf_guard._resolve_and_verify_public_ips", return_value=[(2, "93.184.216.34")]):
            with patch(
                "schedule_engine.safe_fetch_text",
                return_value=types.SimpleNamespace(
                    body=combined_ics,
                    final_url="https://example.edu.hk/combined.ics",
                    content_type="text/calendar",
                ),
            ):
                disc = discover_school_ics("https://example.edu.hk/combined.ics")
        self.assertEqual(disc["source_type"], "ics_cycle")
        self.assertEqual(disc["cycle_days_count"], 6)
        self.assertEqual(disc["events_count"], 1)
        self.assertEqual(disc["event_ranges"][0]["summary"], "Sports Day")

        self.db.upsert_school(
            school_key="single-feed-sch",
            name="Combined Feed College",
            short_name="CFC",
            calendar_mode="ics",
            cycle_ics_url="https://example.edu.hk/combined.ics",
            events_ics_url="",
            cycle_length=6,
        )
        with patch(
            "schedule_engine.safe_fetch_text",
            return_value=types.SimpleNamespace(body=combined_ics),
        ):
            s_res = sync_school_calendar(self.db, "single-feed-sch", force=True)
        self.assertTrue(s_res["live_ok"])
        self.assertEqual(s_res["event_ranges_count"], 1)

        # #22: Phase 3 budget caps candidate probing when deadline is already reached
        html_many = "".join(f'<a href="/cal{i}.ics">Cal {i}</a>' for i in range(4))
        probe_calls: list[str] = []
        clock_vals = iter([0.0, 0.5, 19.8, 20.5, 21.0, 22.0, 23.0])

        def _budget_fetch(url: str, **kwargs):
            probe_calls.append(url)
            if url.endswith("/"):
                return types.SimpleNamespace(body=html_many, final_url=url, content_type="text/html")
            return types.SimpleNamespace(body="BEGIN:VCALENDAR\r\nEND:VCALENDAR", final_url=url, content_type="text/calendar")

        with patch("ssrf_guard._resolve_and_verify_public_ips", return_value=[(2, "93.184.216.34")]):
            with patch("schedule_engine.safe_fetch_text", side_effect=_budget_fetch):
                with patch("schedule_engine.time.monotonic", side_effect=lambda: next(clock_vals, 25.0)):
                    with self.assertRaises(ValueError):
                        discover_school_ics("https://example.edu.hk/")
        self.assertLessEqual(len(probe_calls), 2)

        # #6: 180-day span cap & malformed date immunity
        clamped = parse_date_ranges_text("2026-01-01..2099-12-31 Long Span")
        self.assertEqual(len(clamped), 1)
        self.assertEqual(clamped[0]["end"], "2026-06-30")
        lookup = _build_date_lookup(
            [
                {"start": "2026-01-01", "end": "2099-12-31", "label": "Spam"},
                {"start": "not-a-date", "end": "also-bad", "label": "Broken"},
            ]
        )
        self.assertLessEqual(len(lookup), 181)

        # #3 & #21: Snapshot falls back to anchor outside explicit cycle_days, and formats odd_even labels properly
        cfg_snap_off = {
            "school": {
                "calendar_mode": "snapshot",
                "cycle_length": 6,
                "offline_config": {"anchor_date": "2026-09-02", "anchor_day": 1, "use_hk_holidays": True},
            },
            "cycle_days": {"1": [{"period": 1, "subject": "ENG"}]},
        }
        info_snap_fb = get_day_info(cfg_snap_off, date(2026, 9, 4), {"cycle_days": {"2026-09-02": 1}, "event_ranges": []})
        self.assertEqual(info_snap_fb["cycle_day"], 3)

        cfg_snap_oe = {
            "school": {
                "calendar_mode": "snapshot",
                "cycle_length": 10,
                "offline_config": {"anchor_date": "2026-09-07", "anchor_week": "A", "use_hk_holidays": True},
            },
            "cycle_days": {"8": [{"period": 1, "subject": "MATH"}]},
        }
        info_snap_oe = get_day_info(cfg_snap_oe, date(2026, 9, 16), {"cycle_days": {"2026-09-16": 8}, "event_ranges": []})
        self.assertEqual(info_snap_oe["cycle_day"], 8)
        self.assertIn("Week B", info_snap_oe["cycle_label"])

        # #17 & #2b: upsert_school clears stale URLs on explicit "" / offline switch, naive expires_at safe, backup dir 700
        self.db.upsert_school(
            school_key="url-clear-sch",
            name="Clear URL College",
            short_name="CUC",
            calendar_mode="ics",
            cycle_ics_url="https://example.edu.hk/cycle.ics",
            events_ics_url="https://example.edu.hk/events.ics",
            cycle_length=6,
        )
        # Omitting preserves existing URLs
        self.db.upsert_school(school_key="url-clear-sch", name="Clear URL College", short_name="CUC", calendar_mode="ics", cycle_length=6)
        self.assertEqual(self.db.get_school("url-clear-sch")["events_ics_url"], "https://example.edu.hk/events.ics")
        # Explicit "" clears stale events_ics_url
        self.db.upsert_school(school_key="url-clear-sch", name="Clear URL College", short_name="CUC", calendar_mode="ics", events_ics_url="", cycle_length=6)
        self.assertEqual(self.db.get_school("url-clear-sch")["events_ics_url"], "")
        # Switching to offline clears cycle_ics_url
        self.db.upsert_school(school_key="url-clear-sch", name="Clear URL College", short_name="CUC", calendar_mode="offline", cycle_length=6)
        self.assertEqual(self.db.get_school("url-clear-sch")["cycle_ics_url"], "")

        # Naive expires_at timestamp in share_codes handled without TypeError
        self.db._conn.execute(
            "INSERT INTO share_codes(code, creator_user_id, school_key, payload_json, use_count, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, 0, ?, ?)",
            ("HK-NAIV-01", "u_n", "", '{"template":{}}', "2026-01-01T00:00:00", "2099-01-01T00:00:00"),
        )
        self.db._conn.commit()
        self.assertIsNotNone(self.db.redeem_share_code("HK-NAIV-01"))
        self.db.prune_expired_share_codes()

        bk_dir = Path(self.tmpdir.name) / "bk_perms"
        self.db.backup_to(bk_dir)
        self.assertEqual(stat.S_IMODE(os.stat(bk_dir).st_mode), 0o700)
        self.assertGreater(self.db.latest_backup_mtime(bk_dir), 0.0)

        # #18: localize_event_text keeps pure-English parenthetical text intact while localizing bilingual strings
        self.assertEqual(
            localize_event_text("Christmas Party (Compressed Timetable)", "en"),
            "Christmas Party (Compressed Timetable)",
        )
        self.assertEqual(localize_event_text("聖誕聯歡 (Christmas Party)", "en"), "Christmas Party")

        # #19: Full HK subject metadata & fallback ordering
        self.assertEqual(lookup_subject_meta("視覺藝術", lang="en")["name"], "Visual Arts")
        self.assertEqual(lookup_subject_meta("英語口語", lang="en")["name"], "Eng. Oral")
        self.assertEqual(lookup_subject_meta("綜合人文", lang="en")["name"], "Int. Humanities")
        self.assertEqual(lookup_subject_meta("科技與生活", lang="en")["name"], "Tech & Living")
        self.assertEqual(lookup_subject_meta("健康管理與社會關懷", lang="en")["name"], "Health Mgmt")
        self.assertEqual(lookup_subject_meta("公民教育", lang="en")["name"], "Civic Ed.")

        # #23 & #16b: calendar_parser weekly max_slot=5, odd_even Week A/B, anchor_date without anchor_day, source_url sanitize, personal backup redirect
        wk_bad = validate_calendar_json_with_weekday_crosscheck(
            json.dumps(
                {
                    "school_name": "Example Primary",
                    "academic_year": "2026-27",
                    "calendar_mode": "weekly",
                    "cycle_length": 5,
                    "cycle_days": {"2026-09-02": 6},
                    "weekday_checks": [{"date": "2026-09-02", "weekday": "Wed"}],
                }
            )
        )
        self.assertFalse(wk_bad["ok"])

        oe_ab = validate_calendar_json_with_weekday_crosscheck(
            json.dumps(
                {
                    "school_name": "Example OE College",
                    "academic_year": "2026-27",
                    "calendar_mode": "odd_even",
                    "cycle_length": 10,
                    "source_url": "javascript:alert(1)",
                    "cycle_days": {"2026-09-02": "Week A", "2026-09-09": "Week B"},
                    "weekday_checks": [{"date": "2026-09-02", "weekday": "Wed"}],
                }
            )
        )
        self.assertTrue(oe_ab["ok"], oe_ab.get("error"))
        self.assertEqual(oe_ab["draft"]["calendar_payload"]["cycle_days"]["2026-09-02"], 3)
        self.assertEqual(oe_ab["draft"]["calendar_payload"]["cycle_days"]["2026-09-09"], 8)
        self.assertEqual(oe_ab["draft"]["source_url"], "")

        no_anc_day = validate_calendar_json_with_weekday_crosscheck(
            json.dumps(
                {
                    "school_name": "Example Anchor College",
                    "academic_year": "2026-27",
                    "calendar_mode": "offline",
                    "cycle_length": 6,
                    "anchor_date": "2026-09-02",
                    "weekday_checks": [{"date": "2026-09-02", "weekday": "Wed"}],
                }
            )
        )
        self.assertFalse(no_anc_day["ok"])

        personal_backup_cal = validate_calendar_json_with_weekday_crosscheck(
            json.dumps({"class_name": "4A", "cycle_days": {"1": [{"period": 1, "subject": "ENG"}]}})
        )
        self.assertFalse(personal_backup_cal["ok"])
        self.assertIn("貼課表 JSON", personal_backup_cal["error"])

        # #5, #15, #20, #24a, #24b: timetable_parser fixes
        norm_paren = _parse_lesson_cell("MATH (LKW R405)", elective_group_keys=set())
        self.assertEqual((norm_paren["subject"], norm_paren["teacher"], norm_paren["room"]), ("MATH", "LKW", "R405"))
        gym_paren = _parse_lesson_cell("PE (BOYS GYM)", elective_group_keys=set())
        self.assertEqual(gym_paren["room"], "GYM")
        elec_paren = _parse_lesson_cell("Elective 1 (CHEM R302)", elective_group_keys={"elective1"})
        self.assertEqual(elec_paren["room_override"], {"CHEM": "R302"})

        bom_tt = parse_ai_json_timetable('\ufeff{"class_name":"4A","cycle_days":{"1":[{"period":1,"subject":"ENG"}]}}')
        self.assertTrue(bom_tt["ok"], bom_tt.get("error"))
        bom_cal = validate_calendar_json_with_weekday_crosscheck(
            '\ufeff'
            + json.dumps(
                {
                    "school_name": "BOM College",
                    "academic_year": "2026-27",
                    "calendar_mode": "offline",
                    "cycle_length": 6,
                    "cycle_days": {"2026-09-02": 1},
                    "weekday_checks": [{"date": "2026-09-02", "weekday": "Wed"}],
                }
            )
        )
        self.assertTrue(bom_cal["ok"], bom_cal.get("error"))

        res_sorted = resolve_template_with_electives(
            {
                "class_name": "4A",
                "elective_groups": {"Elective 1": [{"subject": "CHEM", "room": "C.LAB"}]},
                "grid": {
                    "1": [
                        {"period": 7, "subject": "Elective 1", "room_override": {"CHEM": "R405"}},
                        {"period": 2, "subject": "Elective 1", "room_override": {"CHEM": "R302"}},
                    ]
                },
            },
            {"Elective 1": "CHEM"},
        )
        tip1 = res_sorted["day_tips"]["1"]
        self.assertLess(tip1.index("第 2 節"), tip1.index("第 7 節"))

        tab_leg = _parse_elective_legend_table([["Elective 1", "Visual Arts", "Ms Wong", "Art Room"]])
        self.assertEqual(tab_leg["Elective 1"], [{"subject": "VA", "teacher": "Ms Wong", "room": "Art Room"}])
        self.assertEqual(_extract_metadata_from_text("班别：4A  课室：R302"), ("4A", "R302"))

        # #25a, #25b: empty cycle_days -> unconfigured; weekday holiday appears in intervening_events; EN live status
        self.db.upsert_user("u_empty_cd", class_name="4A", cycle_days={"1": []})
        p_emp, _ = build_user_schedule_payload(self.db, "u_empty_cd", mode="next_school", now_dt=datetime(2026, 12, 7, 8, 0, tzinfo=hkt))
        self.assertEqual(p_emp["kind"], "unconfigured")

        cfg_xmas = {
            "school": {"calendar_mode": "weekly", "cycle_length": 5, "offline_config": {"use_hk_holidays": True}},
            "cycle_days": {str(i): [{"period": 1, "subject": "ENG"}] for i in range(1, 6)},
            "bell_schedule": {"regular": {"dismissal_hm": [15, 35], "periods": {"1": "08:30-09:15"}}},
        }
        nxt_xmas = find_next_school_day(cfg_xmas, datetime(2026, 12, 24, 16, 0, tzinfo=hkt), {"cycle_days": {}, "event_ranges": []})
        self.assertEqual(nxt_xmas["info"]["date"], "2026-12-28")
        self.assertTrue(any(item.get("short_date") == "12-25" for item in nxt_xmas["intervening_events"]))

        live_en = compute_live_lesson_status(
            [{"period": 1, "time": "08:30-09:15", "subject": "體育", "room": "GYM"}],
            "2026-12-07",
            datetime(2026, 12, 7, 8, 45, tzinfo=hkt),
            lang="en",
        )
        self.assertIsNotNone(live_en)
        self.assertIn("PE", live_en["banner"])
        self.assertNotIn("體育", live_en["banner"])

    def test_round6_ui_bot_and_edge_case_fixes(self) -> None:
        import json
        from pathlib import Path
        from bot import QuickLookupModal, _check_card_owner
        from ui_setup import (
            EditOfflineEventsModal,
            MoreMenuView,
            OfflineCalendarModal,
            PersonalMenuView,
            UploadTimetablePdfModal,
            _truncate_lines_to_limit,
        )
        from ui_setup_editors import AddLessonModal
        from ui_setup_library import SnapshotPreviewConfirmView, UploadCalendarJsonModal

        hkt = timezone(timedelta(hours=8))

        class _R6Resp:
            def __init__(self) -> None:
                self.sent: list[dict] = []
                self.edits: list[dict] = []
                self.defer_calls: list[dict] = []

            def is_done(self) -> bool:
                return bool(self.defer_calls or self.sent or self.edits)

            async def defer(self, **kwargs) -> None:
                self.defer_calls.append(kwargs)

            async def send_message(self, content: str = "", **kwargs) -> None:
                self.sent.append({"content": content, **kwargs})

            async def edit_message(self, **kwargs) -> None:
                self.edits.append(kwargs)

        class _R6Inter:
            def __init__(
                self,
                uid: str,
                *,
                guild: object | None = object(),
                message: object = None,
                locale: str = "zh-TW",
                fail_edit: bool = False,
            ) -> None:
                self.user = types.SimpleNamespace(id=uid)
                self.guild = guild
                self.message = message
                self.locale = locale
                self.type = discord.InteractionType.component
                self.data: dict = {}
                self.response = _R6Resp()
                self.followup_sent: list[dict] = []
                self.followup = types.SimpleNamespace(send=self._followup_send)
                self.orig_edits: list[dict] = []
                self._fail_edit = fail_edit

            async def _followup_send(self, content: str = "", **kwargs) -> None:
                self.followup_sent.append({"content": content, **kwargs})

            async def edit_original_response(self, **kwargs) -> None:
                if self._fail_edit:
                    raise discord.HTTPException(types.SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")
                self.orig_edits.append(kwargs)

        async def _run() -> None:
            # #2a: TimetableBotClient initializes _last_backup_ts from db.latest_backup_mtime()
            with patch.object(self.db, "latest_backup_mtime", return_value=1765680000.0):
                client = TimetableBotClient(db=self.db, cooldowns=self.cooldowns)
            self.assertEqual(client._last_backup_ts, 1765680000.0)

            # #8: Orphaned modal_submit gets friendly ephemeral reply; active modal is untouched
            inter_orphan_modal = _R6Inter("u_m1")
            inter_orphan_modal.type = discord.InteractionType.modal_submit
            inter_orphan_modal.data = {"custom_id": "stale_modal_id"}
            await client.on_interaction(inter_orphan_modal)
            self.assertEqual(len(inter_orphan_modal.response.sent), 1)
            self.assertTrue(inter_orphan_modal.response.sent[0]["ephemeral"])
            self.assertIn("失效", inter_orphan_modal.response.sent[0]["content"])

            inter_active_modal = _R6Inter("u_m1")
            inter_active_modal.type = discord.InteractionType.modal_submit
            inter_active_modal.data = {"custom_id": "live_modal_id"}
            client._connection = types.SimpleNamespace(_view_store=types.SimpleNamespace(_modals={"live_modal_id": object()}))
            await client.on_interaction(inter_active_modal)
            self.assertEqual(len(inter_active_modal.response.sent), 0)

            # #9: _check_card_owner allows ephemeral card owner after restart when interaction_metadata is None
            inter_eph = _R6Inter(
                "u_eph",
                message=types.SimpleNamespace(flags=types.SimpleNamespace(ephemeral=True), interaction_metadata=None),
            )
            self.assertTrue(_check_card_owner(inter_eph, fallback_owner_id=None))
            self.assertFalse(_check_card_owner(inter_eph, fallback_owner_id="someone_else"))

            # #10: EditOfflineEventsModal whole-line truncation + 2000 char budget
            many_lines = "\n".join(f"2026-09-{d:02d} Holiday Entry {d:02d} Extra Label" for d in range(1, 30))
            trunc = _truncate_lines_to_limit(many_lines, 120)
            self.assertLessEqual(len(trunc), 120)
            for ln in trunc.splitlines():
                self.assertTrue(ln.endswith("Extra Label"))

            self.db.upsert_school(
                school_key="r6-off-sch",
                name="Example R6 School",
                short_name="ER6",
                calendar_mode="offline",
                cycle_length=6,
                offline_config={
                    "anchor_date": "2026-09-02",
                    "anchor_day": 1,
                    "holidays": [{"start": f"2026-09-{d:02d}", "end": f"2026-09-{d:02d}", "label": f"Holiday {d}"} for d in range(1, 28)],
                },
            )
            self.db.upsert_user("u_r6_ed", school_key="r6-off-sch", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
            ev_modal = EditOfflineEventsModal(self.db, self.cooldowns, "u_r6_ed")
            self.assertEqual(ev_modal.holidays_input.max_length, 2000)
            self.assertIn("2026-09-27 Holiday 27", ev_modal.holidays_input.default)

            # #11: Fork collision guard avoids overwriting a classmate's shared fork-* school
            self.db.upsert_school(
                school_key="dir-r6-shared",
                name="Shared R6 School",
                short_name="SR6",
                calendar_mode="offline",
                cycle_length=6,
                offline_config={"directory_source": "hk_official", "anchor_date": "2026-09-02", "anchor_day": 1},
            )
            self.db.upsert_user("u_r6_f1", school_key="dir-r6-shared", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
            m_f1 = EditOfflineEventsModal(self.db, self.cooldowns, "u_r6_f1")
            m_f1.holidays_input._value = "2026-10-05 First Fork Day"
            m_f1.exams_input._value = ""
            m_f1.compressed_input._value = ""
            await m_f1.on_submit(_R6Inter("u_r6_f1"))
            first_fork = self.db.get_user("u_r6_f1")["school_key"]
            # Classmate adopts the first fork, then u_r6_f1 re-binds dir-r6-shared and forks again
            self.db.upsert_user("u_r6_peer", school_key=first_fork, class_name="4A")
            self.db.upsert_user("u_r6_f1", school_key="dir-r6-shared")
            m_f2 = EditOfflineEventsModal(self.db, self.cooldowns, "u_r6_f1")
            m_f2.holidays_input._value = "2026-10-06 Second Fork Day"
            m_f2.exams_input._value = ""
            m_f2.compressed_input._value = ""
            await m_f2.on_submit(_R6Inter("u_r6_f1"))
            second_fork = self.db.get_user("u_r6_f1")["school_key"]
            self.assertNotEqual(second_fork, first_fork)
            self.assertEqual(self.db.get_school(first_fork)["offline_config"]["holidays"][0]["start"], "2026-10-05")

            # #12: AddLessonModal max_length=8 + "第12節" / "Period 4"; OfflineCalendarModal max_length=10
            add_m = AddLessonModal(self.db, self.cooldowns, "u_r6_ed", day_num=1)
            self.assertEqual(add_m.period_input.max_length, 8)
            add_m.period_input._value = "Period 4"
            add_m.subject_input._value = "CHEM"
            await add_m.on_submit(_R6Inter("u_r6_ed"))
            self.assertTrue(any(it["period"] == 4 for it in self.db.get_user("u_r6_ed")["cycle_days"]["1"]))
            off_m = OfflineCalendarModal(self.db, self.cooldowns, "u_r6_ed")
            self.assertEqual(off_m.cycle_len.max_length, 10)

            # #13: Unconfigured user running /timetable private=False in guild is forced ephemeral=True before defer
            slash_tt = client.tree.get_command("timetable")
            inter_pub_unconf = _R6Inter("brand_new_r6", guild=object(), locale="zh-TW")
            await slash_tt.callback(inter_pub_unconf, private=False)
            self.assertEqual(inter_pub_unconf.response.defer_calls[0]["ephemeral"], True)

            # #14: QuickLookupModal falls back to followup on HTTPException and sets active_mode="week" for week queries
            ql_m = QuickLookupModal(self.db, self.cooldowns, "u_r6_ed")
            ql_m.query_input._value = "week:2026-12-14"
            inter_ql = _R6Inter(
                "u_r6_ed",
                message=types.SimpleNamespace(flags=types.SimpleNamespace(ephemeral=True)),
                fail_edit=True,
            )
            with patch("ui_timetable_views.get_local_now", return_value=datetime(2026, 12, 7, 9, 0, tzinfo=hkt)):
                await ql_m.on_submit(inter_ql)
            self.assertEqual(len(inter_ql.followup_sent), 1)
            ql_select = [c for c in inter_ql.followup_sent[0]["view"].children if isinstance(c, discord.ui.Select)][0]
            self.assertTrue(any(o.value == "week" and o.default for o in ql_select.options))

            # #15: UploadTimetablePdfModal & UploadCalendarJsonModal handle UTF-8 BOM & compute source_sha256 dedup
            tt_bom_bytes = b'\xef\xbb\xbf{"class_name":"4A","cycle_days":{"1":[{"period":1,"subject":"ENG"}]}}'

            class _BomAtt:
                def __init__(self, fname: str, payload: bytes) -> None:
                    self.filename = fname
                    self.content_type = "application/json"
                    self.size = len(payload)
                    self._payload = payload

                async def read(self) -> bytes:
                    return self._payload

            up_tt = UploadTimetablePdfModal(self.db, self.cooldowns, "u_bom_tt")
            up_tt.pdf_upload._values = [_BomAtt("tt.json", tt_bom_bytes)]
            inter_up_tt = _R6Inter("u_bom_tt")
            await up_tt.on_submit(inter_up_tt)
            self.assertEqual(self.db.get_user("u_bom_tt")["class_name"], "4A")

            cal_bom_bytes = b"\xef\xbb\xbf" + json.dumps(
                {
                    "school_name": "ShaDedup College",
                    "academic_year": "2026-27",
                    "calendar_mode": "offline",
                    "cycle_length": 6,
                    "cycle_days": {"2026-09-02": 1},
                    "weekday_checks": [{"date": "2026-09-02", "weekday": "Wed"}],
                }
            ).encode("utf-8")
            up_c1 = UploadCalendarJsonModal(self.db, self.cooldowns, "u_bom_tt")
            up_c1.file_upload._values = [_BomAtt("cal.json", cal_bom_bytes)]
            inter_c1 = _R6Inter("u_bom_tt")
            await up_c1.on_submit(inter_c1)
            conf_v1 = inter_c1.orig_edits[0]["view"]
            self.assertIsInstance(conf_v1, SnapshotPreviewConfirmView)
            self.assertTrue(conf_v1.draft.get("source_sha256"))
            await conf_v1.confirm_publish_btn.callback(_R6Inter("u_bom_tt"))

            # Re-uploading identical bytes without source_url detects existing match via SHA-256
            up_c2 = UploadCalendarJsonModal(self.db, self.cooldowns, "u_bom_tt")
            up_c2.file_upload._values = [_BomAtt("cal.json", cal_bom_bytes)]
            inter_c2 = _R6Inter("u_bom_tt")
            await up_c2.on_submit(inter_c2)
            conf_v2 = inter_c2.orig_edits[0]["view"]
            self.assertIsNotNone(conf_v2.existing_match)

            # #16a: SnapshotPreviewConfirmView._adopt_existing handles deleted snapshot gracefully (no AssertionError)
            self.db._conn.execute("DELETE FROM calendar_snapshots WHERE snapshot_id = ?", (conf_v2.existing_match["snapshot_id"],))
            self.db._conn.commit()
            inter_stale_adopt = _R6Inter("u_bom_tt")
            await conf_v2._adopt_existing(inter_stale_adopt)
            self.assertEqual(len(inter_stale_adopt.response.sent), 1)
            self.assertTrue(inter_stale_adopt.response.sent[0]["ephemeral"])

            # #25a: Empty {"1": []} hides timetable-only buttons in PersonalMenuView & MoreMenuView
            self.db.upsert_user("u_empty_ui", class_name="4A", cycle_days={"1": []})
            pers_v = PersonalMenuView(self.db, self.cooldowns, "u_empty_ui")
            self.assertEqual(len(pers_v.children), 1)  # Only Back button
            more_v = MoreMenuView(self.db, self.cooldowns, "u_empty_ui")
            more_labels = [getattr(c, "label", "") for c in more_v.children]
            self.assertFalse(any("生分享碼" in lbl or "匯出備份" in lbl for lbl in more_labels))

        asyncio.run(_run())

    def test_wave7_wave8_ui_embeds_setup_and_bot_regressions(self) -> None:
        from ui_embeds import build_setup_dashboard_embed
        from ui_setup_common import _sanitize_share_url, clamp_content, is_bot_dm

        # 1. ui_setup_common helpers
        self.assertTrue(is_bot_dm(types.SimpleNamespace(guild=None, channel=None)))
        self.assertFalse(is_bot_dm(types.SimpleNamespace(guild=object(), channel=None)))
        self.assertFalse(is_bot_dm(types.SimpleNamespace(guild=None, guild_id=123456, channel=None)))
        self.assertFalse(is_bot_dm(types.SimpleNamespace(guild=None, context=types.SimpleNamespace(dm_channel=False))))
        self.assertTrue(is_bot_dm(types.SimpleNamespace(guild=None, context=types.SimpleNamespace(dm_channel=True))))
        self.assertEqual(len(clamp_content("x" * 2500)), 2000)
        self.assertEqual(_sanitize_share_url("https://user@example.edu.hk"), "")
        self.assertEqual(_sanitize_share_url("https://example.edu.hk/a b"), "")
        self.assertEqual(_sanitize_share_url("https://example.edu.hk/bot"), "https://example.edu.hk/bot")

        # 2. ui_embeds snapshot banner precedence, >1024-char chunking, and pending electives status
        many_lessons = [
            {"period": p, "time": f"{7 + (p // 2):02d}:00-{7 + (p // 2):02d}:45", "subject": "VERY_LONG_SUBJECT_CODE_" + str(p), "teacher": "TEACHER_NAME_XYZ", "room": f"SPECIAL_ROOM_{p:02d}"}
            for p in range(1, 16)
        ]
        emb_snap = build_timetable_embed(
            {
                "kind": "single",
                "heading_prefix": "📅 今天",
                "relative_label": "今天",
                "sync_banner": {"calendar_mode": "snapshot", "has_live_ics": True, "live_ok": True, "cycle_days_count": 5, "event_ranges_count": 2},
                "info": {
                    "date": "2026-12-07",
                    "weekday": "週一",
                    "cycle_day": 1,
                    "is_compressed": False,
                    "is_exam": False,
                    "is_holiday": False,
                    "is_weekend": False,
                    "events": [],
                    "lessons": many_lessons,
                    "tip": "",
                    "synced_at_local": "2026-12-07 08:00 HKT",
                },
            },
            {"school": {"school_key": "snap-1", "calendar_mode": "snapshot"}, "student": {"homeroom": "R301"}, "bell_schedule": {"regular": {"afternoon_start_period": 16}}},
        )
        self.assertIn("校級不可變校曆快照", emb_snap.description or "")
        self.assertGreaterEqual(len(emb_snap.fields), 2)
        self.assertTrue(all(len(f.value) <= 1024 for f in emb_snap.fields))

        dash_pend = build_setup_dashboard_embed(
            {
                "class_name": "4A",
                "homeroom": "R301",
                "cycle_days": {"1": [{"period": 1, "subject": "ENG"}]},
                "electives_summary": "",
                "raw_class_template": {"elective_groups": {"Elective 1": [{"subject": "CHEM"}]}},
                "language": "en",
            },
            None,
        )
        self.assertIn("Pending selection", dash_pend.description or "")

        # 3. UploadTimetablePdfModal rejects invalid extension without burning cooldown
        async def _run() -> None:
            class _Resp:
                def __init__(self) -> None:
                    self.sent: list[dict] = []

                async def send_message(self, content: str = "", **kwargs) -> None:
                    self.sent.append({"content": content, **kwargs})

                def is_done(self) -> bool:
                    return False

            class _BadAtt:
                filename = "notes.docx"
                content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                size = 100

                async def read(self) -> bytes:
                    return b"docx"

            cd = CooldownManager()
            self.db.upsert_user("u_up_bad", class_name="4A")
            up_m = UploadTimetablePdfModal(self.db, cd, "u_up_bad")
            up_m.pdf_upload._values = [_BadAtt()]
            inter_bad = types.SimpleNamespace(user=types.SimpleNamespace(id="u_up_bad"), response=_Resp())
            await up_m.on_submit(inter_bad)
            self.assertEqual(len(inter_bad.response.sent), 1)
            self.assertEqual(cd.check_and_touch("u_up_bad", "pdf_parse", 12.0), 0.0)

            # 4. bot.py: publish_card_btn strips Simplified footer; dispatch_due_dm_pushes handles NotFound & _last_maint_ts separated
            client = TimetableBotClient(db=self.db, cooldowns=cd)
            self.assertEqual(client._last_maint_ts, 0.0)

            pub_emb = discord.Embed(title="TT")
            pub_emb.set_footer(text="📅 2026-12-07 · 🌐 ok · 下方下拉菜单可随时切换")
            pv = PersistentTimetableView(db=self.db, cooldowns=cd, owner_id="u_up_bad", lang="zh-Hans")
            inter_pub = types.SimpleNamespace(
                user=types.SimpleNamespace(id="u_up_bad"),
                message=types.SimpleNamespace(embeds=[pub_emb], flags=types.SimpleNamespace(ephemeral=True), interaction_metadata=None),
                response=_Resp(),
            )
            await pv.publish_card_btn.callback(inter_pub)
            sent_emb = inter_pub.response.sent[0]["embed"]
            self.assertNotIn("下方下拉菜单可随时切换", sent_emb.footer.text or "")

            # DM push NotFound auto-disables user instead of retrying forever
            self.db.upsert_school(
                school_key="nf-school",
                name="NF Example School",
                short_name="NFES",
                calendar_mode="weekly",
                cycle_length=5,
            )
            self.db.upsert_user("2009", school_key="nf-school", class_name="4A", cycle_days={"1": [{"period": 1, "subject": "ENG"}]})
            self.db.update_user_dm_push("2009", enabled=True, push_time="21:00")

            class _FakeMissing:
                async def send(self, content: str = "", *, embed: discord.Embed) -> None:
                    raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "Unknown User")

            hkt = timezone(timedelta(hours=8))
            with patch.object(client, "get_user", return_value=_FakeMissing()):
                st_nf = await client.dispatch_due_dm_pushes(now_dt=datetime(2026, 12, 7, 21, 5, tzinfo=hkt))
            self.assertEqual(st_nf["forbidden_disabled"], 1)
            self.assertFalse(self.db.get_user("2009")["dm_push_enabled"])
            await client.close()

        asyncio.run(_run())

    def test_wave9_ui_bot_dm_rollover_ephemeral_default_and_expired_routing(self) -> None:
        from ui_setup_common import is_bot_dm
        from ui_embeds import build_timetable_embed
        from bot import _msg_is_ephemeral

        # 1. discord.py 2.7.1 unset AppCommandContext (all three flags False) falls through cleanly
        unset_ctx = types.SimpleNamespace(guild=False, dm_channel=False, private_channel=False)
        self.assertTrue(is_bot_dm(types.SimpleNamespace(guild=None, guild_id=None, channel=None, context=unset_ctx)))
        self.assertFalse(is_bot_dm(types.SimpleNamespace(guild=object(), guild_id=123, channel=None, context=unset_ctx)))

        # 2. _msg_is_ephemeral defaults safely to private outside DMs when message is None
        self.assertTrue(_msg_is_ephemeral(types.SimpleNamespace(message=None, guild=object(), context=None)))
        self.assertFalse(_msg_is_ephemeral(types.SimpleNamespace(message=None, guild=None, guild_id=None, channel=None, context=None)))

        # 3. Error embed localizes '未知' -> 'Unknown' in English
        err_emb = build_timetable_embed({"kind": "error", "language": "en", "message": "Invalid", "synced_at_local": "未知"}, None)
        self.assertIn("Unknown", err_emb.footer.text or "")
        self.assertNotIn("未知", err_emb.footer.text or "")

        # 4. Midnight rollover DM push targets target_date + 1 (not current + 1)
        async def _run() -> None:
            client = TimetableBotClient(db=self.db, cooldowns=CooldownManager())
            self.db.upsert_school(school_key="w9-dm", name="W9 DM School", short_name="W9D", calendar_mode="weekly", cycle_length=5)
            self.db.upsert_user("3001", school_key="w9-dm", class_name="4A", cycle_days={"5": [{"period": 1, "subject": "FRI_SUBJ"}], "1": [{"period": 1, "subject": "MON_SUBJ"}]})
            self.db.update_user_dm_push("3001", enabled=True, push_time="23:55")
            sent_embeds: list[discord.Embed] = []

            class _FakeReceiver:
                async def send(self, content: str = "", *, embed: discord.Embed) -> None:
                    sent_embeds.append(embed)

            hkt = timezone(timedelta(hours=8))
            # 2026-12-12 00:05 HKT (Saturday) -> target_date=2026-12-11 (Friday) -> tomorrow=2026-12-12 (Saturday, rest day!)
            with patch.object(client, "get_user", return_value=_FakeReceiver()):
                st_sat = await client.dispatch_due_dm_pushes(now_dt=datetime(2026, 12, 12, 0, 5, tzinfo=hkt))
            self.assertEqual(st_sat["sent"], 0)
            self.assertEqual(st_sat["skipped"], 1)

            # Reset & check 2026-12-11 00:05 HKT (Friday) -> target_date=2026-12-10 (Thu) -> tomorrow=2026-12-11 (Friday!)
            with self.db._lock:
                self.db._conn.execute("UPDATE users SET dm_last_pushed_date = '' WHERE discord_user_id = '3001'")
                self.db._conn.commit()
            with patch.object(client, "get_user", return_value=_FakeReceiver()):
                st_fri = await client.dispatch_due_dm_pushes(now_dt=datetime(2026, 12, 11, 0, 5, tzinfo=hkt))
            self.assertEqual(st_fri["sent"], 1)
            self.assertIn("2026-12-11", sent_embeds[0].footer.text or "")

            # 5. Expired /class panel revives into ClassAdminDashboardView (not /setup!)
            edits: list[dict] = []

            class _ExpResp:
                def is_done(self) -> bool:
                    return False

                async def edit_message(self, **kwargs) -> None:
                    edits.append(kwargs)

            exp_msg = types.SimpleNamespace(
                id=999,
                embeds=[types.SimpleNamespace(title="🏫 B2C2B 班別同步控制台")],
                content="",
                components=[object()],
                flags=types.SimpleNamespace(ephemeral=True),
                interaction_metadata=None,
            )
            exp_inter = types.SimpleNamespace(
                type=discord.InteractionType.component,
                user=types.SimpleNamespace(id="3001"),
                data={"custom_id": "expired_cls_btn", "component_type": 2},
                message=exp_msg,
                guild=object(),
                locale="zh-TW",
                response=_ExpResp(),
            )
            await client.on_interaction(exp_inter)
            self.assertEqual(len(edits), 1)
            self.assertIn("班別同步控制台", edits[0]["content"])
            await client.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
