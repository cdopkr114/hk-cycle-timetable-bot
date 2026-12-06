import asyncio
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord

from bot import PersistentTimetableView, TimetableBotClient, _check_card_owner
from db import CooldownManager, TimetableDB
from hk_holidays import BELL_PRESETS, get_default_bell_schedule
from ui_embeds import build_timetable_embed
from ui_setup import (
    CalendarMenuView,
    CalibrationModal,
    CalibrationView,
    CustomBellModal,
    ElectivePickerView,
    OfflineCalendarModal,
    SetupDashboardView,
    UploadTimetablePdfModal,
    WebsiteIcsModal,
    apply_demo_profile,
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
            self.assertEqual(cids, {"hk_tt:mode_select", "hk_tt:quick_calibrate", "hk_tt:publish_card"})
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
            self.assertEqual(cids_off, {"hk_tt:mode_select", "hk_tt:quick_calibrate"})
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

            # 2. All 3 slash commands enable Discord User Install + all contexts
            cmds = {c.name: c for c in client.tree.get_commands()}
            for name in ("setup", "timetable", "calibrate"):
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


if __name__ == "__main__":
    unittest.main()
