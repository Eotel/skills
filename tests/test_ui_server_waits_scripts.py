from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "orca-session-triage/scripts/ui_server_waits.py"
)
FAKE_GH = """#!/usr/bin/env python3
import json, os, re, sys
github = json.loads(os.environ["TEST_GITHUB"])
args = sys.argv[1:]
if args[:2] == ["repo", "list"]:
    print(json.dumps([{"name": name} for name in github["repos"]]))
elif args[:2] == ["issue", "list"]:
    name = args[args.index("-R") + 1].partition("/")[2]
    if name == github.get("unreadable"):
        sys.exit("could not connect")
    print(json.dumps(github["issues"].get(name, [])))
elif args[:2] == ["api", "graphql"]:
    query = args[-1]
    data, errors = {}, []
    for alias, name, number in re.findall(r'(\\w+):repository\\(owner:"acme",name:"([^"]+)"\\){issueOrPullRequest\\(number:(\\d+)\\)', query):
        state = github["states"].get(f"{name}#{number}")
        if state == "FORBIDDEN":
            data[alias] = None
            errors.append({"type": "FORBIDDEN", "path": [alias], "message": f"cannot read {name}"})
            continue
        data[alias] = {"issueOrPullRequest": state and {
            "state": state, "title": f"{name} {number}", "url": f"https://github.com/acme/{name}/issues/{number}"}}
        if not state:
            errors.append({"type": "NOT_FOUND", "path": [alias, "issueOrPullRequest"], "message": "no such number"})
    print(json.dumps({"data": data, "errors": errors}))
    sys.exit(bool(errors))
else:
    sys.exit(2)
"""


def issue(
    repo: str, number: int, body: str, *comments: str, assignee: str | None = None
) -> dict:
    return {
        "number": number,
        "title": f"screen {number}",
        "url": f"https://github.com/acme/{repo}/issues/{number}",
        "body": body,
        "comments": [{"body": text} for text in comments],
        "assignees": [{"login": assignee}] if assignee else [],
    }


class UiServerWaitsTests(unittest.TestCase):
    def run_check(
        self, github: dict
    ) -> tuple[subprocess.CompletedProcess[str], list[dict] | None]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gh = root / "gh"
            gh.write_text(FAKE_GH, encoding="utf-8")
            gh.chmod(0o755)
            out = root / "waits.json"
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--owner", "acme", "--out", str(out)],
                env={
                    **os.environ,
                    "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
                    "ORCA_BRIEFS_BIN": str(root),
                    "TEST_GITHUB": json.dumps(github),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            return result, json.loads(
                out.read_text(encoding="utf-8")
            ) if out.exists() else None

    def test_lists_screen_issues_whose_server_issue_or_pr_is_still_open(self) -> None:
        result, rows = self.run_check(
            {
                "repos": ["shop-ui", "shop-ui2", "shop-server", "core-masters"],
                "issues": {
                    "shop-ui": [
                        issue(
                            "shop-ui",
                            1,
                            "Waits for https://github.com/acme/shop-server/pull/10",
                            assignee="aki",
                        ),
                        issue("shop-ui", 2, "Done in acme/shop-server#11"),
                        issue("shop-ui", 3, "Follows shop-ui#1 and #2"),
                    ],
                    "shop-ui2": [
                        issue(
                            "shop-ui2", 4, "", "server#10・#12 と masters PR #13 を待つ"
                        )
                    ],
                },
                "states": {
                    "shop-server#10": "OPEN",
                    "shop-server#11": "MERGED",
                    "shop-server#12": "OPEN",
                    "core-masters#13": "OPEN",
                    "shop-ui#1": "OPEN",
                },
            }
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        assert rows is not None
        self.assertEqual(
            [(row["key"], row["assignees"]) for row in rows],
            [
                ("acme/shop-ui#1 <- acme/shop-server#10", ["aki"]),
                ("acme/shop-ui2#4 <- acme/core-masters#13", []),
                ("acme/shop-ui2#4 <- acme/shop-server#10", []),
                ("acme/shop-ui2#4 <- acme/shop-server#12", []),
            ],
        )

    def test_a_reference_to_a_missing_number_does_not_hide_the_other_waits(
        self,
    ) -> None:
        result, rows = self.run_check(
            {
                "repos": ["shop-ui", "shop-server"],
                "issues": {
                    "shop-ui": [issue("shop-ui", 1, "shop-server#10 shop-server#999")]
                },
                "states": {"shop-server#10": "OPEN"},
            }
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        assert rows is not None
        self.assertEqual(
            [row["key"] for row in rows], ["acme/shop-ui#1 <- acme/shop-server#10"]
        )

    def test_an_unreadable_repository_fails_instead_of_reporting_fewer_waits(
        self,
    ) -> None:
        result, rows = self.run_check(
            {
                "repos": ["shop-ui", "desk-ui", "shop-server"],
                "unreadable": "desk-ui",
                "issues": {"shop-ui": [issue("shop-ui", 1, "shop-server#10")]},
                "states": {"shop-server#10": "OPEN"},
            }
        )
        self.assertEqual(result.returncode, 1)
        self.assertIsNone(rows)
        self.assertIn("acme/desk-ui", result.stderr)

    def test_a_server_state_github_refuses_fails_instead_of_ending_the_wait(self) -> None:
        result, rows = self.run_check({
            "repos": ["shop-ui", "shop-server", "core-masters"],
            "issues": {"shop-ui": [issue("shop-ui", 1, "shop-server#10 core-masters#13")]},
            "states": {"shop-server#10": "OPEN", "core-masters#13": "FORBIDDEN"}})
        self.assertEqual(result.returncode, 1)
        self.assertIsNone(rows)
        self.assertIn("cannot read core-masters", result.stderr)

    def test_reads_references_written_next_to_japanese_text(self) -> None:
        for body in ("対応はshop-server#10待ち", "shop-server#9とshop-server#10", "shop-server の #9・#10 の後",
                     "acme/shop-server の PR #10を待つ"):
            with self.subTest(body=body):
                result, rows = self.run_check({
                    "repos": ["shop-ui", "shop-server"], "issues": {"shop-ui": [issue("shop-ui", 1, body)]},
                    "states": {"shop-server#9": "CLOSED", "shop-server#10": "OPEN"}})
                self.assertEqual(result.returncode, 0, result.stderr)
                assert rows is not None
                self.assertEqual([row["key"] for row in rows], ["acme/shop-ui#1 <- acme/shop-server#10"])

    def test_numbers_chained_to_a_url_belong_to_the_same_repository(self) -> None:
        result, rows = self.run_check({
            "repos": ["shop-ui", "shop-server"],
            "issues": {"shop-ui": [issue("shop-ui", 1, "https://github.com/acme/shop-server/issues/10・#12")]},
            "states": {"shop-server#10": "CLOSED", "shop-server#12": "OPEN"}})
        self.assertEqual(result.returncode, 0, result.stderr)
        assert rows is not None
        self.assertEqual([row["key"] for row in rows], ["acme/shop-ui#1 <- acme/shop-server#12"])


if __name__ == "__main__":
    unittest.main()
