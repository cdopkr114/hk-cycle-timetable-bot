"""Round 5 regression tests: PBC-01..PBC-12 (bot, timetable_parser, ui_embeds)."""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot import (
    PersistentTimetableSelect,
    QuickLookupModal,
    TimetableBotClient,
    _edit_or_followup_timetable,
)
from class_sync_service import join_managed_class, publish_class_from_manager
from db import CooldownManager, TimetableDB
from schedule_engine import get_tz
from timetable_parser import (
    _parse_elective_legend_table,
    _parse_lesson_cell,
    parse_bell_periods_text,
    parse_timetable_tables,
)
from ui_embeds import build_setup_dashboard_embed, build_timetable_embed
from ui_setup import ConfirmDeleteView, apply_template_to_user


class _FakeResponse:
    def __init__(self, *, delay_done: bool = False) -> None:
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self._done = False
        self._delay_done = delay_done

    def is_done(self) -> bool:
        return self._done

    async def send_message(self, content=None, **kw):
        self.sent.append({"content": content, **kw})
        self._done = True

    async def edit_message(self, content=None, **kw):
        if self._delay_done:
            await asyncio.sleep(0.02)
        self.edits.append({"content": content, **kw})
        self._done = True

    async def defer(self, **kw):
        self._done = True


class _FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, **kw):
        if "view" in kw and kw["view"] is None:
            raise TypeError("expected view parameter to be of type View or LayoutView, not NoneType")
        self.sent.append(kw)


