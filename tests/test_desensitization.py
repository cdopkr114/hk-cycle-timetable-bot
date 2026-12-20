import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Generic secret, credential, and developer-machine path hygiene rules suitable for public OSS repos.
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("GitHub classic PAT", re.compile(r"\bghp_[A-Za-z0-9]{20,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("Discord Bot Token", re.compile(r"\b[MNO][A-Za-z\d]{23,28}\.[A-Za-z\d_-]{6}\.[A-Za-z\d_-]{27,}\b")),
    ("OpenAI / DeepSeek style key", re.compile(r"\bsk-[A-Za-z0-9_-]{24,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED |DSA )?PRIVATE KEY-----")),
]

LOCAL_PATH_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Hardcoded Linux /home/<user> path", re.compile(r"/home/[a-zA-Z0-9._-]+/")),
    ("Hardcoded macOS /Users/<user> path", re.compile(r"/Users/[a-zA-Z0-9._-]+/")),
    ("Hardcoded Windows C:\\Users\\<user> path", re.compile(r"C:\\Users\\[a-zA-Z0-9._-]+\\")),
]

FORBIDDEN_TRACKED_FILENAMES = {".env", "config.json", ".calendar_cache.json", "opt_out_hosts.json", ".safe_push.py"}
FORBIDDEN_TRACKED_SUFFIXES = {".db", ".db-shm", ".db-wal", ".tmp", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".pdf", ".log"}

SKIP_DIRS = {".git", ".venv", "__pycache__", "data"}
TEXT_SUFFIXES = {".py", ".md", ".json", ".txt", ".sh", ".example", ".yml", ".yaml", ".toml", ".service", ".timer", ""}


class TestRepositorySecurityHygiene(unittest.TestCase):
    def test_no_secrets_or_hardcoded_machine_paths(self) -> None:
        self_path = Path(__file__).resolve()
        hits: list[str] = []

        for path in REPO_ROOT.rglob("*"):
            if path.is_dir() or path.resolve() == self_path:
                continue
            rel = path.relative_to(REPO_ROOT)
            if any(part in SKIP_DIRS for part in rel.parts):
                continue
            if path.name in (".env", ".calendar_cache.json", ".safe_push.py"):
                continue
            if path.suffix not in TEXT_SUFFIXES and not path.name.startswith(".env"):
                continue

            content = path.read_text(encoding="utf-8", errors="ignore")
            for label, pattern in SECRET_PATTERNS:
                if pattern.search(content):
                    hits.append(f"{rel} matched {label}")
            for label, pattern in LOCAL_PATH_PATTERNS:
                if pattern.search(content):
                    hits.append(f"{rel} matched {label}")

        self.assertEqual(hits, [], msg=f"Security hygiene check failed: {hits}")

    def test_no_sensitive_runtime_files_tracked_in_git(self) -> None:
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("Not a git checkout")
        tracked = subprocess.check_output(
            ["git", "ls-files"], cwd=REPO_ROOT, text=True
        ).splitlines()
        bad: list[str] = []
        for item in tracked:
            p = Path(item)
            name_low = p.name.lower()
            is_env_secret = (name_low == ".env") or (name_low.startswith(".env.") and name_low != ".env.example")
            is_rotated_log = bool(re.search(r"\.log(?:\.|$)", name_low))
            is_db_bak = bool(re.search(r"\.db\.bak(?:\.|$)", name_low))
            if (
                is_env_secret
                or is_rotated_log
                or is_db_bak
                or p.name in FORBIDDEN_TRACKED_FILENAMES
                or p.suffix.lower() in FORBIDDEN_TRACKED_SUFFIXES
            ):
                bad.append(item)
            if "data" in p.parts:
                bad.append(item)
        self.assertEqual(bad, [], msg=f"Sensitive runtime files tracked by git: {bad}")


if __name__ == "__main__":
    unittest.main()
