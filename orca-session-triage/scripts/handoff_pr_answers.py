"""Find the lead's hourly ask answers that are newer than a named PR."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
import os
import re
import shlex
import sys

import ask_state
import hourly_state
import inbox_read
import lead_decisions
import triage_roles

from lead_decisions import PullRequest

REPO = r"[a-z0-9-]+/[a-z0-9._-]+"
MANUAL_ANSWER = "inbox_read.py answered"
PR_URL = re.compile(rf"https://github\.com/({REPO})/pull/([0-9]+)/?", re.IGNORECASE | re.ASCII)
REFERENCE = re.compile(
    rf"(?<![\w./-])(?:https://github\.com/(?P<url_repo>{REPO})/pull/(?P<url_number>[0-9]+)"
    rf"|(?:(?P<repo>{REPO})[ \t]*|[a-z0-9._-]+)?#(?P<numbers>[0-9]+(?:\+#?[0-9]+)*)"
    r"|\bPR[ \t]+(?P<pr_number>[0-9]+))(?!\w)",
    re.IGNORECASE | re.ASCII,
)


def references(text: str) -> set[PullRequest]:
    """A reference without a full repository has an empty repo."""
    return {
        PullRequest((ref["url_repo"] or ref["repo"] or "").casefold(), int(number))
        for ref in REFERENCE.finditer(text)
        for number in re.findall(r"[0-9]+", ref["url_number"] or ref["numbers"] or ref["pr_number"])
    }


@dataclass(frozen=True)
class Answer:
    ask_id: str
    at: str
    text: str
    candidate: bool


def display(answer: Mapping[str, object]) -> str:
    label = "指揮の回答候補（リポジトリ未特定）" if answer["candidate"] else "指揮の回答"
    return f"{label}（{answer['at']}、ask {answer['ask_id']}）{' '.join(str(answer['text']).split())}"


class Answers:
    def __init__(self) -> None:
        self.by_pr: dict[PullRequest, list[tuple[datetime, Answer]]] = defaultdict(list)

    def recent(self, url: str, updated_at: str | None) -> list[Answer]:
        match = PR_URL.fullmatch(url)
        updated = lead_decisions.moment(updated_at)
        if not match or updated is None:
            return []
        repo, number = match[1].casefold(), int(match[2])
        matches = [*self.by_pr.get(PullRequest(repo, number), ()), *self.by_pr.get(PullRequest("", number), ())]
        ordered = sorted(matches, key=lambda pair: (pair[0], not pair[1].candidate), reverse=True)
        found: dict[str, Answer] = {}
        for at, answer in ordered:
            if at > updated:
                found.setdefault(answer.ask_id, answer)
        return list(found.values())


def workspace_matches(workspace: object, expected: str | Path | None, default_name: str) -> bool:
    if not isinstance(workspace, str) or not workspace:
        return False
    path = workspace.split("::", 1)[-1]
    return ask_state.same_workspace(path, str(expected)) if expected else Path(path).name == default_name


def read(entries: Iterable[dict] | None = None, *, lead: str | None = None, hourly: str | None = None,
         state_file: Path | None = None) -> Answers:
    indexed = Answers()
    try:
        if entries is None:
            entries = inbox_read.inbox_entries(inbox_read.paths()[0])
        roles = triage_roles.load_roles()
        hourly_path = roles["hourly"].workspace if "hourly" in roles else hourly
        asks = {entry["id"]: entry for entry in entries if entry.get("kind") == "ask"
                and isinstance(entry.get("id"), str)
                and workspace_matches(entry.get("worktree"), hourly_path, "triage-hourly")}
        if not asks:
            return indexed
        state_file = state_file or Path(os.environ.get("TRIAGE_HOURLY_STATE") or hourly_state.DEFAULT_STATE)
        lead_path = lead or (roles["lead"].workspace if "lead" in roles else
                             hourly_state.appointed_lead(hourly_state.read(state_file.expanduser())))
        records = inbox_read.effective_answer_entries(inbox_read.answer_entries(inbox_read.answers_path()))
    except FileNotFoundError:
        return indexed
    except (OSError, ValueError, RuntimeError) as error:
        print(f"定時の引き継ぎへの回答を読み込めません: {error}", file=sys.stderr)
        return indexed
    notes: dict[str, dict] = {}
    substantive = []
    for record in records:
        ask_id = record["id"]
        ask = asks.get(ask_id.partition(":")[0])
        sender = record.get("sender") or {}
        stamp = record.get("ts")
        text = record.get("sent_text") or record.get("note")
        if (ask is None or not isinstance(sender, dict)
                or not workspace_matches(sender.get("worktree"), lead_path, "triage-lead")
                or not isinstance(stamp, str) or (at := lead_decisions.moment(stamp)) is None
                or not isinstance(text, str) or not text.strip() or lead_decisions.delivery_only(text)):
            continue
        if at < (inbox_read.asked_at(ask) or at):
            continue
        candidate = {**record, "at": at, "text": text}
        if record.get("how") in inbox_read.SUBSTANTIVE_ANSWERS:
            substantive.append(candidate)
        elif record.get("how") == MANUAL_ANSWER:
            notes[ask_id] = candidate
    for ask_id, record in {**notes, **inbox_read.current_answers(substantive)}.items():
        text = record["text"]
        for pr in references(text):
            indexed.by_pr[pr].append((record["at"], Answer(ask_id, record["ts"], text, not pr.repo)))
    return indexed


def send_notes(body: str, entries: Iterable[dict], *, lead: str | None = None,
               hourly: str | None = None, state_file: Path | None = None) -> Iterable[str]:
    prs = sorted((pr for pr in references(body) if pr.repo), key=lambda pr: (pr.repo, pr.number))
    if not prs:
        return
    answers = read(entries, lead=lead, hourly=hourly, state_file=state_file)
    by_repo: dict[str, list[int]] = defaultdict(list)
    for pr in prs:
        if pr in answers.by_pr or PullRequest("", pr.number) in answers.by_pr:
            by_repo[pr.repo].append(pr.number)
    for repo, numbers in by_repo.items():
        states = lead_decisions.github_pr_states(repo, numbers) or {}
        for number, state in states.items():
            url = f"https://github.com/{repo}/pull/{number}"
            for answer in answers.recent(url, state.updated_at):
                yield f"{repo}#{number} {display(asdict(answer))}"
                if not answer.candidate:
                    key = f"asana:<項目>:{repo}#{number}"
                    command = shlex.join(["lead_decisions.py", "record", "--decision", key, "--answer-file", "FILE",
                                          "--value", "<値>", "--decided-at", answer.at])
                    yield f"  記録するには <項目>、<値>、FILE を指定: {command}"
