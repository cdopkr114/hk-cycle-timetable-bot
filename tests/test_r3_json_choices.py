"""Names which resolve to the same selection must not silently overwrite one another."""
import json
import unittest

from class_sync_service import CLASS_PACK_SCHEMA_VERSION, import_class_pack_json
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter
from timetable_parser import parse_ai_json_timetable, resolve_template_with_electives
from ui_setup import PasteAiJsonModal

OPTIONS = [{"subject": "CHEM"}, {"subject": "BIO"}]
GRID = {"1": [{"period": 1, "subject": "E1"}]}


def parse(**overrides):
    data = {"grid": GRID, "elective_groups": {"Elective 1": OPTIONS}, **overrides}
    return parse_ai_json_timetable(json.dumps(data), strict_periods=True)


class ChoiceTests(unittest.TestCase):
    def test_group_aliases_cannot_replace_each_other(self):
        for alias in ("E1", "選修一", " Elective 1 ", "Elective-1", "x1"):
            with self.subTest(alias=alias):
                groups = {"Elective 1": OPTIONS, alias: [{"subject": "PHY"}]}
                self.assertFalse(parse(elective_groups=groups)["ok"])

    def test_bad_options_cannot_be_silently_dropped(self):
        for groups in (["E1"], {" ": OPTIONS}, {"E1": []}, {"E1": [*OPTIONS, {}]}, {"E1": "CHEM"}):
            with self.subTest(groups=groups):
                self.assertFalse(parse(elective_groups=groups)["ok"])

    def test_saved_selection_alias_resolves_and_room_override_is_trimmed(self):
        parsed = parse(selected_electives={"選修一": "bio"},
                       grid={"1": [{"subject": "E1", "room_override": {" bio ": " r1 "}}]})
        self.assertTrue(parsed["ok"])
        template = parsed["template"]
        resolved = resolve_template_with_electives(template, template.get("selected_electives", {}))
        lesson = resolved["cycle_days"]["1"][0]
        self.assertEqual((lesson["subject"], lesson["room"]), ("BIO", "R1"))

    def test_conflicting_saved_picks_are_rejected(self):
        self.assertFalse(parse(selected_electives={"Elective 1": "CHEM", "E1": "BIO"})["ok"])

    def test_conflicting_room_overrides_are_rejected(self):
        data = {"1": [{"subject": "E1", "room_override": {"BIO": "LAB", "bio": "R1"}}]}
        self.assertFalse(parse(grid=data)["ok"])

    def test_day_tip_aliases_do_not_overwrite(self):
        self.assertFalse(parse(day_tips={"1": "Bring kit", "Day 1": "Trip"})["ok"])

    def test_duplicate_subject_sections_are_still_distinct(self):
        groups = {"E1": [{"subject": "BIO", "teacher": "A"}, {"subject": "BIO", "teacher": "B"}]}
        template = parse(elective_groups=groups, selected_electives={"E1": "BIO#2"})["template"]
        resolved = resolve_template_with_electives(template, template["selected_electives"])
        self.assertEqual(resolved["cycle_days"]["1"][0]["teacher"], "B")

    def test_invalid_pack_cannot_create_a_manager(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        pack = {"schema_version": CLASS_PACK_SCHEMA_VERSION,
                "template": {"grid": GRID, "elective_groups": {"E1": OPTIONS, "X1": OPTIONS}}}
        with self.assertRaises(ValueError):
            import_class_pack_json(db, "mgr", json.dumps(pack))
        self.assertIsNone(db.get_user("mgr"))
        self.assertEqual(db.list_managed_classes_by_manager("mgr"), [])


class PasteTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_paste_leaves_profile_intact(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        before = db.upsert_user("42", class_name="4A")
        modal = PasteAiJsonModal(db, CooldownManager(), "42")
        modal.json_input._value = json.dumps({"grid": GRID, "elective_groups": {"E1": OPTIONS, "X1": OPTIONS}})
        await modal.on_submit(_MockInter("42"))
        self.assertEqual(db.get_user("42"), before)
