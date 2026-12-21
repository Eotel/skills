import argparse
from contextlib import nullcontext, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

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

            lookup_failed = pr_cleanup.scan_sessions.RUN_LOOKUP_FAILED
            cases = (("1 uncommitted changes", "", False, False),
                     ("Codex の外部イベント待ちの再開情報があります", "", False, False),
                     ("", "未送信の入力", False, False), ("", lookup_failed, False, False),
                     ("", "", True, False), ("", "", False, False), ("", "", False, True))
            for blocker, close_reason, reopened, report_only in cases:
                state = {"state": "CLOSED" if reopened else "MERGED", "headRefOid": head}
                github = [state, {**state, "state": "OPEN"}] if reopened else [state]
                cleanup_row = {**row, "pr": None, "git": {}} if report_only else row
                args.done_handle = handle if report_only else None
                args.done_pr = pr_cleanup.reported_pr("Merged https://github.com/Acme/app/pull/8", "Acme/app")
                owner = Mock()
                with (self.subTest(blocker=blocker, close_reason=close_reason, reopened=reopened,
                                   report_only=report_only),
                      patch.object(pr_cleanup.merged_pr_head, "gh_json",
                                   side_effect=github),
                      patch.object(pr_cleanup.subprocess, "run", side_effect=batch),
                      patch.object(pr_cleanup, "delivery_lock", return_value=nullcontext(owner)),
                      patch.object(host, "agent_changes", return_value=[]),
                      patch.object(host, "terminals", side_effect=[[{"handle": handle}], [], []]),
                      patch.object(host, "run", return_value={"worktree": workspace}) as run,
                      patch.object(close_tabs, "close_one", return_value=(not close_reason,
                                   f"term_lane: KEPT -> {close_reason}" if close_reason else "term_lane: CLOSED")) as close,
                      redirect_stdout(io.StringIO()) as out):
                    self.assertEqual(pr_cleanup.cleanup(cleanup_row, args, host), close_reason != lookup_failed)
                if blocker or close_reason or reopened:
                    self.assertIn("WORKTREE KEPT", out.getvalue())
                    self.assertEqual(close.call_count, int(bool(close_reason or reopened)))
                    if reopened:
                        self.assertTrue(close.call_args.kwargs["preview"])
                        self.assertIn("PR の状態", out.getvalue())
                    self.assertTrue(all(call.args[2] == "show" for call in run.call_args_list))
                    owner.assert_not_called()
                else:
                    self.assertIn("WORKTREE REMOVED (in_orca=false, on_disk=false)", out.getvalue())
                    self.assertEqual([call.kwargs["preview"] for call in close.call_args_list], [True, False])
                    owner.assert_called_once_with({"action": "remove", "pr": state, "head": head,
                                                   "expected_repo": "acme/app" if report_only else None})

    def test_done_report_requires_its_own_tab_and_respects_an_open_ask(self) -> None:
        row = {"path": "/w/app/lane", "class": "unsure", "done_cards": [{"handle": "term_done"}]}
        self.assertIsNone(pr_cleanup.pending(row, "term_done"))
        self.assertIn("報告元", pr_cleanup.pending(row, "term_old") or "")
        self.assertIn("開いた ask", pr_cleanup.pending({**row, "cleanup_blockers": ["開いた ask ask1"]}, "term_done") or "")

    def test_final_orca_read_cannot_hide_a_new_untracked_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory).resolve()
            subprocess.run(["git", "init", "-q", str(checkout)], capture_output=True, check=True)
            row = {"path": str(checkout)}
            head = "a" * 40
            host = close_tabs.OrcaTabs("fixture-orca")

            def terminals(environment: str | None, path: str) -> list[dict]:
                (checkout / "draft.txt").write_text("keep this\n")
                return []

            with (patch.object(pr_cleanup, "check_checkout", return_value=head),
                  patch.object(host, "terminals", side_effect=terminals),
                  patch.object(host, "run") as run):
                with self.assertRaisesRegex(ValueError, "Git の変更"):
                    pr_cleanup.remove_locked(row, host, "identity:fixture", {"pr": {}, "head": head})
            run.assert_not_called()
