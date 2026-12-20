import ast
import asyncio
import json
import re
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord

from bot import TimetableBotClient, TimetableTranslator
from class_sync_service import (
    CLASS_PACK_SCHEMA_VERSION,
    export_class_pack_json,
    get_class_deployment_metrics,
    import_class_pack_json,
    join_managed_class,
    leave_managed_class_keep_personal,
    publish_class_calibration,
    publish_class_from_manager,
)
from db import CooldownManager, TimetableDB
from hk_holidays import get_default_bell_schedule
from schedule_engine import build_user_schedule_payload
from ui_class_admin import (
    ClassAdminDashboardView,
    ClassCalibrationModal,
    ClassPublishNoteModal,
    ConfirmDisbandClassView,
    ImportClassPackModal,
    JoinClassCodeModal,
    resolve_class_console_state,
)
from ui_embeds import build_class_admin_embed, build_setup_dashboard_embed, build_timetable_embed
from ui_setup import ShareCodeRedeemModal

REPO_ROOT = Path(__file__).resolve().parent.parent
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _sample_template(core_p2_subject: str = "ENG") -> dict:
    return {
        "class_name": "4A",
        "homeroom": "R301",
        "cycle_length": 6,
        "bell_schedule": get_default_bell_schedule("hk_7p"),
        "bell_from_source": True,
        "elective_groups": {
            "Elective 1": [
                {"subject": "CHEM", "teacher": "T05", "room": "C.LAB"},
                {"subject": "PHY", "teacher": "T09", "room": "P.LAB"},
                {"subject": "BIO", "teacher": "T12", "room": "B.LAB"},
            ]
        },
        "grid": {
            "1": [
                {"period": 1, "subject": "Elective 1", "room_override": {"CHEM": "R302"}},
                {"period": 2, "subject": core_p2_subject, "teacher": "T02", "room": "R301"},
            ],
            "2": [
                {"period": 1, "subject": "Elective 1"},
                {"period": 2, "subject": "CHIN", "teacher": "T01", "room": "R301"},
            ],
        },
        "day_tips": {},
    }


def _assert_no_cjk(text: str | None, label: str) -> None:
    if text:
        hit = CJK_RE.search(text)
        if hit:
            raise AssertionError(f"CJK leak in {label}: {text!r}")


class _MockResp:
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

    def is_done(self) -> bool:
        return self.deferred or bool(self.sent) or bool(self.edits)


class _MockInter:
    def __init__(self, uid: str, *, guild: object | None = None) -> None:
        self.user = types.SimpleNamespace(id=uid)
        self.guild = guild
        self.channel = None
        self.message = object()
        self.response = _MockResp()

    async def edit_original_response(self, **kwargs) -> None:
        self.response.edits.append(kwargs)


