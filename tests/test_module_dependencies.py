"""Check local dependencies, including imports inside individual callbacks."""

import ast
from graphlib import TopologicalSorter
from pathlib import Path
import unittest


def _imports(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for name in node.names:
                yield name.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module.split(".")[0]


class ModuleDependencies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1] / "src"
        cls.dependencies = {p.stem: set(_imports(p)) for p in root.glob("*.py")}

    def test_application_modules_have_no_import_cycle(self):
        graph = {name: refs & self.dependencies.keys() for name, refs in self.dependencies.items()}
        TopologicalSorter(graph).prepare()

    def test_rendering_and_services_keep_their_boundaries(self):
        self.assertNotIn("db", self.dependencies["ui_embeds"])
        core = {"schedule_engine", "profile_guard", "calendar_rules", "models", "db"}
        core.update({"ics_recurrence", "ics_utils", "school_days", "calendar_parser", "refresh_policy", "ops_metrics"})
        core.update({"class_members", "class_templates", "class_pack", "lesson_status"})
        core.update(name for name in self.dependencies if name.startswith(("timetable_", "calendar_", "schedule_")))
        core.update(name for name in self.dependencies if name.endswith("_service"))
        core.update(name for name in self.dependencies if name.startswith("_db_"))
        for name in sorted(core):
            with self.subTest(module=name):
                refs = self.dependencies[name]
                self.assertFalse({"discord", "bot", "bot_commands"} & refs)
                self.assertFalse([ref for ref in refs if ref.lstrip("_").startswith("ui_")])

    def test_schedule_calculation_cannot_reach_network_or_persistence(self):
        forbidden = {"db", "discord", "ssrf_guard", "sqlite3", "calendar_refresh", "calendar_discovery"}
        pending = {"schedule_rules", "schedule_payload", "lesson_status"}
        seen = set()
        while pending:
            name = pending.pop()
            seen.add(name)
            refs = self.dependencies[name]
            self.assertFalse(forbidden & refs, name)
            pending.update((refs & self.dependencies.keys()) - seen)
