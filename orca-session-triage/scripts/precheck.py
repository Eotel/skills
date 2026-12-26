#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Allow a fresh hourly triage session unless an earlier turn is still working.

Exit 0 to run, 1 when a turn is working, or 2 when Orca cannot tell. A turn
waiting for an answer can stay open while the next hourly session starts, and
so can a tab whose turn failed an hour ago or more. A skip also prints the tabs
that caused it, which inbox_alert.py compares across runs.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

NOTIFY = "~/.local/share/eotel-harness/current/bin/triage-notify"
LOGIN_ALERT_STATE = "~/.cache/orca-session-triage/precheck-login-alert.json"
FAILED_TURN_SETTLES_AFTER = 60 * 60
LOGIN_EXPIRED_LINE = re.compile(
    r"^\s*(?:"
    r"[∷⚠⎿❌•❯]*\s*(?:(?:API\s+)?Error:\s*)?(?:Login expired|Not logged in)(?:\s*·\s*(?:Please\s+)?run\s+/login)?"
    r"|(?:[▐▝▜▛█▀▘]+\s+)?(?:Claude Code|Sonnet|Opus|Haiku)\b[^。\n]*·\s*(?:Login expired|Not logged in)"
    r")\s*$"
)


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


def failed_long_ago(agent: dict) -> bool:
    """Orca can keep a tab working for good after its turn ends in an API error."""
    main, updated = agent.get("mainAgent") or {}, agent.get("updatedAt")
    return (main.get("state") == "done" and main.get("outcome") == "failure" and isinstance(updated, (int, float))
            and time.time() - updated / 1000 >= FAILED_TURN_SETTLES_AFTER)


def working_agents(row: dict) -> list[dict]:
    """A background job also keeps its agent working in Orca."""
    return [a for a in row.get("agents") or [] if a.get("state") == "working" and not failed_long_ago(a)]


def pane_of(agent: dict) -> str | None:
    return agent.get("parentPaneKey") or agent.get("paneKey")


def working_tabs_line(agents: list[dict]) -> str:
    tabs = {pane_of(agent): {"handle": agent.get("address"), "updated": agent.get("updatedAt"),
                             "name": " ".join(str(agent.get("conversationName") or "-").split())[:80]}
            for agent in agents}
    return hourly_runtime.WORKING_TABS + json.dumps(tabs, ensure_ascii=False)


def runs_page(orca: str, workspace: str, runs_json: str | Path | None) -> list[dict]:
    if runs_json:
        data = json.loads(Path(runs_json).read_text())
        return data.get("result", data)["runs"]
    return hourly_runtime.scheduled_runs(orca, workspace)


def scheduled_turn_working(agent: dict, status_by_pane: dict[str | None, str | None]) -> bool:
    status = status_by_pane.get(agent.get("paneKey")) or status_by_pane.get(agent.get("parentPaneKey"))
    return status == "dispatched" or (status == "completed" and
                                      (agent.get("mainAgent") or {}).get("state") == "done")


def run_timestamp(run: dict) -> float:
    for field in ("scheduledFor", "startedAt", "createdAt"):
        value = run.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return (parsed if parsed.tzinfo else parsed.astimezone()).timestamp() * 1000
            except ValueError:
                continue
    return 0.0


def run_time_label(run: dict) -> str:
    for field in ("scheduledFor", "startedAt", "createdAt"):
        value = run.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return hourly_runtime.local_minute(value)
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return (parsed if parsed.tzinfo else parsed.astimezone()).astimezone().strftime("%m/%d %H:%M")
            except ValueError:
                continue
    return "-"


def is_login_expired_run(run: dict) -> bool:
    if run.get("status") == "dispatch_failed" and "agent-sign-in-prompt" in str(run.get("error") or ""):
        return True
    snapshot = run.get("outputSnapshot")
    content = snapshot.get("content") if isinstance(snapshot, dict) else None
    return isinstance(content, str) and any(LOGIN_EXPIRED_LINE.match(line) for line in content.splitlines())


def same_automation_runs(runs: list[dict], workspace: str) -> tuple[str, list[dict]]:
    here = os.path.realpath(workspace)
    matched = [run for run in runs
               if (not run.get("trigger") or run.get("trigger") == "scheduled")
               and (not run.get("workspaceId") or hourly_runtime.workspace_path(run.get("workspaceId")) == here)]
    matched.sort(key=run_timestamp, reverse=True)
    automation_id = next((str(run["automationId"]) for run in matched if run.get("automationId")), None)
    if automation_id:
        matched = [run for run in matched if run.get("automationId") == automation_id]
    return automation_id or here, matched


def load_login_state(path: Path) -> dict[str, dict[str, str | None]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, dict)}


