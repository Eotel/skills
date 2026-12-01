"""Diagnose self-matching pgrep loops left by a scheduled triage turn."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys

import hourly_runtime
import rm_check
from scan_sessions import ancestry


SELF_WAIT = re.compile(r"""\b(?:until|while)\b.+?\bpgrep\s+((?:-[af]+\s+)+)(['"])([A-Za-z0-9_./ -]+)\2.+?\bsleep\s+\d+""", re.S)
SHELL = re.compile(r"^(?:\S*/)?(?:zsh|bash|sh)\s+-[a-z]*c\s+")


def wait_pattern(command: str) -> tuple[str, bool] | None:
    if not SHELL.match(command):
        return None
    match = SELF_WAIT.search(command.replace("'\"'\"'", "'"))
    return (match[3], "a" in match[1]) if match and "f" in match[1] else None


def self_waits(table: dict[int, tuple[int, str]], pids: set[int]) -> list[tuple[int, str]]:
    found = []
    waiters = {pid: wait for pid in pids & table.keys() if (wait := wait_pattern(table[pid][1]))}
    for pid, (expression, include_ancestors) in sorted(waiters.items()):
        command = table[pid][1]
        excluded = set(ancestry(pid, table)) if sys.platform == "darwin" and not include_ancestors else set()
        matches = {other for other, (_, args) in table.items() if re.search(expression, args)
                   and other not in excluded and Path(args.split(None, 1)[0]).name != "pgrep"}
        if matches and all(other in waiters and waiters[other][0] == expression for other in matches):
            found.append((pid, command))
    return found


def blockers(handle: str | None, session: str | None = None, caller: int | None = None) -> list[tuple[int, str]]:
    table = rm_check.process_table() or {}
    candidates = [pid for pid, (_, command) in table.items() if wait_pattern(command)]
    owners = rm_check.process_handles(candidates)
    root = rm_check.tab_root(caller, table) if caller is not None else None
    tag = (re.compile(rf"""\bCODEX_COMPANION_SESSION_ID=['"]?{re.escape(session)}(?:['"]|\s|;|$)""")
           if session else None)
    pids = {pid for pid in candidates
            if owners.get(pid) == handle and handle is not None
            or pid not in owners and (
                root is not None and rm_check.tab_root(pid, table) == root
                or tag is not None and tag.search(table[pid][1]))}
    return self_waits(table, pids)


def describe(jobs: list[tuple[int, str]]) -> str | None:
    if not jobs:
        return None
    lines = [f"PID {pid} {' '.join(command.split())}" for pid, command in jobs]
    return "\n".join(["定時の pgrep が同じタブの待機用 shell にだけ一致しています。",
                      *lines, "指揮へ PID と命令行を送り、この定時が起動した shell を確認してください。"])


def stop_reason(orca: str, session: str | None) -> str | None:
    handle = os.environ.get("ORCA_TERMINAL_HANDLE")
    if not handle or not os.environ.get("ORCA_PANE_KEY"):
        return None
    jobs = blockers(handle, session, os.getpid())
    if not jobs:
        return None
    try:
        return describe(jobs) if hourly_runtime.own_run(orca) else None
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        return None


def precheck_reason(orca: str, workspace: str, panes: dict[str, str | None]) -> str | None:
    try:
        terminals = hourly_runtime.orca_result(orca, "terminal", "list", "--worktree", f"path:{Path(workspace)}")
        jobs = [job for term in terminals["terminals"] if (pane := hourly_runtime.pane_key(term)) in panes
                and term.get("handle") for job in blockers(term["handle"], panes[pane])]
        return describe(jobs)
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        return None