class Round5ParserBotEmbedsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.cd = CooldownManager()

    def test_pbc01_one_shot_confirm_does_not_trigger_duplicate_expired_edit(self) -> None:
        async def _run() -> None:
            self.db.upsert_user("101", class_name="4A")
            client = TimetableBotClient(db=self.db, cooldowns=self.cd)
            view = ConfirmDeleteView(self.db, self.cd, "101")
            resp = _FakeResponse(delay_done=True)
            inter = SimpleNamespace(
                id=999001,
                type=discord.InteractionType.component,
                user=SimpleNamespace(id=101),
                data={"custom_id": "confirm_btn", "component_type": 2},
                message=SimpleNamespace(id=555, flags=SimpleNamespace(ephemeral=True), embeds=[], content="", components=[1]),
                guild_id=12345,
                channel=None,
                response=resp,
                locale=None,
            )
            t1 = asyncio.create_task(view.confirm_delete_btn.callback(inter))
            await asyncio.sleep(0)
            t2 = asyncio.create_task(client.on_interaction(inter))
            await asyncio.gather(t1, t2)
            self.assertEqual(len(resp.edits), 1)
            self.assertNotIn("超時", str(resp.edits[0].get("content") or ""))

        asyncio.run(_run())

    def test_pbc02_edit_or_followup_omits_none_view_on_fallback(self) -> None:
        async def _run() -> None:
            followup = _FakeFollowup()

            async def _fail_edit(**kw):
                raise discord.HTTPException(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")

            inter = SimpleNamespace(edit_original_response=_fail_edit, followup=followup)
            await _edit_or_followup_timetable(inter, embed=discord.Embed(title="x"), view=None, ephemeral=True)
            self.assertEqual(len(followup.sent), 1)
            self.assertNotIn("view", followup.sent[0])
            self.assertTrue(followup.sent[0]["ephemeral"])

        asyncio.run(_run())

    def test_pbc03_and_pbc08_quick_lookup_and_select_ephemeral_fallback_and_unconfigured(self) -> None:
        async def _run() -> None:
            # Missing message/flags in guild -> must stay ephemeral=True and unconfigured omits view
            modal = QuickLookupModal(self.db, self.cd, "501")
            modal.query_input._value = "Day 1"
            followup = _FakeFollowup()

            async def _fail_edit(**kw):
                raise discord.HTTPException(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")

            inter = SimpleNamespace(
                user=SimpleNamespace(id=501),
                guild_id=98765,
                channel=None,
                message=None,
                response=_FakeResponse(),
                edit_original_response=_fail_edit,
                followup=followup,
            )
            await modal.on_submit(inter)
            self.assertEqual(len(followup.sent), 1)
            self.assertTrue(followup.sent[0]["ephemeral"])
            self.assertNotIn("view", followup.sent[0])

            # Select on unconfigured user also passes view=None
            sel = PersistentTimetableSelect(db=self.db, cooldowns=self.cd, owner_id="501")
            sel._values = ["today"]
            edited: list[dict] = []

            async def _ok_edit(**kw):
                edited.append(kw)

            sel_inter = SimpleNamespace(
                user=SimpleNamespace(id=501),
                guild_id=98765,
                channel=None,
                message=SimpleNamespace(flags=SimpleNamespace(ephemeral=True)),
                data={"values": ["today"]},
                response=_FakeResponse(),
                edit_original_response=_ok_edit,
                followup=_FakeFollowup(),
            )
            await sel.callback(sel_inter)
            self.assertEqual(len(edited), 1)
            self.assertIsNone(edited[0]["view"])

        asyncio.run(_run())

    def test_pbc04_blank_unlabelled_recess_row_does_not_poison_bell_or_shift_periods(self) -> None:
        tbl_explicit = [
            ["Period", "Time", "Day 1", "Day 2", "Day 3"],
            ["1", "08:30-09:15", "CHIN", "ENG", "MATH"],
            ["", "09:15-09:30", "", "", ""],
            ["2", "09:30-10:15", "CHEM", "PHY", "BIO"],
        ]
        res1 = parse_timetable_tables([tbl_explicit])
        self.assertTrue(res1["ok"], res1.get("error"))
        self.assertEqual(res1["template"]["bell_schedule"]["regular"]["periods"]["2"], "09:30-10:15")

        tbl_time_only = [
            ["Time", "Day 1", "Day 2", "Day 3"],
            ["08:30-09:15", "CHIN", "ENG", "MATH"],
            ["09:15-09:30", "", "", ""],
            ["09:30-10:15", "CHEM", "PHY", "BIO"],
        ]
        res2 = parse_timetable_tables([tbl_time_only])
        self.assertTrue(res2["ok"], res2.get("error"))
        self.assertEqual([l["period"] for l in res2["template"]["grid"]["1"]], [1, 2])
        self.assertEqual(res2["template"]["grid"]["1"][1]["subject"], "CHEM")

    def test_pbc05_two_line_split_period_with_end_time_and_teacher_room(self) -> None:
        tbl = [
            ["Period", "Day 1", "Day 2", "Day 3"],
            ["P1 08:30", "CHEM", "ENG", "MATH"],
            ["09:15", "T05\nC.LAB", "T02\nR301", "T03\nR302"],
            ["P2 09:20-10:05", "CHIN", "PHY", "BIO"],
        ]
        res = parse_timetable_tables([tbl])
        self.assertTrue(res["ok"], res.get("error"))
        self.assertTrue(res["template"]["bell_from_source"])
        self.assertEqual(res["template"]["bell_schedule"]["regular"]["periods"]["1"], "08:30-09:15")
        d1_p1 = res["template"]["grid"]["1"][0]
        self.assertEqual((d1_p1["subject"], d1_p1["teacher"], d1_p1["room"]), ("CHEM", "T05", "C.LAB"))

    def test_pbc06_continuation_header_with_assembly_row_and_week_ab(self) -> None:
        p1 = [
            ["Period", "Day 1", "Day 2", "Day 3", "Day 4", "Day 5"],
            ["P1 08:30-09:15", "CHIN", "ENG", "MATH", "CHEM", "PHY"],
        ]
        p2 = [
            ["Period", "Day 6", "Day 7"],
            ["Morning Assembly", "", ""],
            ["P1 08:30-09:15", "BIO", "ICT"],
        ]
        res_day7 = parse_timetable_tables([p1, p2])
        self.assertTrue(res_day7["ok"], res_day7.get("error"))
        self.assertEqual(res_day7["template"]["cycle_length"], 7)
        self.assertIn("7", res_day7["template"]["grid"])

        w1 = [
            ["Period", "Week A Mon", "Week A Tue", "Week A Wed", "Week A Thu", "Week A Fri", "Week B Mon", "Week B Tue", "Week B Wed"],
            ["P1 08:30-09:15", "CHIN", "ENG", "MATH", "CHEM", "PHY", "BIO", "ICT", "CHIS"],
        ]
        w2 = [
            ["Period", "Week B Thu", "Week B Fri"],
            ["P1 08:30-09:15", "PE", "VA"],
        ]
        res_wab = parse_timetable_tables([w1, w2])
        self.assertTrue(res_wab["ok"], res_wab.get("error"))
        self.assertEqual(res_wab["template"]["cycle_length"], 10)
        self.assertIn("10", res_wab["template"]["grid"])

    def test_pbc07_elective_legend_horizontal_multiline_colon_and_two_col_chinese(self) -> None:
        horiz = [
            ["Elective 1", "Elective 2"],
            ["CHEM (T05 / C.LAB)\nBIO (T09 / B.LAB)", "ICT (T06 / R402)\nECON (T12 / R305)"],
        ]
        g_h = _parse_elective_legend_table(horiz)
        self.assertEqual({o["subject"] for o in g_h.get("Elective 1", [])}, {"CHEM", "BIO"})
        self.assertEqual({o["subject"] for o in g_h.get("Elective 2", [])}, {"ICT", "ECON"})

        colon_ml = [["Elective 1: CHEM (T05 / C.LAB)\nPHY (T08 / P.LAB)"]]
        g_c = _parse_elective_legend_table(colon_ml)
        self.assertEqual([(o["subject"], o["teacher"], o["room"]) for o in g_c.get("Elective 1", [])], [
            ("CHEM", "T05", "C.LAB"), ("PHY", "T08", "P.LAB"),
        ])

        zh_two = [["選修 1", "化學 陳老師 C.LAB"]]
        g_z = _parse_elective_legend_table(zh_two)
        opts_z = next(iter(g_z.values()))
        self.assertEqual(opts_z[0]["subject"], "化學")
        self.assertEqual(opts_z[0]["teacher"], "陳老師")
        self.assertEqual(opts_z[0]["room"], "C.LAB")

    def test_pbc09_dm_push_does_not_skip_when_lazy_class_sync_updates_version(self) -> None:
        async def _run() -> None:
            self.db.upsert_school(
                school_key="off-dm", name="DM Sec", calendar_mode="offline", cycle_length=6,
                offline_config={"cycle_length": 6, "anchor_date": "2026-09-01", "anchor_day": 1, "use_hk_holidays": False},
            )
            tpl = {
                "class_name": "4A", "homeroom": "401", "cycle_length": 6,
                "grid": {str(i): [{"period": 1, "subject": "CHIN", "room": "401", "teacher": "T1"}] for i in range(1, 7)},
            }
            apply_template_to_user(self.db, "100", tpl, school_key="off-dm")
            cls = publish_class_from_manager(self.db, "100")["class"]
            join_managed_class(self.db, "200", cls["join_code"])
            self.db.update_user_dm_push("200", enabled=True, push_time="21:00")
            # Bump class version without pre-syncing member 200
            self.db.update_managed_class(cls["class_id"], "100", last_change_note="v2", bump_version=True)

            client = TimetableBotClient(db=self.db, cooldowns=self.cd)
            fake_dm_user = SimpleNamespace(send=AsyncMock())
            with patch.object(client, "get_user", return_value=fake_dm_user), \
                 patch.object(client, "is_closed", return_value=False):
                stats = await client.dispatch_due_dm_pushes(
                    now_dt=datetime(2026, 9, 1, 21, 5, tzinfo=get_tz())
                )
            self.assertEqual(stats["sent"], 1)
            self.assertEqual(fake_dm_user.send.await_count, 1)

        asyncio.run(_run())

    def test_pbc10_parse_bell_periods_text_rollover_and_prefixes(self) -> None:
        self.assertEqual(
            parse_bell_periods_text("08:30-09:15\n12:05-12:50\n1:40-2:25"),
            {"1": "08:30-09:15", "2": "12:05-12:50", "3": "13:40-14:25"},
        )
        self.assertEqual(
            parse_bell_periods_text("P1 (08:30-09:15)\nP2 (09:30-10:15)\nP6 (14:00-14:45)"),
            {"1": "08:30-09:15", "2": "09:30-10:15", "6": "14:00-14:45"},
        )
        self.assertEqual(
            parse_bell_periods_text("P1 08:30-09:15\nP6 下午 1:40-2:25"),
            {"1": "08:30-09:15", "6": "13:40-14:25"},
        )

    def test_pbc11_lesson_cell_handles_rm_and_venue_labels(self) -> None:
        c1 = _parse_lesson_cell("CHEM\nRm: C.LAB\nT05", elective_group_keys=set())
        c2 = _parse_lesson_cell("CHEM\nVenue: C.LAB\nT05", elective_group_keys=set())
        c3 = _parse_lesson_cell("CHEM\nRM 302\nT05", elective_group_keys=set())
        assert c1 and c2 and c3
        self.assertEqual((c1["teacher"], c1["room"]), ("T05", "C.LAB"))
        self.assertEqual((c2["teacher"], c2["room"]), ("T05", "C.LAB"))
        self.assertEqual((c3["teacher"], c3["room"]), ("T05", "302"))

    def test_pbc12_zh_hans_converts_room_teacher_and_dashboard_school_name(self) -> None:
        cfg = {
            "language": "zh-Hans",
            "student": {"class_name": "4A", "homeroom": "401"},
            "school": {"name": "香港示例啟明中學", "short_name": "ESS", "calendar_mode": "offline", "cycle_length": 6},
            "subjects": {},
        }
        payload = {
            "kind": "single",
            "language": "zh-Hans",
            "school_name": "香港示例啟明中學",
            "calendar_mode": "offline",
            "info": {
                "date": "2026-09-07",
                "weekday": "周一",
                "cycle_day": 1,
                "is_weekend": False,
                "is_holiday": False,
                "is_exam": False,
                "is_compressed": False,
                "events": [],
                "lessons": [{"period": 1, "time": "08:30-09:15", "subject": "CHEM", "teacher": "陳老師", "room": "化學實驗室"}],
                "tip": "",
            },
        }
        emb = build_timetable_embed(payload, cfg)
        body = (emb.description or "") + " ".join(f.value for f in emb.fields)
        self.assertIn("化学实验室", body)
        self.assertIn("陈老师", body)
        self.assertNotIn("化學實驗室", body)

        dash = build_setup_dashboard_embed(
            {"language": "zh-Hans", "school_key": "s1", "class_name": "4A", "homeroom": "401", "cycle_days": {"1": [{"period": 1, "subject": "CHIN"}]}},
            {"school_key": "s1", "name": "香港示例啟明中學", "short_name": "ESS", "calendar_mode": "offline", "cycle_length": 6},
        )
        self.assertIn("香港示例启明中学", dash.description or "")
        self.assertNotIn("香港示例啟明中學", dash.description or "")


if __name__ == "__main__":
    unittest.main()
