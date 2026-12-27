import argparse
from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"
sys.path.insert(0, str(SCRIPTS))
import aged_waits
import close_tabs
import hourly_read
import pr_cleanup
import scan_sessions

SESSION = "0a1b2c3d-1111-4222-8333-444455556666"
LISTED_SESSION = {"agent": "claude", "id": SESSION, "path": f"/p/{SESSION}.jsonl"}
ASK = "9f9f9f9f-1111-4222-8333-444455556666"


def ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


class AgedWaitTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.checkout = self.root / "workspaces/app/lane"
        self.board = self.root / "board.sqlite3"
        with closing(sqlite3.connect(self.board)) as db, db:
            db.execute(
                "CREATE TABLE commitment (id TEXT, kind TEXT, lane TEXT, host TEXT, data TEXT, state TEXT)"
            )
        harness = self.root / "harness"
        harness.mkdir()
        (harness / "release_context.py").write_text("def configure() -> None: ...\n")
        (harness / "orchestration_record.py").write_text(
            "PAUSED_HOLD_PHASES = ()\ndef read_state() -> dict: return {}\n"
        )
        orca = harness / "orca"
        orca.write_text(
            "#!/bin/sh\n"
            'echo \'{"ok": true, "result": {"automations": [], "terminals": [], "worktrees": []}}\'\n'
        )
        orca.chmod(0o755)
        environment = patch.dict(
            "os.environ",
            {
                "ORCA_BRIEFS_BIN": str(harness),
                "PATH": f"{harness}{os.pathsep}{os.environ['PATH']}",
                "ORCA_BOARD_DB": str(self.board),
                "TRIAGE_HOST": "fixture-mac",
                "TRIAGE_HOLDS": str(self.root / "holds.sqlite"),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(
            [
                "git",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.test",
                *args,
            ],
            cwd=cwd or self.checkout,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def make_checkout(self) -> None:
        origin, main = self.root / "origin.git", self.root / "main"
        self.git("init", "-q", "--bare", "-b", "main", str(origin), cwd=self.root)
        self.git("clone", "-q", str(origin), str(main), cwd=self.root)
        (main / ".gitignore").write_text("*.sqlite3\n")
        self.git("add", ".gitignore", cwd=main)
        self.git("commit", "-qm", "initial", cwd=main)
        self.git("push", "-q", "origin", "HEAD:main", cwd=main)
        self.git("remote", "set-head", "origin", "main", cwd=main)
        self.git(
            "worktree",
            "add",
            "-q",
            "-b",
            "lane",
            str(self.checkout),
            "origin/main",
            cwd=main,
        )

    def row(self, **changes: object) -> dict:
        return {
            "path": str(self.checkout),
            "repo": "app",
            "branch": "refs/heads/lane",
            "class": "waiting",
            "orca_identity": "wt:lane",
            "agent_ownership_observed": True,
            "scanned_at": ago(0),
            "reasons": ["final message asks (Jev 0.90)"],
            "agents": [],
            "terminals": [],
            "codex": [],
            "claude": {
                "transcript": f"/p/{SESSION}.jsonl",
                "final_at": ago(8),
                "last_user_at": ago(9),
                "final_text": "どちらの案にしますか？",
            },
            **changes,
        }

    def args(self) -> argparse.Namespace:
        return argparse.Namespace(
            state_file=self.root / "state.json",
            inbox=self.root / "inbox",
            decisions_file=self.root / "decisions",
            ask_answers=self.root / "answers",
            claude_projects=self.root / "projects",
            from_file=None,
            orca="fixture-orca",
            cleanup_preview=False,
            close_finished=True,
        )

    def constrained(self, row: dict) -> dict:
        args = self.args()
        entries = (
            scan_sessions.inbox_read.inbox_entries(args.inbox)
            if args.inbox.exists()
            else []
        )
        return scan_sessions.with_cleanup_constraints(
            [row],
            args.state_file,
            args.decisions_file,
            entries=entries,
            answers_file=args.ask_answers,
        )[0]

    def ask(self, days: float) -> None:
        report = {
            "id": ASK,
            "kind": "ask",
            "ts": ago(days),
            "worktree": "lane",
            "repo": "app",
            "host": "fixture-mac",
            "text": "A と B のどちらにしますか？",
        }
        (self.root / "inbox").write_text(json.dumps(report) + "\n")
        with closing(sqlite3.connect(self.board)) as db, db:
            db.execute("DELETE FROM commitment")
            db.execute(
                "INSERT INTO commitment VALUES (?, 'ask', 'lane', 'fixture-mac', ?, 'asking')",
                (f"ask:{ASK}", json.dumps({"worktree": "lane", "host": "fixture-mac"})),
            )

    def decide(self, key: str, answer: str) -> None:
        text = self.root / "answer.txt"
        text.write_text(answer)
        command = ["--decisions-file", str(self.root / "decisions"), "record"]
        self.assertEqual(
            scan_sessions.lead_decisions.main([*command, "--decision", key, "--answer-file", str(text)]), 0
        )

    def test_only_a_wait_whose_conversation_and_question_are_over_seven_days_old_qualifies(
        self,
    ) -> None:
        claude = self.row()["claude"]
        self.assertEqual(
            (self.constrained(self.row()).get("aged_wait") or {}).get("sessions"),
            [LISTED_SESSION],
        )
        kept = {
            "talked within seven days": {
                "claude": {**claude, "last_user_at": ago(6.9)}
            },
            "no conversation, only a stopped terminal": {"claude": None},
            "PR": {"pr": {"number": 1, "state": "OPEN"}},
            "not waiting": {"class": "stalled"},
            "waiting on a merge or a review": {"class": "blocked"},
            "comment keeps it": {"comment": "残す: 検証で使う"},
            "comment holds it": {"comment": "保留: 日程の指示"},
            "main checkout": {"main": True},
            "scheduled": {"automation_blocker": "自動実行の作業場"},
        }
        for reason, change in kept.items():
            with self.subTest(reason):
                self.assertNotIn("aged_wait", self.constrained(self.row(**change)))

    def test_an_old_ask_qualifies_and_a_newer_ask_or_another_board_item_keeps_the_worktree(
        self,
    ) -> None:
        self.ask(8)
        wait = self.constrained(self.row())["aged_wait"]
        self.assertIn("A と B のどちらにしますか？", wait["waiting_for"])
        self.assertIn("aged_wait", self.constrained(self.row(**{"class": "unsure"})))
        self.assertNotIn("aged_wait", self.constrained(self.row(**{"class": "working"})))
        self.ask(6)
        self.assertNotIn("aged_wait", self.constrained(self.row()))
        self.ask(8)
        with closing(sqlite3.connect(self.board)) as db, db:
            db.execute(
                "INSERT INTO commitment VALUES ('f', 'follow_up', 'lane', 'fixture-mac', '{}', 'open')"
            )
        self.assertNotIn("aged_wait", self.constrained(self.row()))

    def test_a_recorded_decision_to_keep_the_worktree_wins(self) -> None:
        for key, answer in (
            (f"remove:{self.checkout}", "残す"),
            ("answer:orca/triage-hourly::1", "1: 閉じてよい。2: lane は残す"),
        ):
            with self.subTest(key):
                (self.root / "decisions").unlink(missing_ok=True)
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.decide(key, answer)
                self.assertNotIn("aged_wait", self.constrained(self.row()))

    def test_an_answer_from_the_last_seven_days_keeps_the_worktree_for_its_agent(self) -> None:
        path = str(self.checkout)
        item = {"text": "どちらの案か", "owner": path, "presented_at": ago(9), "closed_at": None}
        (self.root / "state.json").write_text(json.dumps({"presented": {f"row:{path}": item}}))
        for key in (f"row:{path}", f"wake:{path}"):
            with self.subTest(key):
                (self.root / "decisions").unlink(missing_ok=True)
                self.assertIn("aged_wait", self.constrained(self.row()))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.decide(key, "A 案で進めてください")
                self.assertNotIn("aged_wait", self.constrained(self.row()))

    def test_an_answer_that_arrives_after_the_scan_keeps_the_worktree(self) -> None:
        self.make_checkout()
        self.ask(8)
        scanned = self.constrained(self.row())
        self.assertIn("aged_wait", scanned)
        with closing(sqlite3.connect(self.board)) as db, db:
            db.execute("DELETE FROM commitment")
        answer = {"id": ASK, "ts": ago(0), "how": "board", "note": "A 案"}
        (self.root / "answers").write_text(json.dumps(answer) + "\n")
        output, _ = self.clean(scanned)
        self.assertRegex(output, "WORKTREE KEPT -> .*待機中")
        self.assertTrue(self.checkout.exists())

    def test_an_unanswered_question_about_removing_the_worktree_keeps_it(self) -> None:
        item = {
            "text": "削除してよいか",
            "owner": str(self.checkout),
            "presented_at": ago(1),
            "closed_at": None,
        }
        for key, qualifies in (
            (f"remove:{self.checkout}", False),
            ("row:" + str(self.checkout), True),
        ):
            with self.subTest(key):
                (self.root / "state.json").write_text(
                    json.dumps({"presented": {key: item}})
                )
                self.assertEqual("aged_wait" in self.constrained(self.row()), qualifies)

    def clean(self, scanned: dict | None = None, *, comment: str = "") -> tuple[str, list[dict]]:
        """Run the cleanup on the temporary checkout; Orca is replaced by one that removes it with git."""
        host = close_tabs.OrcaTabs("fixture-orca")
        args, listed = self.args(), self.root / aged_waits.LIST_NAME
        recorded: list[dict] = []

        def orca(environment: str | None, *command: str) -> dict:
            if command[:2] == ("worktree", "rm"):
                recorded.extend(
                    json.loads(line) for line in listed.read_text().splitlines()
                )
                self.git(
                    "worktree", "remove", str(self.checkout), cwd=self.root / "main"
                )
                return {}
            return {
                "worktree": {
                    "path": str(self.checkout),
                    "identity": {"key": "wt:lane"},
                    "comment": comment,
                    "head": self.git("rev-parse", "HEAD"),
                }
            }

        def owner(operation: dict) -> None:
            pr_cleanup.remove_locked(row, host, "identity:wt:lane", operation)

        def run_check(target: dict, *options: str) -> dict:
            if "--confirm-gone" in options:
                return {
                    "gone": not self.checkout.exists(),
                    "in_orca": False,
                    "on_disk": self.checkout.exists(),
                }
            return real_check(target, *options)

        real_check = pr_cleanup.run_check
        row = scanned or self.constrained(self.row())
        with (
            patch.object(host, "run", side_effect=orca),
            patch.object(host, "terminals", return_value=[]),
            patch.object(host, "agent_changes", return_value=[]),
            patch.object(close_tabs, "moved_after_scan", return_value=[]),
            patch.object(pr_cleanup, "run_check", side_effect=run_check),
            patch.object(pr_cleanup, "delivery_lock", return_value=nullcontext(owner)),
            redirect_stdout(io.StringIO()) as out,
        ):
            pr_cleanup.cleanup(row, args, host)
        return out.getvalue(), recorded

    def test_the_worktree_is_removed_after_its_conversation_question_and_branch_are_listed(
        self,
    ) -> None:
        self.make_checkout()
        head = self.git("rev-parse", "HEAD")
        self.ask(8)
        output, recorded = self.clean()
        self.assertIn("WORKTREE REMOVED", output)
        self.assertFalse(self.checkout.exists())
        self.assertEqual(len(recorded), 1)
        self.assertEqual(
            {key: recorded[0][key] for key in ("path", "branch", "head", "sessions")},
            {
                "path": str(self.checkout),
                "branch": "lane",
                "head": head,
                "sessions": [LISTED_SESSION],
            },
        )
        self.assertIn("A と B のどちらにしますか？", recorded[0]["waiting_for"])

    def test_unsaved_unmerged_or_irreplaceable_work_keeps_the_worktree_unlisted(
        self,
    ) -> None:
        self.make_checkout()

        def commit() -> None:
            self.git("commit", "-qm", "work", "--allow-empty")
            self.git("push", "-q", "-u", "origin", "lane")

        cases = (
            (
                "uncommitted",
                lambda: (self.checkout / "note.txt").write_text("x"),
                lambda: (self.checkout / "note.txt").unlink(),
                "uncommitted",
            ),
            (
                "ignored database",
                lambda: (self.checkout / "data.sqlite3").write_text("x"),
                lambda: (self.checkout / "data.sqlite3").unlink(),
                "data.sqlite3",
            ),
            ("pushed but not in main", commit, lambda: None, "origin/HEAD"),
        )
        for name, change, undo, reason in cases:
            with self.subTest(name):
                change()
                output, _ = self.clean()
                self.assertRegex(output, f"WORKTREE KEPT -> .*{reason}")
                self.assertTrue(self.checkout.exists())
                self.assertFalse((self.root / aged_waits.LIST_NAME).exists())
                undo()

    def test_a_keep_comment_written_after_the_scan_keeps_the_worktree(self) -> None:
        self.make_checkout()
        for comment in ("残す", "保留: 日程の指示"):
            with self.subTest(comment):
                output, _ = self.clean(comment=comment)
                self.assertRegex(output, "WORKTREE KEPT -> .*保持")
                self.assertTrue(self.checkout.exists())

    def test_the_report_counts_folders_orca_does_not_list(self) -> None:
        self.make_checkout()
        self.git(
            "worktree",
            "add",
            "-q",
            "--detach",
            str(self.checkout.with_name("unlisted")),
        )
        line = hourly_read.workspace_counts([self.row()], self.root / "workspaces")
        self.assertIn("一覧 1 件", line)
        self.assertIn("フォルダ 2 件（一覧に無いフォルダ 1 件", line)


if __name__ == "__main__":
    unittest.main()
