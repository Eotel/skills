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


def failed(error: Exception) -> None:
    detail = str(error).strip().rpartition("\n")[-1]
    print(f"error: precheck failed: {type(error).__name__}: {detail}")
    sys.exit(2)


try:
    import hourly_runtime
    import hourly_shells
    import triage_roles
except Exception as error:
    if __name__ != "__main__":
        raise
    failed(error)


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
    return status == "dispatched" or (status == "completed" and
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
        page = hourly_runtime.worktree_page(args.orca, json_file=args.ps_json)
        row = workspace_row(page, args.workspace)
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError, AttributeError) as error:
        said = isinstance(error, subprocess.CalledProcessError) and (error.stderr or "").strip()
        print(f"skip: could not read Orca worktrees: {said or error}")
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
        background_panes = {pane for agent in active if (agent.get("mainAgent") or {}).get("state") == "done"
                            and (pane := agent.get("parentPaneKey") or agent.get("paneKey")) in scheduled_panes}
        background = {pane: (run.get("usage") or {}).get("providerSessionId") for run in runs
                      if isinstance(pane := run.get("terminalPaneKey"), str) and pane in background_panes}
        reason = hourly_shells.precheck_reason(args.orca, args.workspace, background) if background else None
        if reason or any(scheduled_turn_working(agent, scheduled_panes) for agent in active):
            print(f"skip: a scheduled turn in {args.workspace} is working")
            if reason:
                print(reason)
            return 1
    print(f"run: start a fresh session in {args.workspace}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        failed(error)