class TestB2C2BSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "b2c2b_test.db"
        self.db = TimetableDB(self.db_path)
        self.cooldowns = CooldownManager()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _seed_manager(self, uid: str = "mgr_1") -> None:
        self.db.upsert_school(
            school_key="offline-ess-b2c2b",
            name="Example Secondary School",
            short_name="ESS",
            calendar_mode="offline",
            cycle_length=6,
            offline_config={
                "cycle_length": 6,
                "anchor_date": "2026-09-01",
                "anchor_day": 1,
                "use_hk_holidays": True,
                "school_weekdays": [0, 1, 2, 3, 4],
                "holidays": [],
                "exams": [],
                "compressed": [],
            },
        )
        from ui_setup import apply_template_to_user

        apply_template_to_user(self.db, uid, _sample_template(), school_key="offline-ess-b2c2b")

    def test_core_modules_have_zero_discord_imports(self) -> None:
        core_files = [
            "class_sync_service.py",
            "schedule_engine.py",
            "db.py",
            "timetable_parser.py",
            "calendar_parser.py",
            "ics_utils.py",
            "hk_holidays.py",
            "i18n.py",
        ]
        for fname in core_files:
            src = (REPO_ROOT / fname).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=fname)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name == "discord" or alias.name.startswith("discord."),
                            f"Core module {fname} must not import {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(
                        node.module == "discord" or node.module.startswith("discord."),
                        f"Core module {fname} must not import from {node.module}",
                    )

    def test_full_b2c2b_lifecycle_elective_preservation_calibration_and_metrics(self) -> None:
        self._seed_manager("mgr_1")
        pub1 = publish_class_from_manager(self.db, "mgr_1", change_note="Initial 4A timetable")
        self.assertTrue(pub1["created"])
        cls = pub1["class"]
        cid = cls["class_id"]
        self.assertTrue(cls["join_code"].startswith("CLS-"))
        self.assertEqual(cls["version"], 1)

        # 3 students join with different electives, custom tips, and languages
        from ui_setup import ElectivePickerView

        async def _join_and_pick() -> None:
            # stu_a joins via ShareCodeRedeemModal
            modal = ShareCodeRedeemModal(self.db, self.cooldowns, "stu_a")
            modal.code_input._value = cls["join_code"]
            inter_a = _MockInter("stu_a")
            await modal.on_submit(inter_a)
            self.assertIsInstance(inter_a.response.edits[-1]["view"], ElectivePickerView)
            picker_a = inter_a.response.edits[-1]["view"]
            picker_a.selected["Elective 1"] = "CHEM"
            await picker_a.confirm_btn.callback(_MockInter("stu_a"))
            self.db.upsert_user("stu_a", day_tips={"1": "Bring my lab coat"}, language="zh-Hant")

            # stu_b joins via join_managed_class and picks PHY
            res_b = join_managed_class(self.db, "stu_b", cls["join_code"])
            self.assertIsNotNone(res_b)
            picker_b = ElectivePickerView(self.db, "stu_b", res_b["template"], self.cooldowns)
            picker_b.selected["Elective 1"] = "PHY"
            await picker_b.confirm_btn.callback(_MockInter("stu_b"))
            self.db.upsert_user("stu_b", day_tips={"1": "带物理笔记本"}, language="zh-Hans")

            # stu_c joins, picks BIO, and sets explicit personal calibration override
            res_c = join_managed_class(self.db, "stu_c", cls["join_code"])
            self.assertIsNotNone(res_c)
            picker_c = ElectivePickerView(self.db, "stu_c", res_c["template"], self.cooldowns)
            picker_c.selected["Elective 1"] = "BIO"
            await picker_c.confirm_btn.callback(_MockInter("stu_c"))
            self.db.update_user_language("stu_c", "en")
            self.db.update_user_calibration(
                "stu_c",
                {"anchor_date": "2026-09-02", "anchor_day": 5, "cycle_length": 6},
                source="personal",
            )

        asyncio.run(_join_and_pick())

        # Aggregate metrics expose zero student IDs/PII
        metrics1 = get_class_deployment_metrics(self.db, cid)
        self.assertIsNotNone(metrics1)
        self.assertEqual(metrics1["active_members"], 4)
        self.assertEqual(metrics1["avoided_duplicate_setups"], 3)
        self.assertEqual(metrics1["total_joins"], 4)
        dumped_metrics = json.dumps(metrics1)
        for uid in ("mgr_1", "stu_a", "stu_b", "stu_c"):
            self.assertNotIn(uid, dumped_metrics)

        # Manager updates core lesson P2 (ENG -> MATH) & bell schedule, publishes v2
        new_tpl = _sample_template(core_p2_subject="MATH")
        new_bell = get_default_bell_schedule("hk_8p")
        self.db.upsert_user("mgr_1", raw_class_template=new_tpl, bell_schedule=new_bell)
        pub2 = publish_class_from_manager(self.db, "mgr_1", class_id=cid, change_note="Day 1 P2 changed to MATH")
        self.assertFalse(pub2["created"])
        self.assertEqual(pub2["class"]["version"], 2)
        self.assertEqual(pub2["synced_members"], 4)

        # All 3 students see MATH + hk_8p bell while retaining their own electives, custom tips, and languages
        u_a = self.db.get_user("stu_a")
        u_b = self.db.get_user("stu_b")
        u_c = self.db.get_user("stu_c")
        self.assertEqual(u_a["cycle_days"]["1"][0]["subject"], "CHEM")
        self.assertEqual(u_a["cycle_days"]["1"][0]["room"], "R302")  # Special override kept!
        self.assertEqual(u_a["cycle_days"]["1"][1]["subject"], "MATH")
        self.assertEqual(u_a["day_tips"]["1"], "Bring my lab coat")
        self.assertEqual(u_a["bell_schedule"]["regular"]["periods"]["8"], new_bell["regular"]["periods"]["8"])

        self.assertEqual(u_b["cycle_days"]["1"][0]["subject"], "PHY")
        self.assertEqual(u_b["cycle_days"]["1"][1]["subject"], "MATH")
        self.assertEqual(u_b["day_tips"]["1"], "带物理笔记本")
        self.assertEqual(u_b["language"], "zh-Hans")

        self.assertEqual(u_c["cycle_days"]["1"][0]["subject"], "BIO")
        self.assertEqual(u_c["cycle_days"]["1"][1]["subject"], "MATH")
        self.assertEqual(u_c["language"], "en")

        # Manager broadcasts class-wide typhoon calibration (v3)
        cal_res = publish_class_calibration(
            self.db,
            "mgr_1",
            cid,
            {"anchor_date": "2026-09-03", "anchor_day": 4, "cycle_length": 6, "suspended_dates": ["2026-09-02"]},
        )
        self.assertEqual(cal_res["class"]["version"], 3)
        self.assertEqual(cal_res["preserved_personal_cal"], 1)  # stu_c protected!

        self.assertEqual(self.db.get_user("stu_a")["calibration"]["anchor_day"], 4)
        self.assertEqual(self.db.get_user("stu_a")["calibration_source"], "class")
        self.assertEqual(self.db.get_user("stu_c")["calibration"]["anchor_day"], 5)
        self.assertEqual(self.db.get_user("stu_c")["calibration_source"], "personal")

        # Student queries /timetable -> anonymous query_count increments + card shows v3 badge & note
        hkt = timezone(timedelta(hours=8))
        payload_a, cfg_a = build_user_schedule_payload(
            self.db, "stu_a", mode="next_school", custom="2026-09-03", now_dt=datetime(2026, 9, 3, 8, 0, tzinfo=hkt)
        )
        self.assertEqual(payload_a["info"]["cycle_day"], 4)
        self.assertTrue(payload_a["class_sync"]["calibration_from_class"])
        emb_a = build_timetable_embed(payload_a, cfg_a)
        self.assertIn("v3", emb_a.description or "")
        self.assertIn("班別統一校準", emb_a.description or "")
        self.assertEqual(get_class_deployment_metrics(self.db, cid)["query_count"], 1)

        # Lazy self-healing sync works if synced_class_version lags behind cls["version"]
        with self.db._lock:
            self.db._conn.execute("UPDATE users SET synced_class_version = 1 WHERE discord_user_id = 'stu_b'")
            self.db._conn.commit()
        build_user_schedule_payload(
            self.db, "stu_b", mode="next_school", custom="2026-09-03", now_dt=datetime(2026, 9, 3, 8, 0, tzinfo=hkt)
        )
        self.assertEqual(self.db.get_user("stu_b")["synced_class_version"], 3)

        # /setup dashboard embed shows Class Sync line
        dash_emb = build_setup_dashboard_embed(self.db.get_user("stu_a"), self.db.get_school("offline-ess-b2c2b"))
        self.assertIn(cid, dash_emb.description or "")

    def test_authorization_join_code_rotation_class_pack_and_safe_disband(self) -> None:
        self._seed_manager("mgr_2")
        pub = publish_class_from_manager(self.db, "mgr_2", change_note="v1")
        cid = pub["class"]["class_id"]
        old_code = pub["class"]["join_code"]
        join_managed_class(self.db, "member_1", old_code)

        # Non-manager blocked on all B-side mutations & export
        with self.assertRaises(PermissionError):
            publish_class_from_manager(self.db, "member_1", class_id=cid, change_note="evil")
        with self.assertRaises(PermissionError):
            publish_class_calibration(self.db, "member_1", cid, None)
        with self.assertRaises(PermissionError):
            export_class_pack_json(self.db, cid, "member_1")
        self.assertIsNone(self.db.rotate_managed_class_join_code(cid, "member_1"))
        self.assertIsNone(self.db.disband_managed_class(cid, "member_1"))

        # Join code rotation disconnects old code while keeping existing members synced
        rotated = self.db.rotate_managed_class_join_code(cid, "mgr_2")
        self.assertIsNotNone(rotated)
        self.assertNotEqual(rotated["join_code"], old_code)
        self.assertIsNone(join_managed_class(self.db, "late_stu", old_code))
        self.assertEqual(self.db.get_user("member_1")["managed_class_id"], cid)

        # Portable b2c2b_class_pack_v1 export contains zero PII and round-trips cleanly
        raw_pack = export_class_pack_json(self.db, cid, "mgr_2")
        self.assertNotIn("mgr_2", raw_pack)
        self.assertNotIn("member_1", raw_pack)
        pack_obj = json.loads(raw_pack)
        self.assertEqual(pack_obj["schema_version"], CLASS_PACK_SCHEMA_VERSION)

        # Reject private/non-https URLs in imported packs (SSRF protection)
        bad_pack = json.loads(raw_pack)
        bad_pack["school"]["cycle_ics_url"] = "http://127.0.0.1/secret.ics"
        with self.assertRaises(ValueError):
            import_class_pack_json(self.db, "mgr_3", json.dumps(bad_pack))

        imported = import_class_pack_json(self.db, "mgr_3", raw_pack)
        self.assertTrue(imported["class"]["join_code"].startswith("CLS-"))
        self.assertEqual(get_class_deployment_metrics(self.db, imported["class"]["class_id"])["active_members"], 1)

        # Member leaving keeps personal timetable intact
        self.assertTrue(leave_managed_class_keep_personal(self.db, "member_1"))
        self.assertEqual(self.db.get_user("member_1")["managed_class_id"], "")
        self.assertTrue(any((self.db.get_user("member_1")["cycle_days"] or {}).values()))

        # Re-join then delete manager account -> detaches member without deleting member's timetable!
        join_managed_class(self.db, "member_1", rotated["join_code"])
        del_stats = self.db.delete_user_data("mgr_2")
        self.assertEqual(del_stats["deleted_managed_classes"], 1)
        m_after = self.db.get_user("member_1")
        self.assertIsNotNone(m_after)
        self.assertEqual(m_after["managed_class_id"], "")
        self.assertTrue(any((m_after["cycle_days"] or {}).values()))

    def test_class_slash_command_trilingual_ui_and_modals(self) -> None:
        self._seed_manager("mgr_en")
        self.db.update_user_language("mgr_en", "en")

        async def _run() -> None:
            client = TimetableBotClient(db=self.db, cooldowns=self.cooldowns, dev_guild_id=None)
            translator = TimetableTranslator()
            await client.tree.set_translator(translator)

            cmds = {c.name: c for c in client.tree.get_commands()}
            self.assertIn("class", cmds)
            cmd = cmds["class"]
            self.assertTrue(cmd.allowed_installs and cmd.allowed_installs.user and cmd.allowed_installs.guild)
            self.assertTrue(
                cmd.allowed_contexts
                and cmd.allowed_contexts.guild
                and cmd.allowed_contexts.dm_channel
                and cmd.allowed_contexts.private_channel
            )
            payload = await cmd.get_translated_payload(client.tree, translator)
            desc_locs = payload.get("description_localizations") or {}
            for loc in ("en-US", "en-GB", "zh-CN", "zh-TW"):
                self.assertIn(loc, desc_locs)
            _assert_no_cjk(desc_locs["en-US"], "/class.en-US")
            self.assertLessEqual(len(desc_locs["en-US"]), 100)

            # None role EN UI
            role_n, met_n = resolve_class_console_state(self.db, "mgr_en")
            self.assertEqual(role_n, "none")
            emb_n = build_class_admin_embed(met_n, role=role_n, lang="en")
            _assert_no_cjk(emb_n.title, "none.title")
            _assert_no_cjk(emb_n.description, "none.desc")
            v_n = ClassAdminDashboardView(self.db, self.cooldowns, "mgr_en")
            for c in v_n.children:
                _assert_no_cjk(getattr(c, "label", ""), "none.btn")

            # Publish via ClassPublishNoteModal -> Manager EN UI
            pub_m = ClassPublishNoteModal(self.db, self.cooldowns, "mgr_en", class_id=None)
            pub_m.note_input._value = "Initial English class timetable"
            inter_pub = _MockInter("mgr_en")
            await pub_m.on_submit(inter_pub)
            role_m, met_m = resolve_class_console_state(self.db, "mgr_en")
            self.assertEqual(role_m, "manager")
            emb_m = build_class_admin_embed(met_m, role=role_m, lang="en")
            _assert_no_cjk(emb_m.title, "mgr.title")
            _assert_no_cjk(emb_m.description, "mgr.desc")
            for f in emb_m.fields:
                _assert_no_cjk(f.name, "mgr.field.name")
                _assert_no_cjk(f.value, "mgr.field.val")
            v_m = ClassAdminDashboardView(self.db, self.cooldowns, "mgr_en")
            for c in v_m.children:
                _assert_no_cjk(getattr(c, "label", ""), "mgr.btn")

            # ClassCalibrationModal EN check + broadcast
            cal_m = ClassCalibrationModal(self.db, self.cooldowns, "mgr_en", met_m["class_id"])
            cal_m.actual_input._value = "Day 2"
            cal_m.anchor_date._value = "2026-09-04"
            await cal_m.on_submit(_MockInter("mgr_en"))
            self.assertEqual(get_class_deployment_metrics(self.db, met_m["class_id"])["version"], 2)

            # Member joins via JoinClassCodeModal -> Member EN UI
            self.db.upsert_user("mem_en", language="en")
            jm = JoinClassCodeModal(self.db, self.cooldowns, "mem_en")
            jm.code_input._value = met_m["join_code"]
            await jm.on_submit(_MockInter("mem_en"))
            role_s, met_s = resolve_class_console_state(self.db, "mem_en")
            self.assertEqual(role_s, "member")
            emb_s = build_class_admin_embed(met_s, role=role_s, lang="en")
            _assert_no_cjk(emb_s.title, "mem.title")
            _assert_no_cjk(emb_s.description, "mem.desc")

            # ConfirmDisbandClassView safely detaches members
            dis_v = ConfirmDisbandClassView(self.db, self.cooldowns, "mgr_en", met_m["class_id"])
            await dis_v.confirm_btn.callback(_MockInter("mgr_en"))
            self.assertEqual(self.db.get_user("mem_en")["managed_class_id"], "")

            await client.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
