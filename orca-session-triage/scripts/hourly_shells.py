"""Diagnose self-matching pgrep loops left by a scheduled triage turn."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

import hourly_runtime
import rm_check


SELF_WAIT = re.compile(r"""\b(?:until|while)\b.+?\bpgrep\s+-f\s+(['"])([A-Za-z0-9_./ -]+)\1.+?\bsleep\s+\d+""", re.S)
SHELL = re.compile(r"^(?:\S*/)?(?:zsh|bash|sh)\s+-[a-z]*c\s+")


def wait_pattern(command: str) -> str | None:
    if not SHELL.match(command):
        return None
    match = SELF_WAIT.search(command.replace("'\"'\"'", "'"))
    return match[2] if match else None


def self_waits(table: dict[int, tuple[int, str]], pids: set[int]) -> list[tuple[int, str]]:
    found = []
    for pid in sorted(pids & table.keys()):
        command = table[pid][1]
        expression = wait_pattern(command)
        if expression is None or not re.search(expression, command):
            continue
        matches = {other for other, (_, args) in table.items() if re.search(expression, args)
                   and Path(args.split(None, 1)[0]).name != "pgrep"}
        if matches == {pid}:
            found.append((pid, command))
    return found


def blockers(handle: str) -> list[tuple[int, str]]:
    table = rm_check.process_table() or {}
    candidates = [pid for pid, (_, command) in table.items() if wait_pattern(command)]
    owners = rm_check.process_handles(candidates)
    return self_waits(table, {pid for pid, terminal in owners.items() if terminal == handle})


def describe(jobs: list[tuple[int, str]]) -> str | None:
    if not jobs:
        return None
    lines = [f"PID {pid} {' '.join(command.split())}" for pid, command in jobs]
    return "\n".join(["定時の shell が自分の命令行だけに一致する pgrep を待っています。",
                      *lines, "指揮へ PID と命令行を送り、この定時が起動した shell を確認してください。"])


def stop_reason(orca: str) -> str | None:
    handle = os.environ.get("ORCA_TERMINAL_HANDLE")
    if not handle or not os.environ.get("ORCA_PANE_KEY"):
        return None
    jobs = blockers(handle)
    if not jobs:
        return None
    try:
        return describe(jobs) if hourly_runtime.own_run(orca) else None
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        return None


def precheck_reason(orca: str, workspace: str, panes: set[str]) -> str | None:
    try:
        terminals = hourly_runtime.orca_result(orca, "terminal", "list", "--worktree", f"path:{Path(workspace)}")
        jobs = [job for term in terminals["terminals"] if hourly_runtime.pane_key(term) in panes
                and term.get("handle") for job in blockers(term["handle"])]
        return describe(jobs)
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        return None
