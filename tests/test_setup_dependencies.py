"""An injected clock and navigation targets stay local to one settings flow."""

import ast
from pathlib import Path
import unittest
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from db import CooldownManager, TimetableDB
import ui_setup
from ui_setup import DEFAULT_SETUP, CalendarMenuView, OfflineCalendarModal, SetupDashboardView


class SetupDependencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_clock_and_home_propagate_without_changing_other_views(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        clock = Mock(return_value=datetime(2031, 5, 6))
        destination = Mock(wraps=SetupDashboardView)
        setup = replace(DEFAULT_SETUP, local_now=clock, dashboard_view=destination)
        args = (db, CooldownManager(), "42")
        response = SimpleNamespace(send_modal=AsyncMock(), edit_message=AsyncMock())
        inter = SimpleNamespace(response=response)
        menu = CalendarMenuView(*args, setup=setup)
        await menu._on_offline(inter)
        form = response.send_modal.await_args.args[0]
        self.assertIsInstance(form, OfflineCalendarModal)
        self.assertIs(form.setup, setup)
        clock.assert_called_once_with()
        await menu._go_home(inter)
        destination.assert_called_once()
        self.assertIs(response.edit_message.await_args.kwargs["view"].setup, setup)

        other = CalendarMenuView(*args)
        await other._go_home(inter)
        self.assertIs(response.edit_message.await_args.kwargs["view"].setup, DEFAULT_SETUP)
        destination.assert_called_once()


class SetupRouteTests(unittest.TestCase):
    def test_child_destinations_are_wired_to_their_public_types(self):
        for path in Path(ui_setup.__file__).parent.glob("_ui_*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                if node.func.attr == "_open":
                    with self.subTest(module=path.name, line=node.lineno):
                        self.assertIsInstance(node.args[0], ast.Name)
                        name = node.args[0].id
                        implementation = getattr(getattr(ui_setup, path.stem), name)
                        self.assertIs(ui_setup._SCREEN_TYPES[implementation], getattr(ui_setup, name))
