import unittest

from _db_profiles import _DUE_REMINDERS
from db import TimetableDB


class ReminderWindows(unittest.TestCase):
    def setUp(self):
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        with self.db.transaction() as cur:
            cur.executemany(
                "INSERT INTO users (discord_user_id, dm_push_time, dm_push_enabled, created_at, updated_at) "
                "VALUES (?, ?, 1, '', '')",
                [(str(i), f"{i // 60:02d}:{i % 60:02d}") for i in range(1440)],
            )

    def test_due_window_uses_range_index(self):
        plan = self.db._conn.execute("EXPLAIN QUERY PLAN " + _DUE_REMINDERS,
                                     ("20:15", "21:00", "2026-12-29"))
        self.assertTrue(any("SEARCH" in r[3] and "idx_due_reminders" in r[3] for r in plan))

    def test_all_slot_boundaries_across_new_year(self):
        for now in (0, 5, 44, 45, 59, 60, 1200, 1439):
            for delay in (0, 1, 45, 1440):
                rows = self.db.list_due_dm_push_users(
                    "2027-01-01", f"{now // 60:02d}:{now % 60:02d}", max_lag_minutes=delay, lightweight=True)
                actual = [(int(r["discord_user_id"]), r["_push_target_date"]) for r in rows]
                expected = [(i % 1440, "2026-12-31" if i < 0 else "2027-01-01")
                            for i in range(now - min(1439, delay), now + 1)]
                self.assertEqual(actual, expected)
