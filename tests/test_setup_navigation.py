"""Navigation contract for public setup views, also usable outside the bot."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from db import CooldownManager, TimetableDB
from ui_class_admin import ClassAdminDashboardView
from ui_setup import SetupDashboardView, TimetableMenuView
from ui_setup_editors import EditTimetableView
from ui_setup_library import CalendarLibraryView, CalendarSnapshotPickerView


class SetupNavigationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.cooldowns = CooldownManager()
        self.uid = "student"
        self.args = (self.db, self.cooldowns, self.uid)

    async def open_view(self, callback, expected):
        edit = AsyncMock()
        interaction = SimpleNamespace(user=SimpleNamespace(id=self.uid),
                                      response=SimpleNamespace(edit_message=edit))
        await callback(interaction)
        edit.assert_awaited_once()
        message = edit.await_args.kwargs
        view = message["view"]
        self.assertIsInstance(view, expected)
        self.assertIs(view.db, self.db)
        self.assertIs(view.cooldowns, self.cooldowns)
        self.assertEqual(view.user_id, self.uid)
        return message

    async def test_unconfigured_class_console_returns_in_original_language(self):
        console = ClassAdminDashboardView(*self.args, lang_override="en")
        home = await self.open_view(console._on_home, SetupDashboardView)
        self.assertEqual(home["view"].lang, "en")
        self.assertIsNone(self.db.get_user(self.uid))

    async def test_editor_and_library_return_to_current_dashboard(self):
        self.db.upsert_user(self.uid, language="zh-Hans")
        for callback in (
            EditTimetableView(*self.args)._on_back_home,
            CalendarLibraryView(*self.args)._on_back,
            CalendarSnapshotPickerView(*self.args, []).home_btn.callback,
        ):
            with self.subTest(callback=callback):
                home = await self.open_view(callback, SetupDashboardView)
                self.assertEqual(home["view"].lang, "zh-Hans")
                self.assertIsNotNone(home["embed"])
                self.assertIsNone(home["content"])

    async def test_editor_and_home_open_same_timetable_menu(self):
        self.db.upsert_user(self.uid, language="en")
        editor = EditTimetableView(*self.args)
        home = SetupDashboardView(self.db, self.uid, self.cooldowns)
        primary = await self.open_view(home.open_timetable_hub.callback, TimetableMenuView)
        back = await self.open_view(editor._on_back_timetable, TimetableMenuView)
        self.assertEqual(primary["content"], back["content"])
        self.assertIsNone(back["embed"])
        await self.open_view(back["view"]._on_back, SetupDashboardView)
