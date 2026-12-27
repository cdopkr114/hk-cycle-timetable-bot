"""Public storage operations must still share a single transaction."""

import unittest

from db import TimetableDB


class StorageCompositionTests(unittest.TestCase):
    def test_outer_rollback_covers_school_profile_and_class(self):
        db = TimetableDB(":memory:")
        self.addCleanup(db.close)
        db.upsert_user("manager", language="en")
        before = db.get_user("manager")

        class CancelPublication(Exception):
            pass

        with self.assertRaises(CancelPublication):
            with db.transaction():
                db.upsert_school(school_key="demo", name="Example")
                db.upsert_user("manager", school_key="demo", class_name="1A")
                managed = db.create_managed_class(
                    "manager", school_key="demo", school_name="Example",
                    class_name="1A", homeroom="101", template={},
                )
                self.assertEqual(db.get_user("manager")["school_key"], "demo")
                self.assertEqual(db.get_managed_class(managed["class_id"])["school_key"], "demo")
                raise CancelPublication()

        self.assertIsNone(db.get_school("demo"))
        self.assertIsNone(db.get_managed_class(managed["class_id"]))
        self.assertEqual(db.get_user("manager"), before)
        db.update_user_language("manager", "zh-Hans")
        self.assertEqual(db.get_user("manager")["language"], "zh-Hans")
