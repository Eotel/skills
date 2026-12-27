"""Worktrees whose last conversation has waited on an answer for over seven days, and the list kept of them."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
from typing import TypedDict

import lead_decisions
import scan_sessions

AGE = timedelta(days=7)
WAITING_CLASS = "waiting"
ACTIVE_CLASSES = ("working", "in_progress")
COMMENT_KEEPS = ("残す", "消さない", "保留", "待ち")
DEFAULT_BRANCH = "origin/HEAD"
LIST_NAME = "aged-waits.jsonl"
WAITING_FOR_CHARS = 600
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class Session(TypedDict):
    agent: str
    id: str
    path: str


class AgedWait(TypedDict):
    sessions: list[Session]
    last_at: str
    waiting_for: list[str]
    asks: list[str]


@dataclass(frozen=True)
class Question:
    """An unanswered question that keeps a row: the blocker it adds, when its agent sent it, and its words.

    `presented` marks one the hourly tab lists again on its own, so its time says nothing about the agent.
    """

    blocker: str
    at: datetime | None
    text: str
    ask: str | None = None
    presented: bool = False


@dataclass
class Questions:
    asked: list[Question] = field(default_factory=list)
    answered_at: list[datetime] = field(default_factory=list)

    def blockers(self) -> set[str]:
        return {question.blocker for question in self.asked}


def sessions_of(row: Mapping) -> list[Session]:
    files = [
        ("claude", (row.get("claude") or {}).get("transcript")),
        *(("codex", item.get("rollout")) for item in row.get("codex") or []),
    ]
    return [
        {"agent": agent, "id": match[0], "path": name}
        for agent, name in files
        if name and (match := SESSION_ID.search(Path(name).name))
    ]


def last_conversation(row: Mapping) -> datetime | None:
    claude, message = row.get("claude") or {}, row.get("orca_message") or {}
    stamps = [
        claude.get("final_at"),
        claude.get("last_user_at"),
        claude.get("pending_question_at"),
        claude.get("pending_call_at"),
        message.get("at"),
        *(
            item.get(key)
            for item in row.get("codex") or []
            for key in (
                "last_assistant_at",
                "last_user_at",
                "turn_started_at",
                "api_error_at",
            )
        ),
        *(card.get("done_at") for card in row.get("done_cards") or []),
        *(report.get("at") for report in (row.get("inbox") or {}).values()),
        *(
            (report.get("answered") or {}).get("at")
            for report in (row.get("inbox") or {}).values()
        ),
    ]
    return max(
        (at for stamp in stamps if (at := scan_sessions.parse_time(stamp))),
        default=None,
    )


def kept_by_decision(
    row: Mapping, decisions: Iterable[lead_decisions.Decision]
) -> bool:
    """A lead's answer that names the worktree and keeps it, whatever key it was recorded under."""
    named = re.compile(rf"(?<![\w-]){re.escape(Path(row['path']).name)}(?![\w-])")
    return any(
        scan_sessions.KEEP_DECISION.search(sentence)
        for decision in decisions
        for sentence in (
            [decision.answer]
            if named.search(decision.decision)
            else re.split(r"[。\n]", decision.answer)
        )
        if named.search(decision.decision) or named.search(sentence)
    )


def kept_by_comment(comment: str | None) -> bool:
    return any(word in (comment or "") for word in COMMENT_KEEPS)


def find(
    row: dict,
    now: datetime,
    questions: Questions,
    decisions: Iterable[lead_decisions.Decision],
) -> AgedWait | None:
    """The wait that lets the hourly cleanup list and remove ROW, or None when any other reason keeps it."""
    if (
        row.get("main")
        or row.get("environment")
        or row.get("pr")
        or row.get("linked_pr")
        or row.get("automation_blocker")
        or row.get("pending_handoffs")
        or kept_by_comment(row.get("comment"))
    ):
        return None
    if set(row.get("cleanup_blockers") or []) - questions.blockers():
        return None
    if (
        row.get("removal_decision") and not scan_sessions.removal_approved(row)
    ) or kept_by_decision(row, decisions):
        return None
    state = (row.get("verdict") or {}).get("class") or row["class"]
    if state in ACTIVE_CLASSES or state != WAITING_CLASS and not questions.asked:
        return None
    last, sessions = last_conversation(row), sessions_of(row)
    cutoff = now - AGE
    if last is None or last >= cutoff or not sessions:
        return None
    if any(
        not question.presented and (question.at is None or question.at >= cutoff)
        for question in questions.asked
    ):
        return None
    if any(at >= cutoff for at in questions.answered_at):
        return None
    said = scan_sessions.final_message(row)["text"]
    return {
        "sessions": sessions,
        "last_at": last.isoformat(),
        "waiting_for": list(
            dict.fromkeys(
                filter(
                    None,
                    [
                        *(question.text for question in questions.asked),
                        said.strip()[-WAITING_FOR_CHARS:],
                        *(row.get("reasons") or []),
                    ],
                )
            )
        ),
        "asks": [question.ask for question in questions.asked if question.ask],
    }


def record(row: Mapping, head: str, state_file: Path, now: datetime) -> Path:
    """Append the removal's record before it happens, so the conversation and the question can be found again."""
    wait = row["aged_wait"]
    destination = state_file.with_name(LIST_NAME)
    destination.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "recorded_at": now.isoformat(),
        "path": row["path"],
        "repo": row.get("repo"),
        "branch": (row.get("branch") or "").removeprefix("refs/heads/"),
        "head": head,
        **wait,
    }
    with destination.open("a", encoding="utf-8") as output:
        output.write(json.dumps(entry, ensure_ascii=False) + "\n")
        output.flush()
        os.fsync(output.fileno())
    return destination
