"""Identify the scheduled triage turns from Orca's automation run records."""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

# The scheduled triage automation's prompt starts the hourly run; the tools find the automation by it.
HOURLY_PROMPT = "/orca-session-triage hourly"
HOURLY_PROMPT_TEXT = HOURLY_PROMPT.removeprefix("/")
# What precheck.py prints when it skips a run because a scheduled turn of the workspace is still working.
TURN_WORKING = re.compile(r"skip: a scheduled turn in .+ is working")
# The line precheck.py prints after it: the tabs that caused the skip, as JSON by pane key.
WORKING_TABS = "working-tabs: "
STARTED = ("dispatched", "completed")


def orca_result(orca: str, *args: str, timeout: float = 30,
                env: dict[str, str] | None = None) -> dict[str, Any]:
    out = subprocess.run([orca, *args, "--json"], capture_output=True, text=True,
                         check=True, timeout=timeout, env=env).stdout
    data = json.loads(out)
    if not isinstance(data, dict):
        raise ValueError(f"Orca {' '.join(args)} did not return a successful JSON object")
    if data.get("ok") is False:
        error = data.get("error")
        raise ValueError(f"Orca {' '.join(args)} failed: {str(error)[:400]}")
    return data.get("result", data)


WORKTREE_LIMIT = 10_000
TERMINAL_LIMIT = 10_000


def terminal_list(orca: str, *where: str, timeout: float = 30,
                  json_file: str | Path | None = None) -> list[dict[str, Any]]:
    if json_file:
        data = json.loads(Path(json_file).read_text())
        page = data.get("result", data) if isinstance(data, dict) and data.get("ok") is not False else None
    else:
        page = orca_result(orca, "terminal", "list", *where, "--limit", str(TERMINAL_LIMIT), timeout=timeout)
    if not isinstance(page, dict) or not isinstance(rows := page.get("terminals"), list) or any(
            not isinstance(row, dict) for row in rows):
        raise ValueError("Orca terminal list must return an array of terminal objects")
    if page.get("truncated", False if json_file else None) is not False or page.get("totalCount", len(rows)) != len(rows):
        raise ValueError(f"Orca terminal list: truncated or unverified list ({len(rows)} terminals returned)")
    return rows


def worktree_page(orca: str, *, environment: str | None = None, json_file: str | Path | None = None,
                  timeout: float = 30) -> dict[str, Any]:
    """Read a complete worktree list for the requested Orca server, or raise if it is incomplete."""
    if json_file:
        data = json.loads(Path(json_file).read_text())
        page = data.get("result", data) if isinstance(data, dict) and data.get("ok") is not False else None
    else:
        where = ["--environment", environment] if environment else []
        page = orca_result(orca, "worktree", "ps", *where, "--limit", str(WORKTREE_LIMIT), timeout=timeout)
    if not isinstance(page, dict) or not isinstance(rows := page.get("worktrees"), list) or any(
            not isinstance(row, dict) for row in rows):
        raise ValueError("Orca worktree ps must return an array of worktree objects")
    if page.get("truncated") or page.get("totalCount", len(rows)) != len(rows):
        raise ValueError(f"Orca worktree ps: truncated list ({len(rows)} worktrees returned)")
    return page


def workspace_path(workspace_id: str | None) -> str | None:
    return os.path.realpath(workspace_id.split("::", 1)[-1]) if workspace_id else None


def is_hourly_prompt(text: str) -> bool:
    return text.startswith((HOURLY_PROMPT, HOURLY_PROMPT_TEXT))


def hourly_automations(orca: str) -> list[dict[str, Any]]:
    """Every automation of this Orca whose prompt starts the hourly triage run, in any workspace."""
    return [automation for automation in orca_result(orca, "automations", "list")["automations"]
            if is_hourly_prompt(automation.get("prompt") or "")]


