import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from bot import TimetableBotClient
from db import CooldownManager, TimetableDB
from panel_routes import panel_for, Panel
from ui_class_admin import ClassAdminDashboardView
from ui_setup import SetupDashboardView


class PanelRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_prefers_route_over_changed_title_and_preserves_privacy(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        cd = CooldownManager()
        client = TimetableBotClient(db=db, cooldowns=cd)
        self.addAsyncCleanup(client.close)
        view = ClassAdminDashboardView(db, cd, "101")
        other = ClassAdminDashboardView(db, cd, "101")
        cid = view.children[0].custom_id
        self.assertNotEqual(cid, other.children[0].custom_id)
        self.assertLessEqual(len(cid), 100)
        msg = SimpleNamespace(id=12, embeds=[SimpleNamespace(title="Share HK")], content="",
                              components=[object()], flags=SimpleNamespace(ephemeral=True))
        self.assertEqual(panel_for(cid, msg), Panel.CLASS)
        self.assertEqual(panel_for("old-control", msg), Panel.SHARE)
        setup_id = SetupDashboardView(db, "101", cd).children[0].custom_id
        self.assertEqual(panel_for(setup_id, msg), Panel.SETUP)
        response = SimpleNamespace(is_done=lambda: False, edit_message=AsyncMock(), send_message=AsyncMock())
        inter = SimpleNamespace(type=discord.InteractionType.component, user=SimpleNamespace(id=101),
                                message=msg, guild=object(), locale="en-US", response=response,
                                data={"custom_id": cid, "component_type": 2})
        await client.on_interaction(inter)
        self.assertIsInstance(response.edit_message.await_args.kwargs["view"], ClassAdminDashboardView)
        response.edit_message.reset_mock()
        msg.flags.ephemeral = False
        msg.interaction_metadata = SimpleNamespace(user=SimpleNamespace(id=999))
        await client.on_interaction(inter)
        response.edit_message.assert_not_awaited()
        self.assertTrue(response.send_message.await_args.kwargs["ephemeral"])
