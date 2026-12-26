from contextlib import redirect_stdout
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
import hourly_runs
import hourly_runtime
import inbox_alert
import precheck
from tests.test_hourly_shells_scripts import FAILED_AT, FAILED_TAB, precheck_of


class PrecheckFailureTests(unittest.TestCase):
    def test_inbox_routes_done_and_ask_to_their_respective_workers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            inbox, cursor = (Path(directory) / name for name in ("inbox", "cursor"))
            inbox.write_text('{"kind":"done","handle":"term_done"}\n{"kind":"ask","handle":"term_ask"}\n')
            cursor.write_text("0")
            asks: list[dict[str, object]] = []
            done: list[dict[str, object]] = []
            self.assertEqual(inbox_alert.process(inbox, cursor, asks.append, done.append), inbox.stat().st_size)
            inbox_alert.process(inbox, cursor, asks.append, done.append)
        self.assertEqual([item["handle"] for item in asks], ["term_ask"])
        self.assertEqual([item["handle"] for item in done], ["term_done"])

    def test_done_receipt_is_saved_before_the_alert_cursor_advances(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inbox, cursor, queue = root / "inbox", root / "cursor", root / "queue"
            report_id = "0dd4714f-34fe-45fe-a6db-141644443f65"
            report = {"id": report_id, "kind": "done", "handle": "term_done"}
            inbox.write_text(json.dumps(report) + "\n")
            cursor.write_text("0")
            inbox_alert.process(inbox, cursor, self.fail, lambda item: inbox_alert.queue_cleanup(queue, item))

            self.assertEqual(int(cursor.read_text()), inbox.stat().st_size)
            self.assertEqual(json.loads((queue / f"{report_id}.json").read_text()), report)

    def test_remote_lookup_continues_after_an_unreachable_environment(self) -> None:
        tabs = inbox_alert.OrcaTabs("orca", "local")
        replies = [{"environments": [{"name": "offline"}, {"name": "online"}]},
                   subprocess.TimeoutExpired("orca", 5), {"machineName": "remote"}]
        with patch.object(inbox_alert.OrcaTabs, "result", side_effect=replies):
            self.assertEqual(tabs.environment("remote.local"), "online")

    def test_an_unconfirmed_removal_resumes_at_confirmation(self) -> None:
        from datetime import datetime, timedelta, timezone
        import json

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receipt = root / "done.receipt"
            row = {"path": "/worktrees/lane", "environment": "paired"}
            receipt.write_text(json.dumps(row))
            report = {"repo": "project", "worktree": "lane", "handle": "term_done", "host": "paired",
                      "ts": (datetime.now(timezone.utc) - timedelta(minutes=7)).isoformat()}
            tabs = inbox_alert.OrcaTabs("fixture-orca", "local")
            with (patch("pr_cleanup.confirm_removal", side_effect=[False, True]) as check,
                  patch.object(inbox_alert.subprocess, "run") as process):
                self.assertFalse(inbox_alert.cleanup_report(report, tabs, root / "inbox", 360, receipt))
                self.assertTrue(inbox_alert.cleanup_report(report, tabs, root / "inbox", 360, receipt))
            self.assertEqual(check.call_count, 2)
            check.assert_called_with(row, "fixture-orca")
            process.assert_not_called()

    def test_import_failure_is_not_a_working_turn(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "precheck.py"
            script.write_bytes((SCRIPTS / "precheck.py").read_bytes())
            result = subprocess.run([sys.executable, "-I", str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("error: precheck failed:", result.stdout)

    def test_stderr_is_visible_when_precheck_crashes(self) -> None:
        failed = {"status": "skipped_precheck", "precheckResult": {"exitCode": 1, "stderr": "trace\\nTypeError: failed"}}
        row = hourly_runs.run_of(failed, Path.home(), resolve_transcript=False)
        self.assertIn("1", row.precheck)
        self.assertIn("TypeError: failed", row.precheck)

    def test_alert_once_per_outage_and_only_after_two_failures(self) -> None:
        def failed(index: int) -> dict:
            return {"id": str(index), "status": "skipped_precheck", "trigger": "scheduled",
                    "scheduledFor": index, "precheckResult": {"exitCode": 2, "stdout": "error: invalid"}}

        normal = failed(2)
        normal["precheckResult"] = {"exitCode": 1, "stdout": "skip: a scheduled turn in /w is working"}
        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run") as notify:
            marker = Path(directory) / "outage"
            for history in ([failed(1)], [normal, failed(1)], [failed(3), normal]):
                inbox_alert.check_prechecks(history, marker, Path(directory))
            notify.assert_not_called()
            inbox_alert.check_prechecks([failed(4), failed(3), normal], marker, Path(directory))
            inbox_alert.check_prechecks([failed(5), failed(4), failed(3), normal], marker, Path(directory))
            notify.assert_called_once()
            self.assertIn("ask", notify.call_args.args[0])
            inbox_alert.check_prechecks([failed(8), failed(7), {"status": "completed"}, failed(5)], marker, Path(directory))
            self.assertEqual(notify.call_count, 2)

    def test_alert_once_when_the_same_tab_skips_three_runs(self) -> None:
        def skipped(index: int, tab: dict) -> dict:
            code, stdout = precheck_of(root, tab, 30)
            return {"id": str(index), "status": "skipped_precheck", "precheckResult": {"exitCode": code, "stdout": stdout}}

        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run") as notify:
            root = Path(directory)
            marker = root / "blocked"
            other = {**FAILED_TAB, "paneKey": "tab-1621:leaf"}
            runs = [skipped(index, FAILED_TAB) for index in range(4, 0, -1)]
            for history in (runs[2:], [*runs[2:], skipped(0, other)], [*runs[1:3], {"status": "completed"}, runs[3]]):
                inbox_alert.check_blocking_tab(history, marker, root)
            notify.assert_not_called()
            inbox_alert.check_blocking_tab(runs[1:], marker, root)
            inbox_alert.check_blocking_tab(runs, marker, root)
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0][1:5], ["--kind", "ask", "--waits-on", "指揮"])
        for shown in ("term_1622", "session triage run 1622", hourly_runtime.local_minute(FAILED_AT)):
            self.assertIn(shown, notify.call_args.args[0][5])

    def test_precheck_notifies_once_for_login_expiry_and_withdraws_on_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ps = root / "ps.json"
            runs_file = root / "runs.json"
            state_file = root / "login-alert.json"
            calls_file = root / "calls.jsonl"
            notify = root / "triage-notify"
            notify.write_text(
                f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
                f"calls = Path({str(calls_file)!r})\n"
                "args = sys.argv[1:]\n"
                "with calls.open('a', encoding='utf-8') as stream:\n"
                "    stream.write(json.dumps(args, ensure_ascii=False) + '\\n')\n"
                "if '--kind' in args and args[args.index('--kind') + 1] == 'ask':\n"
                "    print('triage-inbox に追記しました')\n"
                "    print('三浦さんがこのタブで直接答えたら、triage-notify --answered ask-login-1 <答えの要約> で記録してください。')\n",
                encoding="utf-8",
            )
            notify.chmod(0o755)
            ps.write_text(json.dumps({"result": {"worktrees": [{"path": "/w/triage", "agents": [{"state": "done"}]}]}}))

            def run_with(runs: list[dict]) -> tuple[int, str]:
                runs_file.write_text(json.dumps({"result": {"runs": runs}}))
                out = io.StringIO()
                with redirect_stdout(out):
                    code = precheck.main([
                        "--ps-json", str(ps), "--runs-json", str(runs_file),
                        "--workspace", "/w/triage", "--notify", str(notify), "--login-state", str(state_file),
                    ])
                return code, out.getvalue()

            first_fail = {
                "id": "run-1", "automationId": "auto-1", "status": "dispatch_failed",
                "trigger": "scheduled", "workspaceId": "repo::/w/triage",
                "scheduledFor": 1797732000000,
                "error": "Automation agent is blocked: agent-sign-in-prompt.",
            }
            other_fail = {
                "id": "run-1b", "automationId": "auto-1", "status": "dispatch_failed",
                "trigger": "scheduled", "workspaceId": "repo::/w/triage",
                "scheduledFor": 1797733800000,
                "error": "Orca restarted while dispatching.",
            }
            second_fail = {
                "id": "run-2", "automationId": "auto-1", "status": "completed",
                "trigger": "scheduled", "workspaceId": "repo::/w/triage",
                "scheduledFor": 1797735600000,
                "outputSnapshot": {"content": "▝▜██████▀  Sonnet 5.5 with medium effort · Login expired"},
            }
            recovered = {
                "id": "run-3", "automationId": "auto-1", "status": "completed",
                "trigger": "scheduled", "workspaceId": "repo::/w/triage",
                "scheduledFor": 1797739200000,
                "outputSnapshot": {"content": "定時報告です。\n開発環境の Claude · Not logged in\n別の作業場の Claude に `Login expired` が表示されています。"},
            }

            code1, out1 = run_with([first_fail])
            self.assertEqual(code1, 0)
            self.assertIn("login-check: expired (first_run=run-1, count=1, notified ask=ask-login-1)", out1)

            code2, out2 = run_with([second_fail, other_fail, first_fail])
            self.assertEqual(code2, 0)
            self.assertIn("login-check: expired (first_run=run-1, count=2, already_notified ask=ask-login-1)", out2)

            # Even when run-1 scrolls out of Orca's 100-run retention window, keep ask-login-1 until normal completion.
            code2b, out2b = run_with([second_fail, other_fail])
            self.assertEqual(code2b, 0)
            self.assertIn("already_notified ask=ask-login-1", out2b)

            code3, out3 = run_with([recovered, second_fail, other_fail])
            self.assertEqual(code3, 0)
            self.assertIn("login-check: ok (withdrawn ask=ask-login-1)", out3)

            calls = [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][:4], ["--kind", "ask", "--waits-on", "三浦さん"])
            self.assertIn("定時の作業場の Claude のログインが切れています", calls[0][4])
            self.assertIn("1 回の定時が止まりました", calls[0][4])
            self.assertIn("/login を実行してください", calls[0][4])
            self.assertEqual(calls[1][:4], ["--kind", "info", "--withdraws", "ask-login-1"])