def save_login_state(path: Path, state: dict[str, dict[str, str | None]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def extract_ask_id(stdout: str) -> str | None:
    for pattern in (r"--answered\s+([^\s]+)", r"\bid=([0-9a-fA-F-]+)"):
        if match := re.search(pattern, stdout):
            return match.group(1)
    return None


def withdraw_login_ask(notify: Path, ask_id: str, cwd: str | None) -> str | None:
    try:
        subprocess.run(
            [str(notify), "--kind", "info", "--withdraws", ask_id,
             "定時の作業場の Claude のログインが復旧し、定時の run が正常に完了したため、ログイン切れの伺いを取り下げます。"],
            cwd=cwd, check=True, capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return (getattr(error, "stderr", None) or str(error)).strip().rpartition("\n")[-1]
    return None


def check_login_expiry(runs: list[dict], workspace: str, state_path: Path, notify: Path) -> str:
    scope, matched = same_automation_runs(runs, workspace)
    relevant = [run for run in matched
                if is_login_expired_run(run) or run.get("status") in ("completed", "dispatch_failed")]
    if not relevant:
        return "login-check: no previous run"
    state = load_login_state(state_path)
    active_alert = state.get(scope)
    cwd = workspace if Path(workspace).is_dir() else None
    if is_login_expired_run(relevant[0]):
        outage_runs: list[dict] = []
        saw_completed = False
        for run in relevant:
            if run.get("status") == "completed" and not is_login_expired_run(run):
                saw_completed = True
                break
            if is_login_expired_run(run):
                outage_runs.append(run)
        first = outage_runs[-1]
        key = str(first.get("id") or first.get("scheduledFor") or first.get("startedAt") or "unknown")
        count = len(outage_runs)
        if active_alert and (active_alert.get("first_run_id") == key or not saw_completed):
            return f"login-check: expired (first_run={active_alert.get('first_run_id') or key}, count={count}, already_notified ask={active_alert.get('ask_id') or '-'})"
        if active_alert and saw_completed and (stale_ask := active_alert.get("ask_id")):
            if error_detail := withdraw_login_ask(notify, stale_ask, cwd):
                return f"login-check: expired (first_run={key}, count={count}, withdraw_failed ask={stale_ask}, error={error_detail})"
        when = run_time_label(first)
        message = (f"定時の作業場の Claude のログインが切れています（{when} から {count} 回の定時が止まりました）。"
                   "指揮のタブも同じアカウントなら止まっています。どちらかのタブで /login を実行してください")
        try:
            proc = subprocess.run([str(notify), "--kind", "ask", "--waits-on", "三浦さん", message],
                                  cwd=cwd, check=True, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as error:
            detail = (getattr(error, "stderr", None) or str(error)).strip().rpartition("\n")[-1]
            return f"login-check: expired (first_run={key}, count={count}, notify_failed={detail})"
        ask_id = extract_ask_id(proc.stdout)
        state[scope] = {"first_run_id": key, "ask_id": ask_id}
        try:
            save_login_state(state_path, state)
        except OSError as error:
            return f"login-check: expired (first_run={key}, count={count}, notified ask={ask_id or '-'}, state_save_failed={error})"
        return f"login-check: expired (first_run={key}, count={count}, notified ask={ask_id or '-'})"
    if relevant[0].get("status") == "completed" and active_alert:
        ask_id = active_alert.get("ask_id")
        if ask_id:
            if error_detail := withdraw_login_ask(notify, ask_id, cwd):
                return f"login-check: ok (withdraw_failed ask={ask_id}, error={error_detail})"
        state.pop(scope, None)
        try:
            save_login_state(state_path, state)
        except OSError as error:
            return f"login-check: ok (withdrawn ask={ask_id or '-'}, state_save_failed={error})"
        return f"login-check: ok (withdrawn ask={ask_id or '-'})"
    return "login-check: ok"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"),
                        help="Orca CLI executable (default: $ORCA_CLI_COMMAND or orca)")
    parser.add_argument("--ps-json", help="read `orca worktree ps --json` output from this file")
    parser.add_argument("--runs-json", help="read `orca automations runs --json` output from this file")
    parser.add_argument("--workspace",
                        help="triage workspace path (default: hourly workspace from ORCA_TRIAGE_ROLES)")
    parser.add_argument("--notify", default=NOTIFY,
                        help="triage-notify executable for login expiry alerts (default: %(default)s)")
    parser.add_argument("--login-state", type=Path,
                        default=Path(os.environ.get("TRIAGE_PRECHECK_LOGIN_STATE") or LOGIN_ALERT_STATE),
                        help="JSON file recording open login-expiry alerts (default: %(default)s)")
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
    state_path = args.login_state.expanduser()
    notify_path = Path(args.notify).expanduser()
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
                            and (pane := pane_of(agent)) in scheduled_panes}
        background = {pane: (run.get("usage") or {}).get("providerSessionId") for run in runs
                      if isinstance(pane := run.get("terminalPaneKey"), str) and pane in background_panes}
        reason = hourly_shells.precheck_reason(args.orca, args.workspace, background) if background else None
        login_line = check_login_expiry(runs, args.workspace, state_path, notify_path)
        blocking = [agent for agent in active if scheduled_turn_working(agent, scheduled_panes)
                    or reason and pane_of(agent) in background]
        if blocking:
            print(f"skip: a scheduled turn in {args.workspace} is working")
            print(working_tabs_line(blocking))
            if reason:
                print(reason)
            print(login_line)
            return 1
        print(f"run: start a fresh session in {args.workspace}")
        print(login_line)
        return 0
    try:
        runs = runs_page(args.orca, args.workspace, args.runs_json)
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError, AttributeError) as error:
        login_line = f"login-check: skipped (could not read runs: {error})"
    else:
        login_line = check_login_expiry(runs, args.workspace, state_path, notify_path)
    print(f"run: start a fresh session in {args.workspace}")
    print(login_line)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        failed(error)
