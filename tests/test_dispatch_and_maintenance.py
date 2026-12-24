"""Offline regression tests for DM delivery and database housekeeping."""

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import TimetableBotClient
from db import CooldownManager, TimetableDB

HKT = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 7, 21, 5, tzinfo=HKT)


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        env = patch.dict(os.environ, {"TIMEZONE": "Asia/Hong_Kong"})
        env.start()
        self.addCleanup(env.stop)
        self.db = TimetableDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.upsert_school(school_key="weekly-x", name="Example", short_name="EX",
                              calendar_mode="weekly", cycle_length=5)
        self.db.upsert_user("701", school_key="weekly-x", class_name="4A",
                            cycle_days={"2": [{"period": 1, "subject": "English"}]})
        self.db.update_user_dm_push("701", enabled=True, push_time="21:00")
        self.client = TimetableBotClient(db=self.db, cooldowns=CooldownManager())
        self.addAsyncCleanup(self.client.close)
        self.receiver = SimpleNamespace(send=AsyncMock())
        self.client.get_user = lambda uid: self.receiver

    async def test_cancel_or_change_during_user_fetch(self):
        self.client.get_user = lambda uid: None
        for change in (
            lambda: self.db.update_user_dm_push("701", enabled=False),
            lambda: self.db.update_user_dm_push("701", enabled=True, push_time="22:00"),
            lambda: self.db.mark_dm_pushed("701", "2026-12-07"),
            lambda: self.db.delete_user_data("701"),
        ):
            self.db.update_user_dm_push("701", enabled=True, push_time="21:00")
            self.db.mark_dm_pushed("701", "")

            async def fetch(uid):
                change()
                return self.receiver

            self.client.fetch_user = fetch
            result = await self.client.dispatch_due_dm_pushes(NOW)
            self.assertEqual(result["skipped"], 1)
            self.receiver.send.assert_not_awaited()

    async def test_overlapping_ticks_do_not_send_twice(self):
        async def send(**kwargs):
            await asyncio.sleep(.03)
        self.receiver.send.side_effect = send
        results = await asyncio.gather(*(self.client.dispatch_due_dm_pushes(NOW) for _ in range(2)))
        self.assertEqual(sum(r["sent"] for r in results), 1)
        self.receiver.send.assert_awaited_once()

    async def test_aware_utc_time_is_converted_before_checking_slot(self):
        result = await self.client.dispatch_due_dm_pushes(NOW.astimezone(timezone.utc))
        self.assertEqual(result["sent"], 1)
        self.assertIn("2026-12-08", self.receiver.send.await_args.kwargs["embed"].footer.text)

    async def test_on_time_delivery_does_not_repeat_after_clock_moves_back(self):
        self.db.mark_dm_pushed("701", "2026-12-08")
        self.assertEqual(self.db.list_due_dm_push_users("2026-12-07", "21:00"), [])
        self.assertEqual(self.db.list_due_dm_push_users("0001-01-01", "00:00"), [])

    async def test_inflight_delivery_does_not_mark_new_slot_as_delivered(self):
        async def send(**kwargs):
            self.db.update_user_dm_push("701", enabled=True, push_time="22:00")

        self.receiver.send.side_effect = send
        result = await self.client.dispatch_due_dm_pushes(NOW)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(len(self.db.list_due_dm_push_users("2026-12-07", "22:00")), 1)

    async def test_inflight_delivery_cannot_move_delivery_date_backwards(self):
        async def send(**kwargs):
            self.db.mark_dm_pushed("701", "2026-12-08")

        self.receiver.send.side_effect = send
        await self.client.dispatch_due_dm_pushes(NOW)
        self.assertEqual(self.db.get_user("701")["dm_last_pushed_date"], "2026-12-08")

    async def test_failed_delivery_can_be_retried(self):
        self.receiver.send.side_effect = [OSError("temporary"), None]
        self.assertEqual((await self.client.dispatch_due_dm_pushes(NOW))["errors"], 1)
        self.assertEqual((await self.client.dispatch_due_dm_pushes(NOW))["sent"], 1)


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = TimetableDB(self.root / "timetable-20000101-000000.db")
        self.addCleanup(self.db.close)

    def test_naive_prune_time_is_utc_and_leaves_valid_codes(self):
        valid = self.db.create_share_code("701", "", {"class_name": "A"})
        self.db.create_share_code("701", "", {}, ttl_days=-1)
        self.assertEqual(self.db.prune_expired_share_codes(datetime.now(timezone.utc).replace(tzinfo=None)), 1)
        self.assertEqual(self.db.redeem_share_code(valid)["payload"]["class_name"], "A")

    def test_backup_cannot_prune_live_db_custom_names_or_links(self):
        custom = self.root / "timetable-original.db"
        custom.write_bytes(b"keep")
        link = self.root / "timetable-20000102-010101.db"
        link.symlink_to(custom)
        backup = self.db.backup_to(self.root, keep_count=1)
        self.assertTrue(self.db.db_path.exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual(custom.read_bytes(), b"keep")
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.db.latest_backup_mtime(self.root), backup.stat().st_mtime)

    def test_backup_respects_existing_shared_directory_mode(self):
        dest = self.root / "shared"
        dest.mkdir()
        dest.chmod(0o750)
        self.db.backup_to(dest)
        self.assertEqual(dest.stat().st_mode & 0o777, 0o750)
        snap = self.db.backup_to()
        self.assertEqual(snap.parent.stat().st_mode & 0o777, 0o700)

    def test_future_timestamp_does_not_prune_new_backup(self):
        future = self.root / "timetable-20991231-235959.db"
        future.write_bytes(b"old")
        os.utime(future, (4102444800, 4102444800))
        snap = self.db.backup_to(self.root, keep_count=1)
        self.assertTrue(snap.is_file())

    def test_delete_legacy_usage_rows_by_user(self):
        with self.db.transaction() as cur:
            cur.execute("CREATE TABLE ai_usage_log (id INTEGER PRIMARY KEY, user_id TEXT)")
            cur.executemany("INSERT INTO ai_usage_log (user_id) VALUES (?)", [("701",), ("702",)])
        self.db.upsert_user("701", class_name="4A")
        self.assertEqual(self.db.delete_user_data("701")["deleted_users"], 1)
        self.assertEqual([r[0] for r in self.db._conn.execute("SELECT user_id FROM ai_usage_log")], ["702"])
