import argparse
from collections.abc import Callable
from contextlib import AbstractContextManager, closing, nullcontext, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import sqlite3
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
    def test_open_board_items_exclude_worktree_from_cleanup_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            board = root / "board.sqlite3"
            path = str(root / "lane")
            other = str(root / "other")
            with closing(sqlite3.connect(board)) as db, db:
                db.execute("CREATE TABLE commitment (id TEXT, kind TEXT, lane TEXT, host TEXT, data TEXT, state TEXT)")
                db.executemany("INSERT INTO commitment VALUES (?, ?, ?, ?, ?, ?)", [
                    ("a", "ask", "lane", "fixture-mac", '{"worktree":"lane","repo":"app"}', "asking"),
                    ("b", "hold", None, None, json.dumps({"worktree": path}), "open"),
                    ("c", "follow_up", "lane", "fixture-mac", '{"worktree":"lane","repo":"app"}', "open"),
                    ("d", "follow_up", other, None, "{}", "closed"),
                    ("e", "follow_up", str(root / "dirty"), None, "{}", "open"),
                ])
            source = root / "scan.json"
            row = {"path": path, "repo": "app", "class": "finished", "orca_identity": "fixture",
                   "agent_ownership_observed": True, "pr": {"number": 1, "state": "MERGED"}}
            source.write_text(json.dumps([row, {**row, "path": other, "orca_identity": "other"}]))
            args = ["--from", str(source), "--state-file", str(root / "state.json"),
                    "--inbox", str(root / "inbox"), "--ask-answers", str(root / "answers"),
                    "--decisions-file", str(root / "decisions"), "--verdicts", str(root / "verdicts")]
            with (patch.dict("os.environ", {"ORCA_BOARD_DB": str(board), "TRIAGE_HOST": "fixture-mac",
                                            "TRIAGE_HOLDS": str(root / "holds.sqlite")}),
                  patch.object(pr_cleanup, "cleanup_with_previous_keep", return_value=None) as cleanup):
                for options, status in [(["--rm-specs"], 0), (["--rm-specs", "--row", "app/lane"], 1),
                                        (["--close-finished"], 0)]:
                    with (self.subTest(options=options), redirect_stdout(io.StringIO()) as out,
                          redirect_stderr(io.StringIO()) as err):
                        self.assertEqual(scan_sessions.main([*args, *options]), status)
                        if options == ["--rm-specs"]:
                            self.assertEqual(out.getvalue().splitlines(), [f"{other} 1"])
                        else:
                            self.assertEqual(out.getvalue(), "")
                        for item in ("ask a", "hold b", "follow_up c"):
                            self.assertIn(f"ボードで未解決の {item}", err.getvalue())
                        self.assertNotIn("ボードで未解決の follow_up d", err.getvalue())
                saved = [{**row, "cleanup_blockers": [f"提示済み・未回答 remove:{path}"]},
                         {**row, "path": str(root / "dirty"), "comment": "完了", "git": {"dirty": 1}},
                         {**row, "path": other, "comment": "完了", "git": {"dirty": 1}}]
                count, _ = hourly_read.write_cleanup_ask(saved, [], root, state_file=root / "state.json")
                self.assertEqual(count, 1)
                result = json.loads((root / "cleanup-ask.json").read_text())
                self.assertEqual(result["unanswered_removal"], [])
                self.assertEqual([item["path"] for item in result["kept_worktrees"]], [other])
                self.assertNotIn("app/dirty", (root / "cleanup-ask.md").read_text())
            self.assertEqual([call.args[0]["path"] for call in cleanup.call_args_list], [other])

    def test_unavailable_board_blocks_specs_and_prevents_a_misleading_cleanup_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            row = {"path": str(root / "lane"), "class": "finished", "comment": "完了", "git": {"dirty": 1}}
            source = root / "scan.json"
            source.write_text(json.dumps([row]))
            state = root / "state.json"
            args = ["--from", str(source), "--state-file", str(state), "--inbox", str(root / "inbox"),
                    "--ask-answers", str(root / "answers"), "--decisions-file", str(root / "decisions"),
                    "--verdicts", str(root / "verdicts"), "--rm-specs"]
            for board in (root / "missing.sqlite", root / "bad.sqlite"):
                if board.name == "bad.sqlite":
                    board.write_text("invalid SQLite database")
                with (self.subTest(board=board.name),
                      patch.dict("os.environ", {"ORCA_BOARD_DB": str(board), "TRIAGE_HOLDS": str(root / "holds.sqlite")}),
                      redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
                    self.assertEqual(scan_sessions.main(args), 0)
                    self.assertEqual(out.getvalue(), "")
                    self.assertIn("ボードの後追い・保留・ask を照合できない", err.getvalue())
                    with self.assertRaisesRegex(ValueError, "ボードの後追い・保留・ask を照合できない"):
                        hourly_read.write_cleanup_ask([row], [], root, state_file=state)
                    self.assertFalse((root / "cleanup-ask.json").exists())

    def test_remote_cleanup_checkpoint_rechecks_commitments_added_after_the_request(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            board = root / "board.sqlite3"
            with closing(sqlite3.connect(board)) as db, db:
                db.execute("CREATE TABLE commitment (id TEXT, kind TEXT, lane TEXT, host TEXT, data TEXT, state TEXT)")
            row = {"path": "/fixture/lane", "environment": "paired-mac", "orca_identity": "fixture",
                   "class": "finished", "scanned_at": "2026-12-21T00:00:00Z", "agent_ownership_observed": True,
                   "pr": {"number": 1, "state": "MERGED", "repository": "acme/app"}}
            fixture = """
from contextlib import closing
import json
import sqlite3
import sys

configuration = json.loads(sys.stdin.readline())
assert configuration["board_checkpoint"]
print(json.dumps({"ready": True, "board_checkpoint": True}), flush=True)
assert json.loads(sys.stdin.readline())["action"] == "remove"
with closing(sqlite3.connect(sys.argv[1])) as db, db:
    db.execute("INSERT INTO commitment VALUES ('late', 'follow_up', '/fixture/lane', 'lead-mac', '{}', 'open')")
print(json.dumps({"checkpoint": "board"}), flush=True)
decision = json.loads(sys.stdin.readline())
if decision["ok"]:
    raise AssertionError("A late follow-up must deny removal")
print(json.dumps(decision), flush=True)
"""

            def delivery(item: dict, orca: str,
                         authorize: Callable[[], None]) -> AbstractContextManager[pr_cleanup.Owner]:
                return pr_cleanup.hold_delivery([sys.executable, "-c", fixture, str(board)], item, None, orca, authorize)

            args = argparse.Namespace(state_file=root / "state.json", inbox=root / "inbox",
                                      decisions_file=root / "decisions", ask_answers=root / "answers",
                                      claude_projects=root / "projects", from_file=None,
                                      cleanup_preview=False, close_finished=True)
            host = close_tabs.OrcaTabs("fixture-orca")
            head = "a" * 40
            workspace = {"path": row["path"], "identity": {"key": row["orca_identity"]}, "head": head}
            with (patch.dict("os.environ", {"ORCA_BOARD_DB": str(board), "TRIAGE_HOLDS": str(root / "holds.sqlite")}),
                  patch.object(pr_cleanup, "delivery_lock", side_effect=delivery),
                  patch.object(pr_cleanup.merged_pr_head, "gh_json", return_value={"state": "MERGED", "headRefOid": head}),
                  patch.object(close_tabs, "moved_after_scan", return_value=[]),
                  patch.object(host, "run", return_value={"worktree": workspace}),
                  patch.object(host, "terminals", return_value=[]), patch.object(host, "agent_changes", return_value=[]),
                  redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
                pr_cleanup.cleanup(row, args, host, label=scan_sessions.row_identity(row))
                self.assertIn("ボードで未解決の follow_up late", err.getvalue())
                count, _ = hourly_read.write_cleanup_ask([row], out.getvalue().splitlines(), root,
                                                         state_file=args.state_file)
                self.assertEqual(count, 0)

    def test_archive_retains_original_if_the_deadline_passes_before_removal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, target = root / "lane" / ".yomiyasu", root / "archive" / "copy"
            source.mkdir(parents=True)
            (source / "notes.md").write_text("original\n")
            with patch.object(rm_check.time, "time", side_effect=[100, 102]):
                result = rm_check.archive(source, target, source.parent, deadline_at=101)
            self.assertFalse(result["verified"])
            self.assertIn("片付けの時間上限", result["error"])
            self.assertTrue((source / "notes.md").is_file())
            self.assertTrue((target / "notes.md").is_file())
            manifest = (target.parent / rm_check.ARCHIVE_MANIFEST).read_text().splitlines()
            self.assertTrue(json.loads(manifest[-1])["source_retained"])

    def test_close_finished_reuses_only_unchanged_git_holds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo, checkout = root / "repo", root / "lane"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.test", "commit", "-qm", "initial", "--allow-empty"],
                           check=True)
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "--quiet", "--detach", str(checkout)],
                           check=True)
            (checkout / "original.txt").write_text("save\n")
            source = root / "scan.json"
            row = {"path": str(checkout), "class": "finished", "orca_identity": "wt:fixture", "agent_ownership_observed": True,
                   "pr": {"number": 1, "state": "MERGED"}, "closable": [], "terminals": []}
            source.write_text(json.dumps([row]))
            state = root / "state.json"
            argv = ["--from", str(source), "--state-file", str(state), "--inbox", str(root / "inbox"),
                    "--ask-answers", str(root / "answers"), "--decisions-file", str(root / "decisions"),
                    "--verdicts", str(root / "verdicts"), "--close-finished"]

            def check(item: dict, args: argparse.Namespace, host: close_tabs.OrcaTabs, *,
                      label: str, remember_keep: Callable[[str], None], deadline_at: float) -> bool:
                result = subprocess.run(["git", "-C", item["path"], "status", "--porcelain", "-uall"],
                                        check=True, capture_output=True, text=True)
                self.assertEqual(len(result.stdout.splitlines()), 1)
                remember_keep("1 uncommitted changes")
                return True

            with (patch.dict("os.environ", {"TRIAGE_HOLDS": str(root / "holds.sqlite")}),
                  patch.object(pr_cleanup, "cleanup", side_effect=check) as cleanup, redirect_stdout(io.StringIO()) as output):
                self.assertEqual(scan_sessions.main(argv), 0)
                self.assertEqual(scan_sessions.main(argv), 0)
                cleanup.assert_called_once()
                self.assertIn("前回と同じ・再検査省略", output.getvalue())
                (checkout / "original.txt").rename(checkout / "replacement.txt")
                self.assertEqual(scan_sessions.main(argv), 0)
                self.assertEqual(cleanup.call_count, 2)
                row["pr"]["state"] = "CLOSED"
                source.write_text(json.dumps([row]))
                self.assertEqual(scan_sessions.main(argv), 0)
                self.assertEqual(cleanup.call_count, 3)
            kept = json.loads((root / "state.json.close-finished.json").read_text())["kept"][str(checkout)]
            self.assertEqual(kept["reason"], "1 uncommitted changes")
            self.assertEqual(kept["snapshot"]["pr"]["state"], "CLOSED")
            self.assertIn("? replacement.txt", kept["snapshot"]["status"])

    def test_remove_lock_rechecks_the_deadline_after_reading_the_checkout(self) -> None:
        host = close_tabs.OrcaTabs("fixture-orca")
        row = {"path": "/fixture"}
        head = "a" * 40

        def git(path: str, operation: str, *options: str) -> subprocess.CompletedProcess[str]:
            output = head if operation == "rev-parse" else ""
            return subprocess.CompletedProcess(["git", operation], 0, output, "")

        with (patch.object(pr_cleanup.rm_check.time, "time", side_effect=[10.0, 12.0]),
              patch.object(pr_cleanup, "check_checkout", return_value=head),
              patch.object(pr_cleanup.rm_check, "git", side_effect=git),
              patch.object(host, "terminals", return_value=[]), patch.object(host, "run") as run):
            with self.assertRaisesRegex(TimeoutError, "片付けの時間上限"):
                pr_cleanup.remove_locked(row, host, "identity:fixture", {"head": head, "deadline_at": 11.0})
        run.assert_not_called()

    def test_close_finished_checks_deferred_rows_before_retrying_a_timed_out_row(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows = [{"path": str(root / name), "class": "finished", "orca_identity": name}
                    for name in ("slow", "next", "last")]
            source = root / "scan.json"
            source.write_text(json.dumps(rows))
            args = argparse.Namespace(from_file=str(source), orca="fixture-orca", state_file=root / "state.json",
                                      claude_projects=root / "projects", inbox=root / "inbox", cleanup_budget=0.6)
            checked: list[str] = []

            def check(row: dict, *args: object, **kwargs: object) -> bool:
                checked.append(Path(row["path"]).name)
                if checked[-1] == "slow":
                    subprocess.run([sys.executable, "-c", "import time; time.sleep(5)"], check=True)
                return True

            with patch.object(pr_cleanup, "cleanup", side_effect=check), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(scan_sessions.close_finished(rows, args), 0)
                self.assertEqual(checked, ["slow"])
                self.assertIn("未検査 2 件・中断 1 件（次の回へ）", out.getvalue())
                self.assertEqual(scan_sessions.close_finished(rows, args), 0)
                self.assertEqual(checked, ["slow", "next", "last", "slow"])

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
                    recorded: list[str] = []
                    self.assertEqual(pr_cleanup.cleanup(cleanup_row, args, host, remember_keep=recorded.append),
                                     close_reason != lookup_failed)
                    self.assertEqual(recorded, [blocker] if blocker == "1 uncommitted changes" else [])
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
        incomplete_comment = {**base, "comment": "Backlog返信は未完了"}
        partial_comment = {**base, "comment": "調査完了。修正はこれから"}
        after_complete_comment = {**base, "comment": "削除完了後に確認"}
        reused_done = {**base, "git": {"dirty": 0, "unpushed": 0, "head_at": "2026-12-21T00:00:00Z"},
                       "inbox": {"done": {"at": "2026-12-20T00:00:00Z", "text": "old done"}}}
        other_mac_done = {**base, "inbox": {"done": {"at": "2026-12-20T00:00:00Z", "host": "other-mac", "text": "done"}}}
        remote_done = {**base, "environment": "mbp16", "comment": "完了: 作業済み",
                       "git": {"dirty": None, "unpushed": None}}
        dirty = {**by_done, "git": {"dirty": 1, "unpushed": 0}}
        unpushed = {**by_done, "git": {"dirty": 0, "unpushed": 1}}
        with_ask = {**by_done, "cleanup_blockers": ["開いた ask a1"]}
        with_keep = {**by_comment, "comment": "完了だが残す"}
        with_agent = {**by_done, "terminals": [{"handle": "term_a", "agent": "claude"}]}
        rows = scan_sessions.mark_completed_without_agent([
            by_done, by_comment, incomplete_comment, partial_comment, after_complete_comment,
            reused_done, other_mac_done, remote_done, dirty, unpushed, with_ask, with_keep, with_agent,
        ])
        self.assertEqual(
            [row["class"] for row in rows],
            ["finished", "finished", "stalled", "stalled", "stalled",
             "stalled", "stalled", "finished", "stalled", "stalled", "stalled", "stalled", "stalled"],
        )
        self.assertTrue(pr_cleanup.removable_finished(rows[0]))
        self.assertTrue(pr_cleanup.removable_finished(rows[1]))
        self.assertTrue(pr_cleanup.removable_finished(rows[7]))

    def test_backlog_follow_up_hold_blocks_worktree_without_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wt = root / "lane"
            wt.mkdir()
            (wt / ".git").write_text("gitdir: /tmp/fake\n")
            holds = root / "holds.sqlite"
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(holds)) as conn:
                conn.execute(
                    "CREATE TABLE holds (id TEXT PRIMARY KEY, handle TEXT, environment TEXT, "
                    "condition_kind TEXT, condition_value TEXT, release_by TEXT, may_continue TEXT, "
                    "instruction TEXT, created_at REAL, alert_after REAL, status TEXT, released_at REAL)"
                )
                conn.execute(
                    "INSERT INTO holds VALUES ('h1', 'term_gone', 'local', 'backlog-comment', 'KEY-1', "
                    "'watch', ?, 'follow-up:backlog:KEY-1:123 reply', 100.0, 200.0, 'active', NULL)",
                    (f"worktree:{wt}",),
                )
                conn.commit()
            row = {"path": str(wt), "repo": "app", "class": "stalled",
                   "reasons": [scan_sessions.NO_SESSION_REASON], "agents": [], "terminals": [],
                   "comment": "完了", "git": {"dirty": 0, "unpushed": 0}, "agent_ownership_observed": True}
            with patch.object(scan_sessions.inbox_read, "holds_path", return_value=holds):
                constrained = scan_sessions.with_cleanup_constraints([row], root / "state", root / "decisions")
                marked = scan_sessions.mark_completed_without_agent(constrained)
            self.assertEqual(marked[0]["class"], "blocked")
            self.assertTrue(any("保留中:" in b for b in marked[0]["cleanup_blockers"]))

    def test_live_comment_change_and_live_inbox_reverify_completion_basis(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inbox = root / "inbox.jsonl"
            local_host = scan_sessions.socket.gethostname()
            inbox.write_text(
                json.dumps({"kind": "done", "repo": "app", "worktree": "lane", "host": local_host,
                            "ts": "2026-12-20T01:00:00Z", "text": "local done"}) + "\n"
                + json.dumps({"kind": "done", "repo": "app", "worktree": "lane", "host": "mbp16",
                              "ts": "2026-12-21T01:00:00Z", "text": "remote done"}) + "\n",
                encoding="utf-8",
            )
            row = {"path": "/w/app/lane", "repo": "app", "class": "finished", "completed_without_agent": True,
                   "inbox": {"done": {"at": "2026-12-20T01:00:00Z", "host": local_host, "text": "local done"}}}
            # Newer report from another Mac must not shadow local Mac's done report.
            self.assertTrue(pr_cleanup.verify_completion_basis(row, "", require_basis=True, inbox=inbox))
            # Emptying inbox removes the saved done basis.
            inbox.write_text("", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "再確認できない"):
                pr_cleanup.verify_completion_basis(row, "", require_basis=True, inbox=inbox)
            with self.assertRaisesRegex(ValueError, "未完了"):
                pr_cleanup.verify_completion_basis(row, "Backlog返信は未完了", require_basis=True)
            pr_cleanup.verify_completion_basis(row, "完了: 対応済み", require_basis=True, inbox=inbox)

    def test_the_preview_passes_settings_that_the_removal_backs_up(self) -> None:
        row = {"path": "/w/lane", "scanned_at": "2026-12-24T00:00:00Z"}
        head = "b" * 40
        for held, expected in (([".env", "apps/web/.env.local"], head), ([".env", ".tmp/"], None)):
            result = {"worktree": row["path"], "ok": False, "blockers": [], "processes": [], "records": [],
                      "review": [f"{path} (not in main checkout)" for path in held],
                      "held": [{"path": path, "kind": "setting",
                                **({} if path == ".tmp/" else {"backup": [path]})} for path in held],
                      "reasons": ["判断が要るファイル"], "checkout": {"head": head, "unpushed": 0}}
            with self.subTest(held=held), patch.object(pr_cleanup, "run_check", return_value=result):
                if expected:
                    self.assertEqual(pr_cleanup.check_checkout(row, None, set(), None), expected)
                else:
                    with self.assertRaises(ValueError):
                        pr_cleanup.check_checkout(row, None, set(), None)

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
                self.assertNotIn("--archive-scratch", seen_args[-2])
                self.assertIn("--archive-scratch", seen_args[-1])
                orca_run.assert_called_once_with(None, "worktree", "rm", "--worktree", "identity:wt2:local:lane")

    def test_ended_pr_detaches_local_deps_before_removing_the_parent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            row = {"path": directory, "scanned_at": "2026-12-23T00:00:00Z"}
            head = "b" * 40
            pr = {"state": "MERGED", "headRefOid": head}
            host = Mock()
            host.terminals.return_value = []
            events = []
            planned = {"ok": False, "blockers": [rm_check.NESTED_READY + "copy"], "processes": [],
                       "hourly_local_deps_ready": True, "checkout": {"head": head, "unpushed": 0}}

            def check(row: dict, *options: str) -> dict:
                events.append(options)
                if "--detach-nested" in options:
                    return {**planned, "ok": True, "blockers": [], "hourly_local_deps_ready": False}
                return planned

            host.run.side_effect = lambda *args: events.append(args)
            with (patch.object(pr_cleanup, "run_check", side_effect=check),
                  patch.object(rm_check, "git", side_effect=[subprocess.CompletedProcess([], 0, "", ""),
                                                             subprocess.CompletedProcess([], 0, head, "")])):
                with self.assertRaisesRegex(ValueError, "worktrees of other repositories"):
                    pr_cleanup.check_checkout(row, None, set(), None)
                self.assertNotIn("--hourly-local-deps", events[-1])
                pr_cleanup.remove_locked(row, host, "identity:fixture",
                                         {"pr": pr, "head": head, "hourly_local_deps": True},
                                         authorize=lambda: events.append(("board",)))
            self.assertIn("--hourly-local-deps", events[1])
            self.assertNotIn("--detach-nested", events[1])
            self.assertEqual(events[2], ("board",))
            self.assertIn("--detach-nested", events[3])
            self.assertEqual(events[4:], [("board",), (None, "worktree", "rm", "--worktree", "identity:fixture")])

    def test_preview_labels_local_deps_as_hourly_and_does_not_detach(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = str(root / "lane")
            row = {"path": path, "class": "finished", "orca_identity": "fixture",
                   "scanned_at": "2026-12-23T00:00:00Z",
                   "pr": {"number": 1, "state": "MERGED", "repository": "acme/app"}}
            args = argparse.Namespace(cleanup_preview=True, from_file=None, inbox=root / "inbox",
                                      claude_projects=root / "projects", ask_answers=root / "answers",
                                      state_file=root / "state.json", decisions_file=root / "decisions")
            host = Mock()
            host.run.return_value = {"worktree": {"path": path, "identity": {"key": "fixture"}}}
            host.terminals.return_value = []
            host.agent_changes.return_value = []
            head = "a" * 40
            planned = {"ok": False, "blockers": [rm_check.NESTED_READY + "copy"], "processes": [],
                       "hourly_local_deps_ready": True, "checkout": {"head": head, "unpushed": 0}}
            with (patch.object(pr_cleanup, "run_check", return_value=planned) as check,
                  patch.object(pr_cleanup.merged_pr_head, "gh_json", return_value={"state": "MERGED", "headRefOid": head}),
                  patch.object(scan_sessions, "with_cleanup_constraints", return_value=[row]),
                  patch.object(close_tabs, "moved_after_scan", return_value=[]),
                  redirect_stdout(io.StringIO()) as output):
                self.assertTrue(pr_cleanup.cleanup_locked(row, args, host, label="lane"))
            self.assertEqual(output.getvalue().splitlines(), ["lane: LOCAL-DEPS READY (hourly)"])
            self.assertIn("--hourly-local-deps", check.call_args.args)
            self.assertNotIn("--detach-nested", check.call_args.args)
            host.run.assert_called_once_with(None, "worktree", "show", "--worktree", "identity:fixture")

    def test_hourly_preview_reports_files_that_still_block_removal(self) -> None:
        row = {"path": "/workspace/lane", "scanned_at": "2026-12-23T00:00:00Z"}
        pr = {"state": "MERGED", "headRefOid": "a" * 40}
        nested = rm_check.NESTED_READY + "copy"
        held_reason = "判断が要るファイル: tmp/"
        result = {"ok": False, "blockers": [nested], "processes": [], "review": ["tmp/ (not in main checkout)"],
                  "held": [{"path": "tmp/", "kind": "unknown"}], "reasons": [nested, held_reason],
                  "hourly_local_deps_ready": True}
        with patch.object(pr_cleanup, "run_check", return_value=result):
            with self.assertRaisesRegex(ValueError, "^" + held_reason + "$"):
                pr_cleanup.check_checkout(row, pr, set(), None, hourly_local_deps=True)

    def test_remove_locked_does_not_archive_or_copy_when_container_or_held_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            main = root / "main"
            wt = root / "wt"
            subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
            subprocess.run(["git", "-C", str(main), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(main), "config", "user.name", "Test"], check=True)
            (main / ".gitignore").write_text(".yomiyasu/\n.claude/reviews/\n.claude/settings.local.json\n")
            subprocess.run(["git", "-C", str(main), "add", ".gitignore"], check=True)
            subprocess.run(["git", "-C", str(main), "commit", "-q", "-m", "init"], check=True)
            subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "-b", "lane", str(wt)], check=True)
            head = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()
            (wt / ".yomiyasu").mkdir()
            (wt / ".yomiyasu/note.txt").write_text("keep\n")
            (wt / ".claude/reviews").mkdir(parents=True)
            (wt / ".claude/reviews/r1.md").write_text("review\n")
            (wt / ".claude/settings.local.json").write_text("{}\n")
            row = {"path": str(wt), "scanned_at": "2026-12-21T00:00:00Z"}
            host = close_tabs.OrcaTabs("fixture-orca")
            # Case 1: held file prevents copying .claude/reviews to main or moving .yomiyasu
            result_held = {"worktree": str(wt), "ok": False, "blockers": [], "processes": [], "containers": [],
                           "review": [".yomiyasu/ (not in main checkout)", ".claude/reviews/ (not in main checkout)",
                                      "local.sqlite3 (not in main checkout)"],
                           "records": [{"path": ".yomiyasu/", "kind": "notes"},
                                       {"path": ".claude/reviews/", "kind": "reviews"}],
                           "held": [{"path": "local.sqlite3", "kind": "data"}],
                           "reasons": ["work record to move with --archive-scratch: .yomiyasu/ (notes)",
                                       "判断が要るファイル: local.sqlite3"],
                           "checkout": {"head": head, "unpushed": 0}}
            with patch.object(pr_cleanup.subprocess, "run",
                              return_value=subprocess.CompletedProcess([], 1, json.dumps(result_held, indent=2) + "\n", "")):
                with self.assertRaisesRegex(ValueError, "判断が要るファイル") as caught:
                    pr_cleanup.remove_locked(row, host, "identity:wt", {"pr": None, "head": head})
                self.assertNotIn("--archive-scratch", str(caught.exception))
            self.assertTrue((wt / ".yomiyasu/note.txt").exists())
            self.assertFalse((main / ".claude/reviews/r1.md").exists())
            # Case 2: running container blocks archiving even when only records are present
            result_container = {"worktree": str(wt), "ok": False, "blockers": [], "processes": [],
                                "containers": [{"project": "app", "status": "running(1)"}],
                                "review": [".yomiyasu/ (not in main checkout)"],
                                "records": [{"path": ".yomiyasu/", "kind": "notes"}],
                                "held": [], "reasons": ["Compose app running(1)"],
                                "checkout": {"head": head, "unpushed": 0}}
            with patch.object(pr_cleanup.subprocess, "run",
                              return_value=subprocess.CompletedProcess([], 1, json.dumps(result_container, indent=2) + "\n", "")):
                with self.assertRaisesRegex(ValueError, "Compose"):
                    pr_cleanup.remove_locked(row, host, "identity:wt", {"pr": None, "head": head})
            self.assertTrue((wt / ".yomiyasu/note.txt").exists())
            # Case 3: new terminal appearing before archive keeps .yomiyasu untouched
            result_records_only = {"worktree": str(wt), "ok": False, "blockers": [], "processes": [], "containers": [],
                                   "review": [".yomiyasu/ (not in main checkout)"],
                                   "records": [{"path": ".yomiyasu/", "kind": "notes"}],
                                   "held": [], "reasons": ["work record to move with --archive-scratch: .yomiyasu/ (notes)"],
                                   "checkout": {"head": head, "unpushed": 0}}
            seen_cmds: list[list[str]] = []

            def track_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                seen_cmds.append(argv)
                return subprocess.CompletedProcess(argv, 1, json.dumps(result_records_only, indent=2) + "\n", "")

            with (patch.object(pr_cleanup.subprocess, "run", side_effect=track_run),
                  patch.object(host, "terminals", return_value=[{"handle": "term_new"}])):
                with self.assertRaisesRegex(ValueError, "端末が残っている"):
                    pr_cleanup.remove_locked(row, host, "identity:wt", {"pr": None, "head": head})
            self.assertEqual(len(seen_cmds), 1)
            self.assertNotIn("--archive-scratch", seen_cmds[0])
            self.assertTrue((wt / ".yomiyasu/note.txt").exists())
            # Also verify rm_check.archive_movers / holds_only_records directly refuse containers
            self.assertEqual(rm_check.archive_movers(wt, {**result_container, "uncommitted": []}, (".yomiyasu/",)), [])
            self.assertFalse(rm_check.holds_only_records({**result_container, "uncommitted": []}, (".yomiyasu/",)))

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

    def test_alert_environment_can_query_merged_prs_with_the_installed_gh(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            gh = Path(root) / ".nix-profile/bin/gh"
            gh.parent.mkdir(parents=True)
            gh.write_text("#!/bin/sh\nprintf '%s\\n' '{\"data\":{\"repository\":{\"pr\":{\"state\":\"MERGED\"}}}}'\n")
            gh.chmod(0o700)
            with patch.dict("os.environ", {"PATH": "/usr/bin:/bin"}):
                data = inbox_watch_service.alert_plist_bytes(root, python="/test/bin/python3")
            environment = inbox_watch_service.plistlib.loads(data)["EnvironmentVariables"]
            self.assertEqual(shutil.which("gh", path=environment["PATH"]), str(gh))
            with patch.dict("os.environ", environment):
                self.assertEqual(scan_sessions.graphql_repository("fixture/project", "query fixture"),
                                 {"pr": {"state": "MERGED"}})

    def test_write_cleanup_ask_groups_disambiguates_and_shows_cli_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            state_file = out / "hourly-state.json"
            state_file.write_text(json.dumps({
                "version": 1, "left": {}, "questions": {}, "handoffs": {},
                "presented": {
                    "remove:local::/w/app/unanswered": {"text": "作業場 unanswered を削除してよいか"},
                    "user:db-lane::waiting-db": {"text": "DB の旧カラムは削除してよいですか？"},
                },
            }), encoding="utf-8")
            rows = [
                {"path": "/w/app/retained", "repo": "app", "class": "finished",
                 "removal_decision": {"decision": "remove:/w/app/retained", "allows_removal": False,
                                      "decided_at": "2026-11-17T00:00:00Z", "answer": "残す"}},
                {"path": "/w/app/conditional", "repo": "app", "class": "finished",
                 "removal_decision": {"decision": "remove:/w/app/conditional", "allows_removal": False,
                                      "decided_at": "2026-12-01T00:00:00Z", "answer": "結果が出るまで残す"}},
                {"path": "/w/app/unanswered", "repo": "app", "class": "waiting", "pr": {"state": "MERGED"},
                 "cleanup_blockers": ["提示済み・未回答 remove:local::/w/app/unanswered"]},
                {"path": "/w/app/db-lane", "repo": "app", "class": "waiting",
                 "cleanup_blockers": ["提示済み・未回答 user:db-lane::waiting-db"]},
                {"path": "/w/repo1/lane", "repo": "repo1", "class": "finished"},
                {"path": "/w/repo2/lane", "repo": "repo2", "class": "finished"},
                {"path": "/w/app/dirty-done", "repo": "app", "class": "stalled", "agents": [], "terminals": [],
                 "inbox": {"done": {"at": "2026-12-20T00:00:00Z"}}, "git": {"dirty": 2, "unpushed": 0}},
                {"path": "/w/app/auto", "repo": "app", "class": "finished", "automation_blocker": "自動実行"},
            ]
            cf_lines = [
                "/w/app/conditional: WORKTREE KEPT -> removal decision 2026-12-01T00:00:00Z 結果が出るまで残す",
                "/w/repo1/lane: WORKTREE KEPT -> worktrees of other repositories remain inside: local-deps/a",
                "/w/repo2/lane: WORKTREE KEPT -> 判断が要るファイル: .env",
                "auto: WORKTREE KEPT -> 自動実行",
            ]
            total, summary = hourly_read.write_cleanup_ask(rows, cf_lines, out, state_file=state_file)
            self.assertEqual(total, 5)
            self.assertIn("期限なし残す 1・未回答の削除伺い 1・条件外の残存 3", summary)
            data = json.loads((out / "cleanup-ask.json").read_text(encoding="utf-8"))
            self.assertEqual([item["path"] for item in data["indefinite_retain"]], ["/w/app/retained"])
            self.assertEqual([item["path"] for item in data["unanswered_removal"]], ["/w/app/unanswered"])
            kept_by_path = {item["path"]: item["reason"] for item in data["kept_worktrees"]}
            self.assertNotIn("/w/app/conditional", kept_by_path)
            self.assertIn("local-deps/a", kept_by_path["/w/repo1/lane"])
            self.assertIn(".env", kept_by_path["/w/repo2/lane"])
            self.assertIn("未 commit 2 件", kept_by_path["/w/app/dirty-done"])
            text = (out / "cleanup-ask.md").read_text(encoding="utf-8")
            self.assertIn("## 問 1.", text)
            self.assertIn("## 問 2.", text)
            self.assertIn("## 問 3.", text)
            self.assertIn("- 1. 推奨:", text)
            self.assertNotIn("db-lane", text)
            self.assertNotIn("auto", text)
            with redirect_stdout(io.StringIO()) as show_out:
                code = hourly_read.main(["show", "cleanup-ask", "--dir", str(out)])
            self.assertEqual(code, 0)
            self.assertIn("/w/repo1/lane", show_out.getvalue())
            self.assertIn("/w/repo2/lane", show_out.getvalue())
            self.assertIn("app/retained", show_out.getvalue())