def triage_automation(orca: str, workspace: str) -> dict[str, Any]:
    """The workspace's one scheduled triage automation; ValueError names the workspaces that have one instead."""
    found = hourly_automations(orca)
    here = os.path.realpath(workspace)
    mine = [automation for automation in found if workspace_path(automation.get("workspaceId")) == here]
    if len(mine) == 1:
        return mine[0]
    if mine:
        raise ValueError(f"{len(mine)} scheduled triage automations run in {here}: "
                         + ", ".join(str(automation.get("id")) for automation in mine))
    elsewhere = sorted({workspace_path(automation.get("workspaceId")) or "-" for automation in found})
    raise ValueError(f"no scheduled triage automation runs in {here}"
                     + (f"; pass --workspace with one of: {', '.join(elsewhere)}" if elsewhere else ""))


def existing_workspace_automations(orca: str, environment: str | None = None) -> dict[str, list[str]]:
    """Automation names by existing workspace, including disabled automations that still refer to it."""
    found: dict[str, list[str]] = {}
    payload = orca_result(orca, "automations", "list", *(["--environment", environment] if environment else []))
    for automation in payload["automations"]:
        if automation.get("workspaceMode") == "existing" and (path := workspace_path(automation.get("workspaceId"))):
            found.setdefault(path, []).append(automation["name"])
    return found


def precheck_reason(record: dict[str, Any]) -> str:
    if record.get("status") != "skipped_precheck":
        return ""
    result = record.get("precheckResult") or {}
    if message := (result.get("stdout") or "").strip():
        return message.splitlines()[0]
    detail = result.get("stderr") or result.get("error") or "理由不明"
    last = str(detail).strip().rpartition("\n")[-1]
    return f"exit {result.get('exitCode')}: {last}"


