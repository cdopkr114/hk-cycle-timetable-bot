import unittest

from class_sync_service import export_class_pack_json, join_managed_class, publish_class_from_manager
from db import CooldownManager, TimetableDB
from tests.test_b2c2b_sync import _MockInter
from timetable_service import apply_template_to_user
from ui_setup import ShareCodeRedeemModal
from ui_setup_editors import build_user_backup_json


class SharePrivacy(unittest.IsolatedAsyncioTestCase):
    async def test_old_code_new_class_and_backup(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        grid = {"1": [{"period": 1, "subject": "ICT", "note": "LessonPrivate"},
                      {"period": 2, "subject": "ICT",
                       "room_override": {"ICT": "302"}}]}
        t = {"grid": grid, "day_tips": {"1": "DayPrivate"}, "class_name": "4A"}
        apply_template_to_user(db, "mgr", t)
        code = db.create_share_code("mgr", "", {"template": t})
        modal = ShareCodeRedeemModal(db, CooldownManager(), "a")
        modal.code_input._value = code
        await modal.on_submit(_MockInter("a"))
        cls = publish_class_from_manager(db, "mgr")["class"]
        pack = export_class_pack_json(db, cls["class_id"], "mgr")
        self.assertIn("302", pack)
        self.assertNotIn("Private", pack)
        # A class published before this fix must also be filtered on receipt.
        db.update_managed_class(cls["class_id"], "mgr", template=t)
        join_managed_class(db, "b", cls["join_code"])
        for uid in ("a", "b"):
            user = db.get_user(uid)
            self.assertEqual(user["class_name"], "4A")
            self.assertNotIn("Private", str(user))
            self.assertNotIn("Private", build_user_backup_json(user))
        self.assertIn("LessonPrivate", build_user_backup_json(db.get_user("mgr")))
