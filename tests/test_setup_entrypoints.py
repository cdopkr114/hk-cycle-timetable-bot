"""Each public settings entry point must work as the first import in a process."""

from pathlib import Path
import subprocess
import sys
import unittest


async def _check_entry(module_name, class_name):
    from importlib import import_module
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    entry = getattr(import_module(module_name), class_name)
    from db import CooldownManager, TimetableDB

    db = TimetableDB(":memory:")
    try:
        edit = AsyncMock()
        interaction = SimpleNamespace(response=SimpleNamespace(edit_message=edit), user=SimpleNamespace(id="42"))
        view = entry(db, CooldownManager(), "42")
        if class_name == "EditTimetableView":
            await view._on_back_timetable(interaction)
            if type(edit.await_args.kwargs["view"]).__name__ != "TimetableMenuView":
                raise AssertionError("editor lost its timetable destination")
        await view._go_home(interaction)
        home = edit.await_args.kwargs["view"]
        if type(home).__name__ != "SetupDashboardView" or home.user_id != "42":
            raise AssertionError("incorrect dashboard or owner")
        if db.get_user("42") is not None:
            raise AssertionError("navigation created a profile")
    finally:
        db.close()


class StandaloneEntryTests(unittest.TestCase):
    def test_return_home_on_first_import(self):
        for module, name in (
            ("ui_setup_editors", "EditTimetableView"),
            ("ui_setup_library", "CalendarLibraryView"),
            ("ui_class_admin", "ClassAdminDashboardView"),
            ("ui_setup", "TimetableMenuView"),
        ):
            with self.subTest(entry=module):
                run = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve()), module, name],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(run.returncode, 0, run.stderr)


if __name__ == "__main__":
    import asyncio

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    asyncio.run(_check_entry(*sys.argv[1:]))