def working_tabs(record: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The tabs that made the precheck skip this run, by pane key."""
    if record.get("status") != "skipped_precheck":
        return {}
    lines = ((record.get("precheckResult") or {}).get("stdout") or "").splitlines()
    return next((json.loads(line.removeprefix(WORKING_TABS)) for line in lines if line.startswith(WORKING_TABS)), {})


def automation_runs(orca: str, automation: dict[str, Any], *, include_manual: bool = False) -> list[dict[str, Any]]:
    here = workspace_path(automation.get("workspaceId"))
    records = orca_result(orca, "automations", "runs", "--id", automation["id"])["runs"]
    return [run for run in records if (include_manual or run.get("trigger") == "scheduled")
            and workspace_path(run.get("workspaceId")) == here]


def scheduled_runs(orca: str, workspace: str, *, include_manual: bool = False) -> list[dict[str, Any]]:
    """Newest first; include manual starts only for matching transcript boundaries."""
    here = os.path.realpath(workspace)
    runs = [run for automation in hourly_automations(orca)
            if workspace_path(automation.get("workspaceId")) == here
            for run in automation_runs(orca, automation, include_manual=include_manual)]
    runs.sort(key=lambda run: run.get("scheduledFor") or run.get("startedAt") or 0, reverse=True)
    return runs


def pane_key(term: dict[str, Any]) -> str:
    """The terminal's paneKey (`tabId:leafId`), the form of a run's terminalPaneKey and an agent's paneKey.

    Orca lists a tab it detached from the window under its pty id and keeps the
    pane only as recordedPaneKey.
    """
    return term.get("recordedPaneKey") or f"{term.get('tabId')}:{term.get('leafId')}"


def live_panes(terminals: list[dict[str, Any]]) -> frozenset[str]:
    """The pane of each connected terminal.

    A tab Orca detached from the window is orphaned yet stays connected and runs.
    """
    return frozenset(pane_key(term) for term in terminals if term.get("connected"))


def latest_run(runs: list[dict[str, Any]], live: frozenset[str] = frozenset()) -> dict[str, Any] | None:
    """The newest run that started a tab: the one whose tab owns the default inbox cursor."""
    # Orca clears terminalPaneKey after a tab closes. Never give its cursor to
    # an older run just because the newest run's tab is gone. An Orca restart
    # marks the run it was dispatching dispatch_failed while its tab goes on.
    return next((run for run in runs
                 if run.get("status") in ("dispatched", "completed")
                 or (run.get("status") == "dispatch_failed" and run.get("terminalPaneKey") in live)), None)


def latest_pane(runs: list[dict[str, Any]], live: frozenset[str] = frozenset()) -> str | None:
    run = latest_run(runs, live)
    return run.get("terminalPaneKey") if run else None


def cursor_owner(orca: str = "orca") -> tuple[bool, dict[str, Any] | None]:
    """Whether this process belongs to the latest started scheduled triage tab, and that tab's run record.

    The record is None outside an Orca tab or when this workspace has no started scheduled run.
    """
    pane = os.environ.get("ORCA_PANE_KEY")
    workspace = os.environ.get("ORCA_WORKTREE_ID") or os.environ.get("ORCA_WORKTREE_PATH")
    if not pane or not workspace:
        return False, None
    resolved_workspace = workspace_path(workspace)
    if not resolved_workspace:
        return False, None
    runs = scheduled_runs(orca, resolved_workspace)
    # Read the terminals only when the newest run with a tab may be one marked dispatch_failed.
    failed_first = next((run.get("status") == "dispatch_failed" for run in runs
                         if run.get("status") in ("dispatched", "completed", "dispatch_failed")), False)
    live = live_panes(terminal_list(orca)) if failed_first else frozenset()
    run = latest_run(runs, live)
    return run is not None and pane == run.get("terminalPaneKey"), run


def later_runs(orca: str = "orca") -> list[dict[str, Any]]:
    """The scheduled runs of this tab's workspace due after this tab's own run, oldest first, that started a tab of
    their own (one marked dispatch_failed while its tab is connected included), or that the precheck skipped while
    a scheduled turn worked: this tab's, which is still in its turn. None outside a scheduled run's tab."""
    pane = os.environ.get("ORCA_PANE_KEY")
    workspace = workspace_path(os.environ.get("ORCA_WORKTREE_ID") or os.environ.get("ORCA_WORKTREE_PATH"))
    if not pane or not workspace:
        return []
    runs = scheduled_runs(orca, workspace)
    own = next((run for run in runs if run.get("terminalPaneKey") == pane), None)
    if own is None:
        return []
    after = [run for run in reversed(runs) if (run.get("scheduledFor") or 0) > (own.get("scheduledFor") or 0)]
    live = (live_panes(terminal_list(orca))
            if any(run.get("status") == "dispatch_failed" for run in after) else frozenset())
    return [run for run in after if run.get("status") in STARTED
            or run.get("status") == "dispatch_failed" and run.get("terminalPaneKey") in live
            or run.get("status") == "skipped_precheck"
            and TURN_WORKING.match(((run.get("precheckResult") or {}).get("stdout") or "").strip())]


def local_minute(epoch_ms: object) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000).strftime("%m/%d %H:%M") if isinstance(epoch_ms, (int, float)) else "-"


def later_run_note(run: dict[str, Any]) -> str:
    """A run of later_runs as one line: when it was due, what happened and when, and its tab's pane."""
    due, started = local_minute(run.get("scheduledFor")), local_minute(run.get("startedAt"))
    if run.get("status") == "skipped_precheck":
        return f"注意: {due} の定時の回は、この回が動いていたため skipped_precheck になった（{started}）"
    return (f"注意: この回の後に {due} の定時の回が始まった（{run.get('status')}、{started} 開始、"
            f"pane {run.get('terminalPaneKey') or '-'}）。既読位置と引き継ぎはその回のもの")


def current_pane(orca: str = "orca") -> bool:
    """Whether this process belongs to the latest started scheduled triage tab."""
    return cursor_owner(orca)[0]


def own_run(orca: str) -> dict[str, Any] | None:
    pane = os.environ.get("ORCA_PANE_KEY")
    workspace = workspace_path(os.environ.get("ORCA_WORKTREE_ID") or os.environ.get("ORCA_WORKTREE_PATH"))
    if not pane or not workspace:
        return None
    return next((run for run in scheduled_runs(orca, workspace) if run.get("terminalPaneKey") == pane), None)

