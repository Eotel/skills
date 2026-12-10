"""join_lane.py against a fake spawn-lane that records its arguments and answers as the real one does."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "join-lane" / "scripts" / "join_lane.py"
FAKE_SPAWN_LANE = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.environ["FAKE_ARGV"], "w", encoding="utf-8") as handle:
        json.dump(sys.argv[1:], handle)
    print(os.environ["FAKE_RESULT"])
    print(os.environ.get("FAKE_STDERR", ""), file=sys.stderr)
    sys.exit(int(os.environ["FAKE_STATUS"]))
    """
)
ISSUE = "https://github.com/Eotel/harness/issues/136"
PR = "https://github.com/Eotel/harness/pull/138"


class JoinLaneTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.spawn_lane = self.root / "spawn-lane"
        self.spawn_lane.write_text(FAKE_SPAWN_LANE, encoding="utf-8")
        self.spawn_lane.chmod(0o755)

    def join(self, *words: str, result: dict, status: int = 0,
             stderr: str = "") -> tuple[subprocess.CompletedProcess[str], list[str]]:
        argv = self.root / "argv.json"
        env = {**os.environ, "FAKE_ARGV": str(argv), "FAKE_RESULT": json.dumps(result, ensure_ascii=False),
               "FAKE_STATUS": str(status), "FAKE_STDERR": stderr}
        done = subprocess.run([sys.executable, str(SCRIPT), "--spawn-lane", str(self.spawn_lane), *words],
                              capture_output=True, text=True, env=env, cwd=self.root, check=False)
        return done, json.loads(argv.read_text(encoding="utf-8"))

    def test_what_the_user_typed_becomes_the_brief_its_records_or_the_first_instruction(self) -> None:
        brief = self.root / "brief.md"
        brief.write_text("# 指示書\n", encoding="utf-8")
        (self.root / "README").write_text("", encoding="utf-8")
        joined = {"joined": True, "instructions": "指示書に従ってください"}
        cases = {
            "nothing": ((), ["--join"]),
            "brief": ((str(brief),), ["--join", f"--brief={brief.resolve()}"]),
            "issue only": ((ISSUE,), ["--join", f"--topic={ISSUE}"]),
            "instruction": (("README", "を直す", ISSUE, "の", "2", "番"),
                            ["--join", f"--topic={ISSUE}", f"--prompt=README を直す {ISSUE} の 2 番"]),
            "a word that names a file": (("README",), ["--join", "--prompt=README"]),
            "text that starts with a dash": (("-v", "を外す"), ["--join", "--prompt=-v を外す"]),
            "text that starts with --help": (("--help", "の文言を直す"), ["--join", "--prompt=--help の文言を直す"]),
            "text that starts with a tilde": (("~50件を確認",), ["--join", "--prompt=~50件を確認"]),
            "a brief path with a space": (("QA", "Plan.md"), ["--join", f"--brief={(self.root / 'QA Plan.md').resolve()}"]),
            "an issue URL with a trailing slash": ((ISSUE + "/",), ["--join", f"--topic={ISSUE}"]),
            "a PR URL with a fragment": ((PR + "#issuecomment-1",), ["--join", f"--topic={PR}"]),
            "two URLs joined by a comma": ((f"{ISSUE}/、{PR}",), ["--join", f"--topic={ISSUE}", f"--topic={PR}"]),
            "an instruction right after a URL": ((f"{PR}#issuecomment-1、表を修正",),
                                                 ["--join", f"--topic={PR}", f"--prompt={PR}#issuecomment-1、表を修正"]),
        }
        (self.root / "QA Plan.md").write_text("# QA\n", encoding="utf-8")
        for name, (words, expected) in cases.items():
            with self.subTest(name):
                done, argv = self.join(*words, result=joined)
                self.assertEqual((done.returncode, done.stdout.strip()), (0, "指示書に従ってください"), done.stderr)
                self.assertEqual(argv, expected)

    def test_a_brief_delivered_to_another_agent_is_not_a_join(self) -> None:
        delivered = {"started": True, "reused": True, "brief_already_delivered": True, "handle": "term_other",
                     "brief": "/tmp/brief.md"}
        done, _ = self.join("README を直す", result=delivered)
        self.assertEqual(done.returncode, 1)
        self.assertIn("term_other", done.stdout)

    def test_a_harness_without_join_is_told_to_update(self) -> None:
        refusals = {"with a brief": "spawn-lane: error: unrecognized arguments: --join",
                    "without a brief": "spawn-lane: error: the following arguments are required: --brief"}
        for case, stderr in refusals.items():
            with self.subTest(case):
                done, _ = self.join("README を直す", result={}, status=2, stderr=stderr)
                self.assertEqual(done.returncode, 1)
                self.assertIn("更新", done.stdout)

    def test_a_mac_without_spawn_lane_is_told_where_to_run_it(self) -> None:
        done = subprocess.run([sys.executable, str(SCRIPT), "--spawn-lane", str(self.root / "missing"), "README を直す"],
                              capture_output=True, text=True, cwd=self.root, check=False)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn(str(self.root / "missing"), done.stdout)
        self.assertNotIn("Traceback", done.stderr)

    def test_a_reporter_mac_does_not_run_the_spawn_lane_its_release_carries(self) -> None:
        released = self.root / ".local/share/eotel-harness/current/bin/spawn-lane"
        released.parent.mkdir(parents=True)
        released.write_text(f"#!/bin/sh\ntouch {self.root / 'called'}\n", encoding="utf-8")
        released.chmod(0o755)
        env = {key: value for key, value in os.environ.items() if key != "ORCA_BRIEFS_BIN"}
        done = subprocess.run([sys.executable, str(SCRIPT), "--", "README を直す"], capture_output=True, text=True,
                              cwd=self.root, env={**env, "HOME": str(self.root)}, check=False)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("指揮の Mac", done.stdout)
        self.assertFalse((self.root / "called").exists())

    def test_a_stop_names_the_reason_and_the_next_step(self) -> None:
        stopped = {"started": False, "why": "呼び出し元の agent を作業場の担当にできない", "error_code": "not_joinable",
                   "next_action": "作業場の agent のタブを確認する"}
        done, _ = self.join("README を直す", result=stopped, status=1)
        self.assertEqual(done.returncode, 1)
        self.assertIn("呼び出し元の agent を作業場の担当にできない", done.stdout)
        self.assertIn("作業場の agent のタブを確認する", done.stdout)


if __name__ == "__main__":
    unittest.main()
