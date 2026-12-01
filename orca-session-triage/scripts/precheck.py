#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Allow a fresh hourly triage session unless an earlier turn is still working.

Exit 0 to run, 1 when a turn is working, or 2 when Orca cannot tell. A turn
waiting for an answer can stay open while the next hourly session starts.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

import hourly_runtime
import hourly_shells
import triage_roles


def orca_page(orca: str, ps_json: str | Path | None) -> dict:
    if ps_json:
        data = json.loads(Path(ps_json).read_text())
    else:
        out = subprocess.run([orca, "worktree", "ps", "--json"], capture_output=True,
                             text=True, check=True, timeout=30).stdout
        data = json.loads(out)
    return data.get("result", data)


def workspace_row(page: dict, workspace: str) -> dict | None:
    here = os.path.realpath(workspace)
    return next((w for w in page["worktrees"] if os.path.realpath(w["path"]) == here), None)


def working_agents(row: dict) -> list[dict]:
    """A background job also keeps its agent working in Orca."""
    return [a for a in row.get("agents") or [] if a.get("state") == "working"]


def runs_page(orca: str, workspace: str, runs_json: str | Path | None) -> list[dict]:
    if runs_json:
        data = json.loads(Path(runs_json).read_text())
        return data.get("result", data)["runs"]
    return hourly_runtime.scheduled_runs(orca, workspace)


def scheduled_turn_working(agent: dict, status_by_pane: dict[str | None, str | None]) -> bool:
    status = status_by_pane.get(agent.get("paneKey")) or status_by_pane.get(agent.get("parentPaneKey"))
    return status == "dispatched" or (status in ("completed", "dispatch_failed") and
                                      (agent.get("mainAgent") or {}).get("state") == "done")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"),
                        help="Orca CLI executable (default: $ORCA_CLI_COMMAND or orca)")
    parser.add_argument("--ps-json", help="read `orca worktree ps --json` output from this file")
    parser.add_argument("--runs-json", help="read `orca automations runs --json` output from this file")
    parser.add_argument("--workspace",
                        help="triage workspace path (default: hourly workspace from ORCA_TRIAGE_ROLES)")
    args = parser.parse_args(argv)

    try:
        if not args.workspace:
            if not (role := triage_roles.load_roles().get("hourly")):
                parser.error("--workspace or an hourly workspace in ORCA_TRIAGE_ROLES is required")
            args.workspace = str(role.workspace)
        page = orca_page(args.orca, args.ps_json)
        row = workspace_row(page, args.workspace)
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError, AttributeError) as error:
        said = isinstance(error, subprocess.CalledProcessError) and (error.stderr or "").strip()
        print(f"skip: could not read Orca worktrees: {said or error}")
        return 2
    if row is None and page.get("truncated"):
        print(f"skip: {args.workspace} is not among the {len(page['worktrees'])} worktrees Orca listed "
              "before cutting the list short")
        return 2
    if row is None:
        print(f"skip: {args.workspace} is not an Orca worktree")
        return 2
    active = working_agents(row)
    if active:
        if any(not (agent.get("paneKey") or agent.get("parentPaneKey")) for agent in active):
            print("skip: could not identify a working agent's pane")
            return 2
        try:
            runs = runs_page(args.orca, args.workspace, args.runs_json)
            if not runs:
                print("skip: could not identify the scheduled runs")
                return 2
            scheduled_panes = {run.get("terminalPaneKey"): run.get("status") for run in runs
                               if run.get("status") in ("dispatched", "completed", "dispatch_failed") and
                               run.get("trigger") == "scheduled" and
                               hourly_runtime.workspace_path(run.get("workspaceId")) ==
                               os.path.realpath(args.workspace) and run.get("terminalPaneKey")}
        except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError, AttributeError) as error:
            print(f"skip: could not read scheduled turns: {error}")
            return 2
        blocked = [agent for agent in active if scheduled_turn_working(agent, scheduled_panes)]
        if blocked:
            print(f"skip: a scheduled turn in {args.workspace} is working")
            completed_panes = {pane for agent in blocked if (agent.get("mainAgent") or {}).get("state") == "done"
                               and (pane := agent.get("parentPaneKey") or agent.get("paneKey"))}
            background = {pane: (run.get("usage") or {}).get("providerSessionId") for run in runs
                          if isinstance(pane := run.get("terminalPaneKey"), str) and pane in completed_panes}
            if background and (reason := hourly_shells.precheck_reason(args.orca, args.workspace, background)):
                print(reason)
            return 1
    print(f"run: start a fresh session in {args.workspace}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
