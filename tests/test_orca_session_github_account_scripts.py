"""Which GitHub account the orca-session-triage scripts use when they are started directly."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage" / "scripts"
HARNESS_ROUTE = """import os
from pathlib import Path


def route(env):
    env["PATH"] = os.pathsep.join((str(Path(__file__).resolve().parents[1] / "libexec"), env["PATH"]))
"""


def write_gh(directory: Path, body: str) -> None:
    directory.mkdir(parents=True)
    gh = directory / "gh"
    gh.write_text(f"#!/bin/sh\n{body}\n")
    gh.chmod(0o755)


class DirectStartAccountTest(unittest.TestCase):
    def scan_prs(self, *, harness: bool) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            write_gh(root / "active", "echo 'active account cannot read the repository' >&2; exit 1")
            write_gh(root / "harness/libexec", "echo '[]'")
            (root / "harness/bin").mkdir()
            if harness:
                (root / "harness/bin/github_account.py").write_text(HARNESS_ROUTE)
            scan = root / "scan.json"
            scan.write_text("[]")
            env = {**os.environ, "HOME": folder, "ORCA_BRIEFS_BIN": str(root / "harness/bin"),
                   "PATH": os.pathsep.join((str(root / "active"), os.environ["PATH"]))}
            return subprocess.run([sys.executable, str(SCRIPTS / "hourly_read.py"), "--scan-prs", str(scan)],
                                  capture_output=True, text=True, env=env, timeout=60)

    def test_hourly_read_uses_the_harness_account_instead_of_the_active_one(self) -> None:
        done = self.scan_prs(harness=True)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "[]"), done.stderr)

    def test_hourly_read_keeps_the_active_account_without_the_harness(self) -> None:
        done = self.scan_prs(harness=False)
        self.assertEqual(done.returncode, 1)
        self.assertIn("active account cannot read the repository", done.stderr)


if __name__ == "__main__":
    unittest.main()
