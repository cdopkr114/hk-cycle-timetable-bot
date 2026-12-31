"""Migration, restore and rotation tests use only disposable SQLite files."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from db import SCHEMA_VERSION, TimetableDB
from unittest.mock import patch


class DatabaseRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "database with # spaces"
        self.root.mkdir()
        self.path = self.root / "timetable-20000101-000000.db"

    def test_file_uri_rotation_never_deletes_the_open_database_or_alias(self):
        with closing(TimetableDB(self.path.as_uri() + "?mode=rwc")) as db:
            db.upsert_user(100, class_name="4A")
            alias = self.root / "timetable-20010101-000000.db"
            alias.hardlink_to(self.path)
            self.assertEqual(db.latest_backup_mtime(self.root), 0)
            snap = db.backup_to(self.root, keep_count=1)
            self.assertTrue(self.path.samefile(alias))
            self.assertTrue(snap.is_file())
            self.assertEqual(db.backup_to().parent, self.root / "backups")
        with closing(TimetableDB(self.path)) as restored:
            self.assertEqual(restored.get_user(100)["class_name"], "4A")

    def test_profile_deletion_and_default_backup_rotation(self):
        with closing(TimetableDB(self.path)) as db:
            db.upsert_user(100, class_name="4A")
            before = db.backup_to()
            db.delete_user_data(100)
            self.assertIsNone(db.get_user(100))
            with closing(sqlite3.connect(before.as_uri() + "?mode=ro", uri=True)) as snapshot:
                self.assertEqual(snapshot.execute("SELECT class_name FROM users").fetchall(), [("4A",)])
            for _ in range(7):
                latest = db.backup_to()
            self.assertFalse(before.exists())
            self.assertEqual(len(list(latest.parent.glob("timetable-*.db"))), 7)
            with closing(sqlite3.connect(latest.as_uri() + "?mode=ro", uri=True)) as snapshot:
                self.assertEqual(snapshot.execute("SELECT count(*) FROM users").fetchone(), (0,))

    def test_readonly_snapshot_needs_no_wal_sidecars_and_restores(self):
        with closing(TimetableDB(self.path)) as db:
            db.upsert_school(school_key="school", name="School")
            db.upsert_user(100, school_key="school", class_name="4A")
            snap = db.backup_to()
            db.upsert_user(100, class_name="4B")
            self.assertEqual(db._conn.execute("pragma journal_mode").fetchone()[0], "wal")
        with closing(sqlite3.connect(snap.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("pragma integrity_check").fetchall(), [("ok",)])
            self.assertEqual(conn.execute("pragma foreign_key_check").fetchall(), [])
            self.assertEqual(list(snap.parent.glob(snap.name + "-*")), [])
        with closing(TimetableDB(snap)) as restored:
            self.assertEqual(restored.get_user(100)["class_name"], "4A")
            self.assertEqual(restored.get_user(100)["school_key"], "school")
            self.assertEqual(restored._conn.execute("pragma journal_mode").fetchone()[0], "wal")

    def test_rotation_does_not_orphan_sidecars_of_an_open_restore(self):
        with closing(TimetableDB(self.path)) as db:
            snap = db.backup_to()
            with closing(TimetableDB(snap)) as restored:
                restored.upsert_user(101, class_name="6C")
                db.backup_to(keep_count=1)
                self.assertTrue(snap.exists())
            db.backup_to(keep_count=1)
            self.assertFalse(snap.exists())

    def test_current_schema_reopen_skips_already_applied_steps(self):
        with closing(TimetableDB(self.path)) as db:
            db.upsert_user(100, class_name="4A")
            self.assertEqual(db._conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            before = db._conn.execute("PRAGMA schema_version").fetchone()[0]
        with closing(TimetableDB(self.path)) as db:
            self.assertEqual(db._conn.execute("PRAGMA schema_version").fetchone()[0], before)
            self.assertEqual(db.get_user(100)["class_name"], "4A")
            cols = [row[2] for row in db._conn.execute("PRAGMA index_info(idx_users_managed_class)")]
            self.assertEqual(cols, ["managed_class_id", "discord_user_id"])

    def test_future_version_is_not_downgraded(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA user_version=999")
        with self.assertRaisesRegex(RuntimeError, "Unsupported database version"):
            TimetableDB(self.path)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 999)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0], 0)

    def test_failure_after_version_increment_rolls_back_both_steps(self):
        import db as storage
        def fail(cur):
            self.assertEqual(cur.execute("PRAGMA user_version").fetchone()[0], 1)
            raise RuntimeError("interrupted index migration")

        with patch.object(storage, "_MIGRATIONS", (storage._MIGRATIONS[0], fail)):
            with self.assertRaisesRegex(RuntimeError, "interrupted index"):
                TimetableDB(self.path)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0], 0)
        with closing(TimetableDB(self.path)) as db:
            self.assertEqual(db._conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_incomplete_migration_leaves_original_schema_and_can_retry(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript("""
                CREATE TABLE users(discord_user_id TEXT PRIMARY KEY, school_key TEXT);
                INSERT INTO users VALUES ('100', NULL);
                CREATE TABLE idx_users_managed_class(x);
            """)
        with self.assertRaises(sqlite3.OperationalError):
            TimetableDB(self.path)
        with closing(sqlite3.connect(self.path)) as conn:
            columns = [r[1] for r in conn.execute("pragma table_info(users)")]
            self.assertEqual(columns, ["discord_user_id", "school_key"])
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='schools'").fetchone())
            self.assertEqual(conn.execute("SELECT * FROM users").fetchall(), [("100", None)])
            conn.execute("DROP TABLE idx_users_managed_class")
        with closing(TimetableDB(self.path)) as db:
            self.assertEqual(db._conn.execute("select language from users").fetchone()[0], "zh-Hant")

    def test_concurrent_reopen_and_writes_preserve_both_profiles(self):
        with closing(TimetableDB(self.path)):
            pass
        barrier = threading.Barrier(2)
        def worker(n):
            barrier.wait(timeout=5)
            with closing(TimetableDB(self.path)) as db:
                db.upsert_user(n, class_name=f"4{n}")
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(worker, (1, 2)))
        with closing(TimetableDB(self.path)) as db:
            self.assertEqual([db.get_user(n)["class_name"] for n in (1, 2)], ["41", "42"])

    def test_in_memory_backup_while_writing_fails_without_blocking(self):
        for name in (":memory:", "file:hktt_in_memory?mode=memory&cache=shared"):
            with closing(TimetableDB(name)) as db:
                with db.transaction():
                    db.upsert_user(10, class_name="1A")
                    with self.assertRaises(RuntimeError):
                        db.backup_to(self.root)
                with closing(TimetableDB(db.backup_to(self.root))) as other:
                    self.assertEqual(other.get_user(10)["class_name"], "1A")
