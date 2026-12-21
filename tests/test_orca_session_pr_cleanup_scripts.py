import argparse
from contextlib import nullcontext, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"
sys.path.insert(0, str(SCRIPTS))
import close_tabs
import pr_cleanup


class CompletedPrCleanupTests(unittest.TestCase):
    def test_paired_unsure_checkout_is_removed_only_after_git_and_tabs_clear(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = argparse.Namespace(inbox=root / "inbox", claude_projects=root / "projects",
                                      state_file=root / "state", decisions_file=root / "decisions",
                                      ask_answers=root / "answers", from_file=None, cleanup_preview=False)
            path, handle, head = "/w/app/lane", "term_lane", "a" * 40
            identity = "wt2:remote:lane"
            row = {"path": path, "repo": "app", "environment": "paired", "orca_identity": identity,
                   "class": "unsure", "scanned_at": "2026-12-21T00:00:00Z", "agent_ownership_observed": True,
                   "pr": {"number": 8, "state": "MERGED"}, "git": {"github": "acme/app"},
                   "terminals": [{"handle": handle, "agent": "codex"}],
                   "done_cards": [{"handle": handle, "agent": "codex", "composer_empty": True}]}
            workspace = {"identity": {"key": identity}, "path": path, "head": head}
            host = close_tabs.OrcaTabs("fixture-orca")

            def batch(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                self.assertEqual(command[-2:], ["paired", "zsh -l -s"])
                if "--confirm-gone" in str(kwargs["input"]):
                    return subprocess.CompletedProcess(command, 0, json.dumps({
                        "worktree": path, "gone": True, "in_orca": False, "on_disk": False
                    }, indent=2) + "\n", "")
                self.assertIn("--base" if reopened else "--pr-head", str(kwargs["input"]))
                result = {"worktree": path, "ok": not blocker,
                          "checkout": {"head": head, "unpushed": 0, "github": "acme/app"},
                          "blockers": [blocker] if blocker else [], "processes": []}
                return subprocess.CompletedProcess(command, int(bool(blocker)), json.dumps(result, indent=2) + "\n", "")

            cases = (("1 uncommitted changes", False, False, False),
                     ("Codex の外部イベント待ちの再開情報があります", False, False, False),
                     ("", True, False, False), ("", False, True, False),
                     ("", False, False, False), ("", False, False, True))
            for blocker, draft, reopened, report_only in cases:
                state = {"state": "CLOSED" if reopened else "MERGED", "headRefOid": head}
                github = [state, {**state, "state": "OPEN"}] if reopened else [state]
                cleanup_row = {**row, "pr": None, "git": {}} if report_only else row
                args.done_handle = handle if report_only else None
                args.done_pr = pr_cleanup.reported_pr("Merged https://github.com/Acme/app/pull/8", "Acme/app")
                with (self.subTest(blocker=blocker, draft=draft, reopened=reopened, report_only=report_only),
                      patch.object(pr_cleanup.merged_pr_head, "gh_json",
                                   side_effect=github),
                      patch.object(pr_cleanup.subprocess, "run", side_effect=batch),
                      patch.object(pr_cleanup, "delivery_lock", return_value=nullcontext()),
                      patch.object(host, "agent_changes", return_value=[]),
                      patch.object(host, "terminals", side_effect=[[{"handle": handle}], [], []]),
                      patch.object(host, "run", return_value={"worktree": workspace}) as run,
                      patch.object(close_tabs, "close_one", return_value=(not draft, "term_lane: KEPT -> 未送信の入力" if
                                                                         draft else "term_lane: CLOSED")) as close,
                      redirect_stdout(io.StringIO()) as out):
                    pr_cleanup.cleanup(cleanup_row, args, host)
                if blocker or draft or reopened:
                    self.assertIn("WORKTREE KEPT", out.getvalue())
                    self.assertEqual(close.call_count, int(draft or reopened))
                    if reopened:
                        self.assertTrue(close.call_args.kwargs["preview"])
                        self.assertIn("PR の状態", out.getvalue())
                    self.assertTrue(all(call.args[2] == "show" for call in run.call_args_list))
                else:
                    self.assertIn("WORKTREE REMOVED (in_orca=false, on_disk=false)", out.getvalue())
                    self.assertEqual([call.kwargs["preview"] for call in close.call_args_list], [True, False])
                    run.assert_called_with("paired", "worktree", "rm", "--worktree", f"identity:{identity}")

    def test_done_report_requires_its_own_tab_and_respects_an_open_ask(self) -> None:
        row = {"path": "/w/app/lane", "class": "unsure", "done_cards": [{"handle": "term_done"}]}
        self.assertIsNone(pr_cleanup.pending(row, "term_done"))
        self.assertIn("報告元", pr_cleanup.pending(row, "term_old") or "")
        self.assertIn("開いた ask", pr_cleanup.pending({**row, "cleanup_blockers": ["開いた ask ask1"]}, "term_done") or "")
