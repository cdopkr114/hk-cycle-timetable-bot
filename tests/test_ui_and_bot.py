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

            self.assertEqual(inter_guild.response.defer_calls, [(True, True)])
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

            self.assertEqual(inter_dm.response.defer_calls, [(False, True)])
            self.assertEqual(len(inter_dm.followup.sent_calls), 1)
            fb_call = inter_dm.followup.sent_calls[0]
            self.assertFalse(fb_call["ephemeral"])
            self.assertIn("✅", fb_call["content"])
            self.assertIsInstance(fb_call["view"], SetupDashboardView)
            self.assertIsNotNone(fb_call.get("embed"))
            self.assertIsNotNone(fb_call.get("view"))

            # 3. CalendarMenuView._on_refresh also uses thinking defer(ephemeral=True, thinking=True)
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

            self.assertEqual(inter_refresh.response.defer_calls, [(True, True)])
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

            self.assertEqual(inter_pdf.response.defer_calls, [(True, True)])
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

            self.assertEqual(inter_json.response.defer_calls, [(False, True)])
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
            await redeem_m.on_submit(_SimpleInter("u_mate"))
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


if __name__ == "__main__":
    unittest.main()
