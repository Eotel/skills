from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"
sys.path.insert(0, str(SCRIPTS))
import hourly_runs
import inbox_alert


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
