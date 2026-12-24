"""Refuse a handoff that asks to mark an issue 連絡済 while a developer holds it.

backlog-watch's handoff_status.py decides the status from the assignee's role in the recipients
list; backlog-post follows the same rules. This only reads Backlog.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import subprocess
import time
from types import ModuleType

from customer_reply_draft import read_backlog

RULES = Path("~/.agents/skills/backlog-watch/scripts/handoff_status.py")
READ_BUDGET = 20
ISSUE_KEY = re.compile(r"(?<![A-Z0-9_])([A-Z][A-Z0-9_]*)-\d+(?![\d-])")
MARK_CONTACTED = re.compile(
    r"連絡済み?[^\n。、]{0,12}?[」』）)]?\s*(?:に|へ)\s*(?:変更|変え|更新|切り替え|設定|進め|して|する)(?P<rest>[^\n。]*)"
)
NOT_A_REQUEST = re.compile(
    r"^(?:する(?:必要|予定|こと)(?:は|が)(?:ない|ありません)|は?済|して?は(?:いけ|なら)|は(?:いけ|なら)"
    r"|は?し?(?:ない|ません|ず|不要|まし?た|た(?!め)))")
ITEM_START = re.compile(r"^\s*(?:[-*]|\d+[.)、]|#+)\s")


def keys_to_mark_contacted(body: str) -> list[str]:
    keys: list[str] = []
    current: list[str] = []
    for line in body.splitlines():
        if ITEM_START.match(line) or not line.strip():
            current = []
        position = 0
        for match in MARK_CONTACTED.finditer(line):
            named = [
                found[0] for found in ISSUE_KEY.finditer(line, position, match.start())
            ]
            current = named or current or [found[0] for found in ISSUE_KEY.finditer(line, match.start())]
            position = match.end()
            if not NOT_A_REQUEST.match(match["rest"]):
                keys += current
        current = [found[0] for found in ISSUE_KEY.finditer(line, position)] or current
    return list(dict.fromkeys(keys))


def load_rules() -> ModuleType:
    path = RULES.expanduser()
    spec = importlib.util.spec_from_file_location("backlog_watch_handoff_status", path)
    if not path.is_file() or spec is None or spec.loader is None:
        raise OSError(f"{path} を読み込めません")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def contacted_problem(key: str, rules: ModuleType, deadline: float) -> str | None:
    issue = read_backlog(f"issues/{key}", deadline, dict)
    statuses = read_backlog(f"projects/{issue['projectId']}/statuses", deadline, list)
    project = key.rpartition("-")[0]
    assignee = issue.get("assignee")
    if not assignee:
        return f"{key}: 担当者が未設定のため、状態を判定できません"
    try:
        expected = rules.handoff_status(
            project,
            statuses,
            assignee,
            (issue.get("createdUser") or {}).get("id"),
            rules.recipient_roles(),
        )
        contacted = rules.contacted_status(project, statuses)
    except rules.Undecided as error:
        return f"{key}: {error}"
    if expected["id"] == contacted["id"]:
        return None
    return f"{key}: 担当は開発者（{assignee.get('name')}）のため、正しい状態は「{expected['name']}」です"


def contacted_problems(body: str) -> list[str]:
    keys = keys_to_mark_contacted(body)
    if not keys:
        return []
    deadline = time.monotonic() + READ_BUDGET
    problems = []
    try:
        rules = load_rules()
        for key in keys:
            if problem := contacted_problem(key, rules, deadline):
                problems.append(problem)
    except (
        OSError,
        ValueError,
        KeyError,
        TimeoutError,
        subprocess.SubprocessError,
    ) as error:
        problems.append(
            f"{'、'.join(keys)}: 状態を照合できませんでした（{type(error).__name__}）"
        )
    return problems
