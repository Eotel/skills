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
import hourly_read
import inbox_watch_service
import pr_cleanup
import rm_check
import scan_sessions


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

    def test_completed_without_agent_marks_clean_done_or_comment_rows_finished(self) -> None:
        base = {"path": "/w/app/lane", "repo": "app", "class": "stalled",
                "reasons": [scan_sessions.NO_SESSION_REASON], "agents": [], "terminals": [],
                "git": {"dirty": 0, "unpushed": 0}, "cleanup_blockers": []}
        by_done = {**base, "inbox": {"done": {"at": "2026-12-20T00:00:00Z", "text": "done"}}}
        by_comment = {**base, "comment": "作業完了"}
        dirty = {**by_done, "git": {"dirty": 1, "unpushed": 0}}
        unpushed = {**by_done, "git": {"dirty": 0, "unpushed": 1}}
        with_ask = {**by_done, "cleanup_blockers": ["開いた ask a1"]}
        with_keep = {**by_comment, "comment": "完了だが残す"}
        with_agent = {**by_done, "terminals": [{"handle": "term_a", "agent": "claude"}]}
        rows = scan_sessions.mark_completed_without_agent(
            [by_done, by_comment, dirty, unpushed, with_ask, with_keep, with_agent]
        )
        self.assertEqual([row["class"] for row in rows],
                         ["finished", "finished", "stalled", "stalled", "stalled", "stalled", "stalled"])
        self.assertTrue(pr_cleanup.removable_finished(rows[0]))
        self.assertTrue(pr_cleanup.removable_finished(rows[1]))

    def test_no_pr_finished_worktree_archives_records_and_removes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "lane"
            checkout.mkdir()
            subprocess.run(["git", "init", "-q", str(checkout)], capture_output=True, check=True)
            head = "b" * 40
            row = {"path": str(checkout), "repo": "app", "orca_identity": "wt2:local:lane",
                   "class": "finished", "scanned_at": "2026-12-21T00:00:00Z", "agent_ownership_observed": True,
                   "agents": [], "terminals": [], "git": {"dirty": 0, "unpushed": 0}}
            host = close_tabs.OrcaTabs("fixture-orca")
            seen_args: list[list[str]] = []

            def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                seen_args.append(argv)
                if "--archive-scratch" in argv:
                    result = {"worktree": str(checkout), "ok": True, "blockers": [], "processes": [],
                              "review": [], "records": [], "held": [], "checkout": {"head": head, "unpushed": 0}}
                else:
                    result = {"worktree": str(checkout), "ok": False, "blockers": [], "processes": [],
                              "review": [".yomiyasu/ (not in main checkout)"],
                              "records": [{"path": ".yomiyasu/", "kind": "notes"}],
                              "held": [], "reasons": ["work record to move with --archive-scratch: .yomiyasu/ (notes)"],
                              "checkout": {"head": head, "unpushed": 0}}
                return subprocess.CompletedProcess(argv, 0 if result["ok"] else 1, json.dumps(result, indent=2) + "\n", "")

            with patch.object(pr_cleanup.subprocess, "run", side_effect=fake_run):
                self.assertEqual(pr_cleanup.check_checkout(row, None, set(), None, archive_scratch=False), head)
                self.assertNotIn("--archive-scratch", seen_args[-1])
                with (patch.object(host, "terminals", return_value=[]),
                      patch.object(host, "run") as orca_run,
                      patch.object(rm_check, "git", side_effect=[
                          subprocess.CompletedProcess([], 0, "", ""),
                          subprocess.CompletedProcess([], 0, head + "\n", ""),
                      ])):
                    pr_cleanup.remove_locked(row, host, "identity:wt2:local:lane", {"pr": None, "head": head})
                self.assertIn("--archive-scratch", seen_args[-1])
                orca_run.assert_called_once_with(None, "worktree", "rm", "--worktree", "identity:wt2:local:lane")

    def test_check_checkout_keeps_held_files_even_with_records(self) -> None:
        head = "c" * 40
        row = {"path": "/w/app/lane", "scanned_at": "2026-12-21T00:00:00Z"}
        result = {"worktree": "/w/app/lane", "ok": False, "blockers": [], "processes": [],
                  "review": [".yomiyasu/", ".DS_Store"],
                  "records": [{"path": ".yomiyasu/", "kind": "notes"}],
                  "held": [{"path": ".DS_Store", "kind": "unknown"}],
                  "reasons": ["判断が要るファイル: .DS_Store"],
                  "checkout": {"head": head, "unpushed": 0}}
        with patch.object(pr_cleanup.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 1, json.dumps(result, indent=2) + "\n", "")):
            with self.assertRaisesRegex(ValueError, "判断が要るファイル"):
                pr_cleanup.check_checkout(row, None, set(), None, archive_scratch=False)

    def test_alert_plist_includes_usr_local_bin_and_paused_hold_timeout_scales(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            payload = inbox_watch_service.plistlib.loads(inbox_watch_service.alert_plist_bytes(
                root, python="/test/bin/python3", tools=("/o/bin/orca",)))
            self.assertIn("/usr/local/bin", payload["EnvironmentVariables"]["PATH"].split(":"))
        with patch.object(rm_check.os, "getloadavg", return_value=(5.0, 5.0, 5.0)):
            self.assertEqual(rm_check.paused_hold_timeout(), 60.0)
        with patch.object(rm_check.os, "getloadavg", return_value=(40.0, 40.0, 40.0)):
            self.assertEqual(rm_check.paused_hold_timeout(), 120.0)
        with patch.object(rm_check.os, "getloadavg", return_value=(100.0, 100.0, 100.0)):
            self.assertEqual(rm_check.paused_hold_timeout(), 180.0)

    def test_write_cleanup_ask_groups_remaining_worktrees_with_numbered_recommended_questions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            rows = [
                {"path": "/w/app/retained", "repo": "app", "class": "finished",
                 "removal_decision": {"allows_removal": False, "decided_at": "2026-11-17T00:00:00Z", "answer": "残す"}},
                {"path": "/w/app/unanswered", "repo": "app", "class": "waiting", "pr": {"state": "MERGED"},
                 "cleanup_blockers": ["提示済み・未回答 user:unanswered::waiting-1216"]},
                {"path": "/w/app/nested", "repo": "app", "class": "finished"},
                {"path": "/w/app/dirty-done", "repo": "app", "class": "stalled", "agents": [], "terminals": [],
                 "inbox": {"done": {"at": "2026-12-20T00:00:00Z"}}, "git": {"dirty": 2, "unpushed": 0}},
                {"path": "/w/app/auto", "repo": "app", "class": "finished", "automation_blocker": "自動実行"},
            ]
            cf_lines = [
                "nested: WORKTREE KEPT -> worktrees of other repositories remain inside: local-deps/lib",
                "auto: WORKTREE KEPT -> 自動実行",
            ]
            total, summary = hourly_read.write_cleanup_ask(rows, cf_lines, out)
            self.assertEqual(total, 4)
            self.assertIn("期限なし残す 1・未回答の削除伺い 1・条件外の残存 2", summary)
            text = (out / "cleanup-ask.md").read_text(encoding="utf-8")
            self.assertIn("## 問 1.", text)
            self.assertIn("## 問 2.", text)
            self.assertIn("## 問 3.", text)
            self.assertIn("- 1. 推奨:", text)
            self.assertIn("dirty-done", text)
            self.assertNotIn("auto", text)
