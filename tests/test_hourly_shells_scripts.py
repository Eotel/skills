from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from typing import Any
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"))

import hourly_shells
import precheck
import stop_check

WORKSPACE = "/w/triage-hourly"
SESSION = "aa23963b-3996-4aa8-a7e6-d55cf1d852f2"
COMMAND = f"""/bin/zsh -c export CODEX_COMPANION_SESSION_ID='{SESSION}'; eval 'until [ "$(pgrep -f '"'"'asana_pr.py ensure'"'"' | wc -l)" -eq 0 ]; do sleep 3; done'"""
# The scheduled tab whose response ended in an API error while the Mac slept.
FAILED_AT = 1798244285917
FAILED_TAB: dict[str, Any] = {"state": "working", "workingMode": "monitoring", "paneKey": "tab-1622:leaf", "address": "term_1622",
              "conversationName": "session triage run 1622", "updatedAt": FAILED_AT, "stateStartedAt": FAILED_AT,
              "mainAgent": {"state": "done", "outcome": "failure", "stateStartedAt": FAILED_AT}}
TABLE = {1592: (200, COMMAND), 62441: (200, COMMAND), 62442: (62441, "sleep 3"),
         912: (1, "/usr/bin/python3 monitor.py")}
OWNED = {1592, 62441}


def precheck_of(root: Path, agent: dict, minutes: int) -> tuple[int, str]:
    """The precheck's exit code and output this many minutes after the agent of a completed run was last updated."""
    ps_file, runs = root / "ps.json", root / "runs.json"
    ps_file.write_text(json.dumps({"worktrees": [{"path": WORKSPACE, "agents": [agent]}]}))
    runs.write_text(json.dumps({"runs": [{"status": "completed", "trigger": "scheduled", "workspaceId": f"r::{WORKSPACE}",
                                         "terminalPaneKey": agent["paneKey"]}]}))
    output = io.StringIO()
    with (patch.object(hourly_shells, "precheck_reason", return_value=None),
          patch("time.time", return_value=agent["updatedAt"] / 1000 + minutes * 60), redirect_stdout(output)):
        code = precheck.main(["--workspace", WORKSPACE, "--ps-json", str(ps_file), "--runs-json", str(runs),
                              "--login-state", str(root / "login.json")])
    return code, output.getvalue()


class HourlyShellsTests(unittest.TestCase):
    def test_running_job_not_its_waiter_matches_when_the_target_is_alive(self) -> None:
        self.assertEqual(hourly_shells.self_waits(TABLE, OWNED), [(1592, COMMAND), (62441, COMMAND)])
        self.assertEqual(hourly_shells.self_waits({**TABLE, 62337: (200, "python3 asana_pr.py ensure")}, OWNED), [])
        self.assertEqual(hourly_shells.self_waits(TABLE, {912}), [])
        with patch.object(hourly_shells.sys, "platform", "darwin"):
            self.assertEqual(hourly_shells.self_waits({62441: TABLE[62441]}, {62441}), [])
            match_ancestor = COMMAND.replace("pgrep -f", "pgrep -af")
            self.assertEqual(hourly_shells.self_waits({62441: (200, match_ancestor)}, {62441}),
                             [(62441, match_ancestor)])

    def test_precheck_reports_the_completed_turns_self_matching_shell(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            agent = {"state": "working", "mainAgent": {"state": "done"}, "paneKey": "old-pane"}
            ps_file = root / "ps.json"
            ps_file.write_text(json.dumps({"worktrees": [{"path": WORKSPACE, "agents": [agent]}]}))
            runs = root / "runs.json"
            runs.write_text(json.dumps({"runs": [{"status": "dispatch_failed", "trigger": "scheduled",
                                                 "terminalPaneKey": "old-pane", "workspaceId": f"r::{WORKSPACE}",
                                                 "usage": {"providerSessionId": SESSION}}]}))
            output = io.StringIO()
            with (patch.object(hourly_shells.hourly_runtime, "orca_result", return_value={
                      "truncated": False, "terminals": [{"recordedPaneKey": "old-pane", "handle": "term_hourly"}]}),
                  patch.object(hourly_shells.rm_check, "process_table", return_value=TABLE) as table,
                  patch.object(hourly_shells.rm_check, "process_handles", return_value={}),
                  redirect_stdout(output)):
                invocation = ["--workspace", WORKSPACE, "--ps-json", str(ps_file), "--runs-json", str(runs)]
                result = precheck.main(invocation)
                table.return_value = {912: TABLE[912]}
                recovered = precheck.main(invocation)
            self.assertEqual(result, 1)
            self.assertEqual(recovered, 0)
            self.assertIn("skip: a scheduled turn", output.getvalue())
            self.assertIn(f"PID 62441 {COMMAND}", output.getvalue())

    def test_a_tab_that_failed_an_hour_ago_no_longer_blocks_the_next_run(self) -> None:
        succeeded = {**FAILED_TAB, "mainAgent": {**FAILED_TAB["mainAgent"], "outcome": "success"}}
        for agent, minutes, code in ((FAILED_TAB, 59, 1), (FAILED_TAB, 60, 0), (succeeded, 600, 1)):
            with self.subTest(outcome=agent["mainAgent"]["outcome"], minutes=minutes), TemporaryDirectory() as tmp:
                self.assertEqual(precheck_of(Path(tmp), agent, minutes)[0], code)

    def test_stop_keeps_the_same_turn_open_until_own_shell_disappears(self) -> None:
        with (TemporaryDirectory() as tmp,
              patch.dict("os.environ", {"ORCA_TERMINAL_HANDLE": "term_hourly", "ORCA_PANE_KEY": "old-pane"}),
              patch.object(hourly_shells.hourly_runtime, "own_run", return_value={"id": "fixture"}),
              patch.object(stop_check, "unread_ask_reason", return_value=None),
              patch.object(stop_check.runpy, "run_path", return_value={}),
              patch.object(hourly_shells.rm_check, "process_table", return_value=TABLE),
              patch.object(hourly_shells.rm_check, "process_handles",
                           return_value={}) as handles):
            stop = {"session_id": SESSION, "stop_hook_active": True}
            decision = stop_check.decide(stop, tmp)
            self.assertIsNotNone(decision)
            assert decision is not None
            self.assertEqual(decision["decision"], "block")
            self.assertIn("PID 62441", decision["reason"])
            handles.return_value = dict.fromkeys(OWNED, "term_other")
            self.assertIsNone(stop_check.decide(stop, tmp))
