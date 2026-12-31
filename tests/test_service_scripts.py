"""Exercise the local control script with disposable directories and a fake service manager."""

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "Linux service helper")
class ServiceScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = self.root / "HKTT 100% & demo"
        self.app.mkdir()
        shutil.copy(ROOT / "bot_ctl.sh", self.app)
        (self.app / "src").mkdir()
        shutil.copy(ROOT / "src" / "db.py", self.app / "src")
        shutil.copy(ROOT / "src" / "i18n.py", self.app / "src")
        shutil.copytree(ROOT / "deploy", self.app / "deploy")
        bindir = self.app / ".venv/bin"
        bindir.mkdir(parents=True)
        python = bindir / "python"
        python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        python.chmod(0o700)
        systemctl = bindir / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit 0\n")
        systemctl.chmod(0o700)
        self.env = {
            **os.environ,
            "HOME": str(self.root),
            "XDG_CONFIG_HOME": str(self.root / ".config"),
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "DB_PATH": "data/timetable.db",
            "DISCORD_BOT_TOKEN": "dummy-value-for-local-test",
        }

    def run_script(self, action):
        return subprocess.run(
            ["bash", str(self.app / "bot_ctl.sh"), action],
            env=self.env, cwd=self.app, check=True, text=True, capture_output=True, timeout=8,
        )

    def test_check_does_not_change_permissions_on_shared_parent_or_unrelated_files(self):
        shared = self.root / "shared"
        backups = shared / "backups"
        backups.mkdir(parents=True)
        shared.chmod(0o750)
        backups.chmod(0o750)
        keep = backups / "other.db"
        keep.touch()
        keep.chmod(0o640)
        self.env["DB_PATH"] = "../shared/timetable.db"
        result = self.run_script("check")
        self.assertNotIn(self.env["DISCORD_BOT_TOKEN"], result.stdout + result.stderr)
        self.assertEqual(shared.stat().st_mode & 0o777, 0o750)
        self.assertEqual(backups.stat().st_mode & 0o777, 0o750)
        self.assertEqual(keep.stat().st_mode & 0o777, 0o640)

    def test_rendered_unit_supports_space_and_percent_in_path(self):
        self.run_script("install-service")
        unit = (self.root / ".config/systemd/user/hk-timetable-bot.service").read_text()
        self.assertNotIn("After=default.target", unit)
        self.assertNotIn("/path/to/", unit)
        path = str(self.app).replace("%", "%%")
        self.assertIn(f'ExecStart="{path}/.venv/bin/python" "{path}/src/bot.py"', unit)

    def test_backup_from_custom_working_directory(self):
        self.run_script("backup")
        snapshots = list((self.app / "data/backups").glob("timetable-*.db"))
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.app / "data").stat().st_mode & 0o777, 0o700)
