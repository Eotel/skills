#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Keep decisions shared by successive hourly triage sessions in one JSON file.

Use --state-file for an isolated copy. Mutations lock beside the file and replace
it atomically, so a waiting session and a new run cannot lose each other's edits.

`stale-asks --from SCAN_JSON` sets each waiting row of a saved scan against the lane's inbox
reports and the answers answer_evidence.py finds, and names the questions left in front of no one,
with each wait on the user's own action (`user-wait`) read now the way it was recorded to be checked.

The triage workspace's Orca comment is written from the state: `asked` and `asked-many` (by default in the workspace
of the hourly triage automation) start it with 「要判断: 」 and the first line of each question asked there still
open, `answered` and `withdraw` take a settled one off, and `comment --result TEXT` adds the run's line,
「HH:MM の定時: TEXT」, after them.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
import fcntl
from functools import cached_property
import hashlib
import json
from operator import itemgetter
import os
from pathlib import Path
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Protocol
import uuid

import answer_evidence
import ask_state
from commitment_store import CommitmentWriteError, linked_workspaces, read_document, write_destination, writing
from harness_github import use_harness_account
import hourly_runs
import hourly_runtime
import inbox_read
import json_output
import lead_decisions
import retro
import scan_sessions
import triage_providers
import triage_roles

DEFAULT_STATE = os.environ.get("TRIAGE_HOURLY_STATE", "~/.cache/orca-session-triage/hourly-state.json")
# Beside the state file: {"repos": ["owner/name", ...]} whose open issues become requests.
ISSUE_REPOS = "issue-repos.json"
REPO_SLUG = re.compile(r"[\w.-]+/[\w.-]+")
ISSUE_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/issues/\d+")
ISSUE_LIMIT = 1000  # open issues gh lists per repository; a list this long may be cut
GH_TIMEOUT = 60
# A paired Mac that does not answer Orca within this is skipped, so a run that reads
# Orca itself still ends well inside the 300 seconds before the next hourly run.
REMOTE_ORCA_TIMEOUT = 15
READ_ERRORS = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError)
# A lane's info that offers the user a choice; open-asks never lists one (2026-10-29: 14 hours unseen).
PRESENTED = "提示済み・未回答"
NO_HANDOFF = "no_handoff"
HANDOFF_QUESTIONS = frozenset(("unasked", "unanswered", "unpresented_handoff", "rejected", PRESENTED))
SETTLED_CANDIDATES = "解消の候補"
UNDELIVERED_BOARD_ANSWER = "回答済み・未配信"
NAMED_ID = re.compile(r"(?<![0-9A-Za-z-])[0-9a-f]{8}(?![0-9A-Za-z])")
CHOICE = re.compile(r"【要(?:判断|承認|確認)】|どちら(?!も)|どれに|選択肢|選んで|(?:ます|です|でしょう)か[。？?]")
# In a done report, any wording that leaves a decision to its reader, with or without a question mark.
DONE_ASKS = re.compile(CHOICE.pattern + r"|よいか|(?:判断|確認|承認|回答)を?お願い|ご(?:判断|承認|回答)|か\s*$", re.M)
EXCERPT = 160
# A question's 「関わる issue」 on GitHub: owner/name#12, or the issue's or PR's URL. A Backlog key is not read.
GITHUB_REF = re.compile(r"(?:https://github\.com/)?([\w.-]+/[\w.-]+)(?:#|/(?:issues|pull)/)(\d+)")
CLOSED_STATES = frozenset(("CLOSED", "MERGED"))
# A `user-wait` check: a check run on a PR (license/cla), or a secret each listed repository must hold.
PR_REF = re.compile(r"([\w.-]+/[\w.-]+)#(\d+)")
SECRET_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# `ask:<lane>::<ask id>[:<n>[+<n>…]]`, the decision key a question taken from an inbox ask is recorded under.
PREFIXED_ASK = re.compile(r"ask:[0-9a-fA-F]{8}(?:[0-9a-fA-F-]*)(?::\d+(?:\+\d+)*)?")
ASK_DECISION = re.compile(r"ask:.*::([0-9a-fA-F]{8}[0-9a-fA-F-]*)(?::(\d+(?:\+\d+)*))?")
# A question an AskUserQuestion puts is recorded with `asked` just before it: records this long before the call count.
RECORDED_BEFORE = timedelta(minutes=30)
# The newest merged PRs that `asked` names per issue the question names.
MERGED_SHOWN = 5
JST = timezone(timedelta(hours=9))
# An answer text names its recorded time (JST HH:MM) with this; without it, each time of day the text gives
# (13:03, or 12:1x for 12:10-12:19) must be within ANSWER_CLOCK_SLACK minutes of that time.
ANSWERED_AT = "{answered_at}"
CLOCK = re.compile(r"(?<![\d:+])([01]?\d|2[0-3]):([0-5])([\dx])(?!\d)")
HOURLY_TAB_CLOCK = re.compile(r"[ \t]*の[ \t]*定時")
ANSWER_CLOCK_SLACK = 10
# A comment that starts with scan_sessions' decision marker makes the workspace a waiting row.
DECISION_MARKER = "要判断"
HEADLINE = 60  # characters of a question's first line in the comment


@dataclass(frozen=True)
class Issue:
    repo: str
    number: int
    title: str
    url: str
    closing_prs: frozenset[int]
    assignees: tuple[str, ...]
    labels: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Checkout:
    """A worktree and the GitHub issues and PRs its host links to it."""
    identity: str
    repo: str  # owner/name, or the host's repository name when the owner is unknown
    issues: frozenset[int]
    prs: frozenset[int]
    issue_urls: frozenset[str] = frozenset()
    pr_refs: frozenset[tuple[str, int]] = frozenset()

    def works_on(self, issue: Issue) -> bool:
        repo = self.repo.casefold()
        target = issue.repo.casefold()
        if f"https://github.com/{target}/issues/{issue.number}" in self.issue_urls:
            return True
        if any(pr_repo == target and number in issue.closing_prs for pr_repo, number in self.pr_refs):
            return True
        explicit_issue = any(url.endswith(f"/issues/{issue.number}") for url in self.issue_urls)
        explicit_prs = {number for _, number in self.pr_refs}
        same_repo = repo == target or ("/" not in repo and repo == target.split("/")[1])
        return same_repo and ((not explicit_issue and issue.number in self.issues) or
                              bool((self.prs - explicit_prs) & issue.closing_prs))


class WorktreeHost(Protocol):
    """Where the checkouts come from, and which of them a live lane works in.

    Orca is the host today; another one (t3code, say) answers the same two questions.
    """

    def checkouts(self) -> list[Checkout]: ...

    def live_owners(self) -> frozenset[str]: ...

    def identities(self, workspace: str) -> frozenset[str]: ...


@dataclass(frozen=True)
class OrcaHost:
    """Orca's worktrees, read now. Telling a live lane from a finished one takes the scan, so it names none."""
    orca: str

    def checkouts(self) -> list[Checkout]:
        return [checkout_of(scan_keys(worktree)) for worktree in orca_worktrees(self.orca)]

    def live_owners(self) -> frozenset[str]:
        return frozenset()

    def identities(self, workspace: str) -> frozenset[str]:
        return frozenset()


@dataclass(frozen=True)
class SavedScan:
    """The rows scan_sessions.py printed, read without asking Orca again."""
    rows: list[dict]

    def checkouts(self) -> list[Checkout]:
        return [checkout_of(row) for row in self.rows]

    def live_owners(self) -> frozenset[str]:
        """Rows with an agent tab whose class (a careful read's verdict over the scan's) is not finished."""
        return frozenset(scan_sessions.row_identity(row) for row in self.rows
                         if any(term.get("agent") for term in row.get("terminals") or [])
                         and ((row.get("verdict") or {}).get("class") or row.get("class")) != "finished")

    def identities(self, workspace: str) -> frozenset[str]:
        """The rows a workspace name, repository/name, or path selects."""
        return frozenset(map(scan_sessions.row_identity, scan_sessions.matching_rows(self.rows, workspace)))


@dataclass(frozen=True)
class Intake:
    """What one run read: the open issues, the repositories gh listed in full, and the host's checkouts."""
    issues: tuple[Issue, ...]
    complete: frozenset[str]  # lowercased owner/name of each repository whose whole open list gh returned
    checkouts: tuple[Checkout, ...]
    without_open_pr: frozenset[str] = frozenset()
    unverified_prs: frozenset[str] = frozenset()
    unread_repos: frozenset[str] = frozenset()

    @cached_property
    def open_urls(self) -> frozenset[str]:
        return frozenset(issue.url for issue in self.issues)

    def no_longer_open(self, request: dict) -> str | None:
        """owner/name when the request came from an issue that its repository's full open list, read now, lacks."""
        source = request.get("source")
        url = source.get("url") if isinstance(source, dict) and source.get("kind") == "github_issue" else None
        found = ISSUE_URL.fullmatch(url) if isinstance(url, str) else None
        if found is None or found.group(1).lower() not in self.complete or url in self.open_urls:
            return None
        return found.group(1)


def issue_repos(path: Path) -> list[str]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    repos = data.get("repos") if isinstance(data, dict) else None
    if not isinstance(repos, list) or not all(isinstance(repo, str) and REPO_SLUG.fullmatch(repo) for repo in repos):
        raise ValueError(f'{path} must hold {{"repos": ["owner/name", ...]}}')
    return repos


def gh_open_issues(repo: str) -> list[dict]:
    out = subprocess.run(["gh", "issue", "list", "-R", repo, "--state", "open", "--limit", str(ISSUE_LIMIT),
                          "--json", "number,title,url,assignees,labels,closedByPullRequestsReferences"],
                         capture_output=True, text=True, check=True, timeout=GH_TIMEOUT).stdout
    return json.loads(out)


def listed_issues(repo: str) -> list[Issue]:
    return [Issue(repo=repo, number=item["number"], title=item["title"], url=item["url"],
                  closing_prs=frozenset(pr["number"] for pr in item.get("closedByPullRequestsReferences") or []),
                  assignees=tuple(person["login"] for person in item.get("assignees") or []),
                  labels=frozenset(label["name"] for label in item.get("labels") or []))
            for item in gh_open_issues(repo)]


def open_issues(repo: str) -> list[Issue] | None:
    """The open issues gh lists for repo, asking once more after a failed read; None when both fail."""
    try:
        return listed_issues(repo)
    except READ_ERRORS as error:
        print(f"hourly state: reading open issues of {repo} again after: {error}", file=sys.stderr)
    try:
        return listed_issues(repo)
    except READ_ERRORS as error:
        print(f"hourly state: open issues of {repo} not imported: {error}", file=sys.stderr)
        return None


def orca_worktrees(orca: str) -> list[dict]:
    return scan_sessions.collect_worktrees_and_terminals(orca, remote_timeout=REMOTE_ORCA_TIMEOUT)[0]


def scan_keys(worktree: dict) -> dict:
    """An Orca worktree under the key names a scan row gives the same facts."""
    return {"path": worktree["path"], "environment": worktree.get("_environment"), "repo": worktree.get("repo"),
            "linked_pr": worktree.get("linkedPR"), "linked_issue": worktree.get("linkedIssue"),
            "linked_items": worktree.get("linkedItems") or []}


def checkout_of(row: dict) -> Checkout:
    """A scan row's checkout, with the issues and PRs Orca links to it."""
    linked = row.get("linked_pr") or {}
    found = scan_sessions.PR_URL.search(linked.get("url") or "")
    slug = (found.group(1) if found else None) or (row.get("git") or {}).get("github")
    if not slug and not row.get("environment"):
        slug = scan_sessions.origin_slug(row["path"])
    items = [item for item in row.get("linked_items") or [] if isinstance(item, dict)]
    pr_links = [linked, row.get("pr") or {}, *(item for item in items if item.get("type") == "pr")]
    return Checkout(
        identity=scan_sessions.row_identity(row),
        repo=slug or row.get("repo") or "",
        issues=frozenset([*([row["linked_issue"]] if row.get("linked_issue") else []),
                          *(item.get("number") for item in items if item.get("type") == "issue")]),
        prs=frozenset([*(pr["number"] for pr in (linked, row.get("pr") or {}) if pr.get("number")),
                       *(item.get("number") for item in items if item.get("type") == "pr")]),
        issue_urls=frozenset(url.casefold() for item in items if item.get("type") == "issue"
                             and isinstance(url := item.get("url"), str) and ISSUE_URL.fullmatch(url)),
        pr_refs=frozenset((ref[1].casefold(), int(ref[2])) for pr in pr_links
                          if (ref := scan_sessions.PR_URL.fullmatch(pr.get("url") or ""))))


def issue_intake(state: Path, host: WorktreeHost) -> Intake | None:
    """Open issues of the listed repositories and the host's checkouts, or None when none are listed.

    A repository gh cannot read twice is left out with a warning; without the checkouts nothing is imported.
    """
    repos = issue_repos(state.parent / ISSUE_REPOS)
    if not repos:
        return None
    try:
        checkouts = tuple(host.checkouts())
    except READ_ERRORS as error:
        print(f"hourly state: open issues not imported, worktrees unreadable: {error}", file=sys.stderr)
        return None
    read = {repo: open_issues(repo) for repo in repos}
    listed = {repo: issues for repo, issues in read.items() if issues is not None}
    without_open_pr: set[str] = set()
    unverified_prs: set[str] = set()
    for repo, issues in listed.items():
        candidates = {issue.number: issue.url.casefold() for issue in issues
                      if issue.labels & {"needs-triage", "ready-for-agent"}}
        unverified_prs.update(candidates.values())
        try:
            related = issue_open_prs(repo, list(candidates))
        except ValueError as error:
            print(f"hourly state: {error}", file=sys.stderr)
            continue
        unverified_prs.difference_update(url.casefold() for url in related)
        without_open_pr.update(url.casefold() for url, prs in related.items() if not prs)
    return Intake(issues=tuple(issue for issues in listed.values() for issue in issues),
                  complete=frozenset(repo.lower() for repo, issues in listed.items() if len(issues) < ISSUE_LIMIT),
                  checkouts=checkouts, without_open_pr=frozenset(without_open_pr),
                  unverified_prs=frozenset(unverified_prs),
                  unread_repos=frozenset(repo.casefold() for repo in read if read[repo] is None))


def import_issues(data: dict, intake: Intake) -> None:
    """Record each open issue as a request once; an ownerless one gets the checkout that works on it."""
    recorded = {request["source"].get("url"): request for request in data["requests"].values()
                if isinstance(request.get("source"), dict)}
    for issue in intake.issues:
        owner = next((checkout.identity for checkout in intake.checkouts if checkout.works_on(issue)), None)
        request = recorded.get(issue.url)
        if request is None:
            data["requests"][uuid.uuid4().hex[:16]] = {
                "original": f"{issue.title}\n{issue.url}", "symptom": f"{issue.repo}#{issue.number} is open",
                "owner": owner, "opened_at": stamp(), "closed_at": None, "closure_evidence": None,
                "source": {"kind": "github_issue", "url": issue.url, "assignees": list(issue.assignees)}}
        elif request["closed_at"] is None and request["owner"] is None and owner:
            request["owner"] = owner


def owner_report(data: dict, live: frozenset[str], intake: Intake | None,
                 linked: frozenset[str] = frozenset()) -> dict[str, list[dict]]:
    """Open requests neither owned by a live lane nor `linked` to one; apart from them, those whose GitHub issue is
    no longer open."""
    open_requests = [(key, request, intake.no_longer_open(request) if intake else None)
                     for key, request in data["requests"].items() if request["closed_at"] is None]
    needs_owner = [{"id": key, **request} for key, request, gone in open_requests
                   if gone is None and request["owner"] not in live and key not in linked]
    if intake:
        live_checkouts = [checkout for checkout in intake.checkouts if checkout.identity in live]
        triage_labels = {
            issue.url: sorted(labels) for issue in intake.issues
            if (labels := issue.labels & {"needs-triage", "ready-for-agent"})
            and issue.url.casefold() in intake.without_open_pr
            and not any(checkout.works_on(issue) for checkout in live_checkouts)
        }
        for request in needs_owner:
            source = request.get("source") or {}
            if labels := triage_labels.get(source.get("url")):
                request["source"] = {**source, "triage_labels": labels}
            elif url := source.get("url"):
                if url.casefold() in intake.unverified_prs:
                    request["source"] = {**source, "triage_prs_unverified": True}
                elif (match := ISSUE_URL.fullmatch(url)) and match[1].casefold() in intake.unread_repos:
                    request["source"] = {**source, "triage_issue_unverified": True}
    return {
        "needs_owner": needs_owner,
        "closed_issues": [{"id": key, **request,
                           "decided_by": f"gh issue list -R {gone} --state open in this run does not list it"}
                          for key, request, gone in open_requests if gone is not None],
    }


def excerpt(text: object) -> str:
    compact = " ".join(str(text or "").split())
    return compact[:EXCERPT] + ("…" if len(compact) > EXCERPT else "")


def report_view(item: dict) -> dict:
    return {"id": item.get("id") or "", "ts": item.get("ts") or "", "text": excerpt(item.get("text"))}


def answer_view(answer: answer_evidence.Answer) -> dict:
    return {"at": answer.at.isoformat(), "source": answer.source, "text": excerpt(answer.text)}


def gh_json(args: list[str]) -> tuple[Any, str | None]:
    """What gh printed as JSON, else None and why, in gh's own words: on 2026-11-10 `gh secret list` on a guessed
    repository name failed with 2>/dev/null and was read as 0 secrets."""
    try:
        out = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=GH_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        return None, str(error)
    try:
        return json.loads(out.stdout), None
    except ValueError:
        return None, " ".join((out.stderr or out.stdout or f"gh exited {out.returncode}").split())[:200]


def pr_check(ref: str, name: str) -> dict:
    found = PR_REF.fullmatch(ref.strip())
    if found is None or not name.strip():
        raise ValueError(f"--pr-check takes OWNER/NAME#N and a check name, not: {ref} {name}")
    return {"kind": "pr_check", "repo": found[1], "number": int(found[2]), "name": name.strip()}


def secret_check(values: list[str]) -> dict:
    name, *repos = values
    if not SECRET_NAME.fullmatch(name) or not repos or not all(REPO_SLUG.fullmatch(repo) for repo in repos):
        raise ValueError("--secret takes a secret name and the OWNER/NAME of each repository that must hold it, not: "
                         + " ".join(values))
    return {"kind": "secret", "name": name, "repos": list(dict.fromkeys(repos))}


def check_now(check: dict) -> dict:
    """A user-wait check read now. A PR check gets `state`, gh's bucket of its runs of that name (fail, cancel, pending,
    pass, skipping, the first of these any run has), or `missing` when the PR has none; a secret gets, per
    repository, whether it holds the secret. `unread` says why gh could not read one, instead of a state."""
    if check["kind"] == "command":
        try:
            result = subprocess.run(["/bin/sh", "-c", check["command"]], cwd=check["cwd"],
                                    capture_output=True, text=True, timeout=GH_TIMEOUT)
            return {**check, "exit_code": result.returncode, "unread": None}
        except (OSError, subprocess.SubprocessError) as error:
            return {**check, "exit_code": None, "unread": str(error)}
    if check["kind"] == "pr_check":
        runs, why = gh_json(["pr", "checks", str(check["number"]), "-R", check["repo"], "--json", "name,bucket"])
        if why is None and not isinstance(runs, list):
            why = "gh pr checks printed no list"
        buckets = {run.get("bucket") for run in runs or [] if isinstance(run, dict) and run.get("name") == check["name"]}
        state = None if why else next((bucket for bucket in ("fail", "cancel", "pending", "pass", "skipping")
                                       if bucket in buckets), "missing")
        return {**check, "state": state, "unread": why}
    holders = []
    for repo in check["repos"]:
        listed, why = gh_json(["secret", "list", "-R", repo, "--json", "name"])
        if why is None and not isinstance(listed, list):
            why = "gh secret list printed no list"
        holders.append({"repo": repo, "unread": why, "present": None if why else any(
            isinstance(item, dict) and item.get("name") == check["name"] for item in listed)})
    return {**check, "repos": holders}


def check_done(check: dict) -> bool:
    if check["kind"] == "command":
        return check["exit_code"] == 0
    if check["kind"] == "pr_check":
        return check["state"] == "pass"
    return all(holder["present"] for holder in check["repos"])


def user_waits_now(data: dict, now: datetime) -> list[dict]:
    """Each open user-wait, its checks read now, as a stale-asks item; `checks_done` when every check holds."""
    items = []
    for key, wait in data["user_waits"].items():
        if wait["closed_at"] is not None:
            continue
        checks = [check_now(check) for check in wait["checks"]]
        if all(map(check_done, checks)):
            continue
        since = scan_sessions.parse_time(wait["started_at"]) or now
        items.append({"row": wait["row"], "name": Path(wait["row"].split("::", 1)[-1]).name if wait["row"] else "-",
                      "state": "user_wait", "id": key, "since": wait["started_at"], "question": excerpt(wait["text"]),
                      "checks": checks, "checks_done": all(map(check_done, checks)), "ask": None, "answer": None,
                      "age_minutes": int((now - since).total_seconds() // 60)})
    return items


def presented_state(data: dict, key: str, item: dict, decisions: Mapping[str, lead_decisions.Decision],
                    answer_at: datetime | None = None) -> str:
    """"settled" once closed, or once a question asked under KEY (or covering it) is answered or the lead decides KEY
    after the item's first listing; "asked" while an open question (ask_state.active) asks KEY; else "open".
    An inbox ask's KEY also stands for `ask:KEY`, the form a question, decision, or handoff may hold."""
    forms = key_forms(key)
    listed = scan_sessions.parse_time(item["presented_at"])
    settled_at = [scan_sessions.parse_time(at) for at in (
        *(question.get("answered_at") for question in data.get("questions", {}).values()
          if not question.get("withdrawn_at") and not forms.isdisjoint((question["decision"], *question.get("covers", ())))),
        *(getattr(decisions.get(form), "decided_at", None) for form in forms)) if at]
    if item["closed_at"] is not None or listed is None or any(at and at >= listed for at in [*settled_at, answer_at]):
        return "settled"
    if any(not forms.isdisjoint(question["keys"]) for question in ask_state.active(data, decisions)):
        return "asked"
    return "open"


def bound_asks(history: Iterable[lead_decisions.HandOff]) -> dict[str, str]:
    """The ask each presentation key was last handed off with, whichever form of the key the handoff used."""
    return {presentation_key(item.decision): item.ask_id for item in history if item.ask_id}


def presented_answer_times(data: dict, entries: list[dict], answers_log: Path,
                           handoff_asks: Mapping[str, str]) -> dict[str, datetime]:
    if not data.get("presented"):
        return {}
    known = {row["id"]: row for row in entries if row.get("kind") == "ask" and row.get("id")}
    asks = list(known.values())
    answers = lead_decisions.ask_answers(answers_log)
    resolved = {}
    for key in data["presented"]:
        ref = ask_state.handoff_ref(handoff_asks.get(presentation_key(key)), key, asks, data.get("questions", {}).values())
        if ref and (proof := lead_decisions.ask_answer_for_handoff(ref, answers, known)):
            stamps = [at for part in proof.get("answers", [proof]) if (at := scan_sessions.parse_time(part.get("ts")))]
            if stamps:
                resolved[key] = max(stamps)
    return resolved


def owner_reports(owner: str, since: datetime | None, entries: list[dict]) -> list[dict]:
    """The done and info the owner's worktree sent after `since`, named by its leaf as inbox reports name it."""
    name = Path(owner.split("::", 1)[-1]).name
    return [{**report_view(entry), "worktree": entry.get("worktree"), "repo": entry.get("repo")} for entry in entries
            if entry.get("kind") in ("done", "info") and entry.get("worktree") == name and since is not None
            and (at := scan_sessions.parse_time(entry.get("ts"))) is not None and at > since]


def remaining_after_board_answer(
    ref: tuple[str, frozenset[int]] | None, ask: dict | None, closed: Collection[str], failed: Collection[str],
) -> list[tuple[int, str]] | None:
    if ref is None or ask is None or not any(value.partition(":")[0] == ref[0] for value in failed):
        return None
    hidden = {*closed, *failed}
    if ref[0] in hidden:
        return []
    return [(number, text) for number, text in enumerate(answer_evidence.questions_of(ask), 1)
            if (not ref[1] or number in ref[1]) and f"{ref[0]}:{number}" not in hidden]


def presented_now(data: dict, decisions: Mapping[str, lead_decisions.Decision], now: datetime,
                  entries: list[dict] | None = None, answers: Mapping[str, datetime] | None = None, *,
                  handoffs: Mapping[str, str] | None = None, closed: Collection[str] = (),
                  failed: Collection[str] = ()) -> list[dict]:
    """Each item an hourly report listed that is still open (presented_state), as a stale-asks item. A `user:` item
    (the user's own action) lists in `waiting_reports` the done and info its owner sent after its `since` from the
    inbox `entries`: candidates that it is settled (2026-11-17 20:00, two login waits the lanes had reported done)."""
    known = {row["id"]: row for row in entries or [] if row.get("kind") == "ask" and row.get("id")} if failed else {}
    asks = list(known.values())
    items = []
    for key, item in data["presented"].items():
        if presented_state(data, key, item, decisions, (answers or {}).get(key)) != "open":
            continue
        bound = item.get("ask_ref") or (handoffs or {}).get(presentation_key(key))
        ref = ask_state.handoff_ref(bound, key, asks, data["questions"].values()) if known else None
        ask = known.get(ref[0]) if ref else None
        remaining = remaining_after_board_answer(ref, ask, closed, failed)
        if remaining == []:
            continue
        question = "\n".join(text for _, text in remaining) if remaining else item["text"]
        since = scan_sessions.parse_time(item["since"]) or now
        items.append({"id": key, "row": item["owner"], "owner": item["owner"],
                      "name": Path(item["owner"].split("::", 1)[-1]).name if item["owner"] else "-",
                      "state": PRESENTED, "since": item["since"], "question": excerpt(question),
                      "link": item["link"], "presented_at": item["presented_at"],
                      "ask": {**report_view(ask), "question_numbers": [number for number, _ in remaining]}
                      if ask and remaining else None, "answer": None,
                      "waiting_reports": owner_reports(item["owner"], scan_sessions.parse_time(item["since"]),
                                                       entries or []) if key.startswith("user:") and item["owner"]
                      else [],
                      "age_minutes": int((now - since).total_seconds() // 60)})
    return items


def unpresented_answers(data: dict, entries: list[dict], now: datetime) -> list[dict]:
    forwarded = data.get("for_user")
    if not isinstance(forwarded, dict):
        return []
    pending = {key for key in forwarded if presentation_key(key) not in data["presented"]}
    if not pending:
        return []
    cutoff = now - timedelta(minutes=30)
    reports: dict[tuple[str, str], list[tuple[datetime, dict]]] = {}
    for entry in entries:
        handle, lane = entry.get("handle"), entry.get("worktree")
        if (entry.get("kind") == "info" and entry.get("id") and isinstance(handle, str) and isinstance(lane, str)
                and (at := scan_sessions.parse_time(entry.get("ts"))) is not None and at <= cutoff):
            reports.setdefault((handle, lane), []).append((at, entry))

    items = []
    for key in pending:
        record = forwarded[key]
        if not isinstance(record, dict):
            continue
        owner, handle = record.get("owner"), record.get("handle")
        sent_at = scan_sessions.parse_time(record.get("sent_at"))
        if not isinstance(owner, str) or not isinstance(handle, str) or not handle or sent_at is None:
            continue
        path = Path(owner.rsplit("::", 1)[-1])
        if not path.is_absolute():
            continue
        first = min(((at, entry) for at, entry in reports.get((handle, path.name), ()) if at >= sent_at),
                    key=itemgetter(0), default=None)
        if first is not None:
            at, entry = first
            items.append({"id": key, "owner": owner, "state": "unpresented_answer", "since": at.isoformat(),
                          "info": report_view(entry), "age_minutes": int((now - at).total_seconds() // 60)})
    return sorted(items, key=lambda item: (-item["age_minutes"], item["id"]))


def key_ask(key: str, asks: Mapping[str, dict]) -> tuple[str, frozenset[int]] | None:
    return lead_decisions.answer_key_ref(key, asks) or ask_state.reference(key, list(asks.values()))


def merge_presentations(rows: list[dict], presented: list[dict], entries: list[dict]) -> list[dict]:
    def normalized(value: str) -> str:
        return re.sub(r"[\W_]+", "", (value or "").casefold())

    known = {item["id"]: item for item in entries if item.get("kind") == "ask" and item.get("id")}
    kept = list(rows)
    for item in presented:
        ref = key_ask(item["id"], known)
        scope = item.get("ask") or {}
        text = normalized(item["question"])
        for candidate in kept:
            first, second = map(scan_sessions.parse_time, (item["since"], candidate["since"]))
            near = bool(first and second and abs((first - second).total_seconds()) < 1)
            same_wait = candidate["state"] == "unasked" and item["id"] == candidate["id"] and near
            ask = candidate.get("ask") or {}
            same_scope = bool(scope and scope["id"] == ask.get("id")
                              and scope["question_numbers"] == ask.get("question_numbers"))
            if not (same_wait or same_scope) and (not item["row"] or item["row"] != candidate["row"]):
                continue
            candidate_numbers = frozenset(ask.get("question_numbers") or [])
            ask_matches = bool(ref and ask.get("id") == ref[0]
                               and (not ref[1] or ref[1] == candidate_numbers))
            other = normalized(candidate["question"])
            overlap = SequenceMatcher(None, text, other, autojunk=False).find_longest_match().size if near else 0
            same_subject = (len(other) >= 8 and other == text) or (
                overlap >= 12 and overlap * 5 >= min(len(text), len(other)) * 4
                and set(GITHUB_REF.findall(item["question"])) == set(GITHUB_REF.findall(candidate["question"])))
            user_wait = (item["id"].startswith("user:") and candidate["state"] == "unasked" and same_subject)
            same_ask = candidate["state"] == "unanswered" and (
                item["id"] in (candidate.get("decisions") or []) or ask_matches or same_scope or (near and same_subject))
            if same_wait or user_wait or same_ask:
                kept.remove(candidate)
                reports = item.get("waiting_reports") or []
                listed = {report["id"] for report in reports}
                item.update(ask=candidate.get("ask"), asking=candidate.get("asking", []),
                            final_at=candidate.get("final_at"), related_issues=candidate.get("related_issues", []),
                            question_at=candidate.get("question_at") or item["since"],
                            waiting_reports=reports + [report for report in candidate.get("waiting_reports") or []
                                                       if report["id"] not in listed])
                item.update({field: candidate[field] for field in ("waits_on", "next_step") if candidate.get(field)})
                if not item["row"]:
                    item.update(row=candidate["row"], name=candidate["name"])
                break
        kept.append(item)
    return kept


def unpresented_handoffs(history: list[lead_decisions.HandOff], data: dict,
                         decisions: dict[str, list[lead_decisions.Decision]], answers: Mapping[str, dict],
                         entries: list[dict], now: datetime, *, closed: Collection[str] = (),
                         failed: Collection[str] = ()) -> list[dict]:
    registered = set(data["presented"])
    questions = list(data["questions"].values())
    registered.update(key for question in questions if not question.get("withdrawn_at")
                      for key in (question.get("decision"), *(question.get("covers") or [])) if key)
    pending: dict[str, list[lead_decisions.HandOff]] = {}
    registered = {presentation_key(key) for key in registered}
    for item in history:
        if (plain := presentation_key(item.decision)) not in registered:
            pending.setdefault(plain, []).append(item)
    asks = {row["id"]: row for row in entries if row.get("kind") == "ask" and row.get("id")}
    rows = []
    for plain, items in pending.items():
        key = items[-1].decision
        decided = sorted((decision for form in key_forms(plain) for decision in decisions.get(form) or []),
                         key=lambda decision: scan_sessions.parse_time(decision.decided_at) or now)
        bound = next((item.ask_id for item in reversed(items) if item.ask_id), None)
        if lead_decisions.handoff_resolution(key, decided[-1] if decided else None, True, bound, answers, asks, questions):
            continue
        since = scan_sessions.parse_time(items[0].handed_off_at) or now
        ref = ask_state.handoff_target(key, bound, list(asks.values()), questions)
        ask = asks.get(ref[0]) if ref else None
        remaining = remaining_after_board_answer(ref, ask, closed, failed)
        if remaining == []:
            continue
        question = "\n".join(text for _, text in remaining) if remaining else (ask or {}).get("text") or key
        report = report_view(ask) if ask else None
        if report and remaining:
            report["question_numbers"] = [number for number, _ in remaining]
        rows.append({"id": key, "row": None, "name": (ask or {}).get("worktree") or key,
                     "state": "unpresented_handoff", "since": since.isoformat(), "handoff_count": len(items),
                     "question": excerpt(question), "ask": report,
                     "age_minutes": int((now - since).total_seconds() // 60),
                     "present_command": shlex.join(["hourly_state.py", "presented", "--key", key,
                                                   "--since", since.isoformat(), "--text-file", "/dev/stdin"])})
    return rows


def whole_answer(ask: dict, numbers: Iterable[int], answers: Mapping[str, dict]) -> list[dict]:
    """The distinct answer records that cover every one of NUMBERS (every question by default), or none."""
    wanted = list(numbers) or list(range(1, len(inbox_read.questions_of(ask)) + 1))
    records = inbox_read.answer_parts(ask["id"], wanted, answers)
    return list({row["id"]: row for row in records}.values()) if len(records) == (len(wanted) or 1) else []


def answer_candidate(record: dict) -> dict:
    body = record.get("note") or record.get("sent_text")
    label = f"受信箱で回答済み（{inbox_read.answer_note(record)}）"
    return {"source": record["id"], "at": scan_sessions.jst_timestamp(record.get("ts")),
            "text": f"{label}: {body}" if body else label}


def live_prompt(row: dict) -> bool:
    return bool(row.get("prompt_waiting") or row.get("codex_approvals")
                or (row.get("claude") or {}).get("pending_questions"))


def row_wait_candidates(key: str, record: dict, row: dict | None, entries: list[dict], asks: Mapping[str, dict],
                        answers: Mapping[str, dict]) -> list[dict]:
    """What may have settled a lane's own presented wait (`row:<identity>`): answers given since the wait began to
    every ask its text names, a permission prompt the lane has moved past, or a done that asks nothing, sent after the
    listing with no instruction since. A lane with an unanswered ask or a prompt on its screen has none. The last two
    need the scan's ROW."""
    name = Path(key.removeprefix("row:").rsplit("::", 1)[-1]).name
    lane = [entry for entry in entries if entry.get("worktree") == name
            and (row is None or (entry.get("repo") or "") in scan_sessions.row_repos(row))]
    if inbox_read.open_asks(lane, frozenset(answers)) or row and live_prompt(row):
        return []
    named = [ask for ident, ask in asks.items() if ident[:8] in NAMED_ID.findall(record["text"])]
    answered = [whole_answer(ask, (), answers) for ask in named]
    if not all(answered):
        return []
    began = scan_sessions.parse_time(record.get("since"))
    found = [answer_candidate(answer) for records in answered for answer in records
             if began and (at := scan_sessions.parse_time(answer.get("ts"))) and at >= began]
    listed = scan_sessions.parse_time(record["presented_at"])
    if row is None or listed is None:
        return found
    later = [(at, entry) for entry in lane if (at := scan_sessions.parse_time(entry.get("ts"))) and at > listed]
    final = scan_sessions.final_message(row)
    said_at = scan_sessions.parse_time(final["at"])
    if record["text"].startswith((scan_sessions.PERMISSION_QUESTION, scan_sessions.CODEX_PERMISSION,
                                  scan_sessions.CODEX_APPROVAL)):
        spoke = [(at, f"{entry['kind']} {str(entry.get('id'))[:8]}") for at, entry in later]
        if said_at and said_at > listed:
            spoke.append((said_at, "担当の発言"))
        if spoke:
            at, source = max(spoke)
            found.append({"source": source, "at": scan_sessions.jst_timestamp(at.isoformat()),
                          "text": "許可の画面が表示されておらず、提示の後に担当が作業を進めている"})
    instructed = scan_sessions.last_instruction_at(row)
    dones = [(at, entry) for at, entry in later
             if entry.get("kind") == "done" and not DONE_ASKS.search(str(entry.get("text") or ""))]
    if dones and instructed:
        at, done = max(dones, key=itemgetter(0))
        if instructed <= at:
            found.append({"source": f"done {str(done.get('id'))[:8]}", "at": scan_sessions.jst_timestamp(done["ts"]),
                          "text": f"提示の後に完了を報告し、その後の指示が無い: {excerpt(done.get('text'))}"})
    return found


def message_asks(row: dict) -> bool:
    """Whether the lane's latest message may ask something: Jev's reading of it, or its wording when Jev read none or
    a card holds a newer one."""
    final = scan_sessions.final_message(row)
    asks = (row.get("jev") or {}).get("asks")
    if asks is not None and final["source"] != "card":
        return asks >= scan_sessions.SETTLED_BELOW
    return bool(CHOICE.search(final["text"] or ""))


def fold_settled_rows(items: list[dict], rows: list[dict]) -> list[dict]:
    """A lane's `unasked` item joins its presented wait once that wait has resolution candidates, as `latest`, unless
    the lane asks on its screen or in its latest message, or its verdict says it waits."""
    settled = {item["id"]: item for item in items if item.get("state") == PRESENTED
               and item["id"].startswith("row:") and item.get("resolution_candidates")}
    asking = {f"row:{scan_sessions.row_identity(row)}" for row in rows
              if live_prompt(row) or message_asks(row) or (row.get("verdict") or {}).get("class") == "waiting"}
    kept = []
    for item in items:
        wait = settled.get(item["id"]) if item.get("state") == "unasked" and item["id"] not in asking else None
        if wait is None:
            kept.append(item)
            continue
        wait.update(row=item["row"], name=item["name"], latest={"since": item["since"], "question": item["question"]})
    return kept


def presented_resolutions(items: list[dict], data: dict, projects: Path, state_file: Path, entries: list[dict],
                          rows: Iterable[dict] = ()) -> None:
    presented = [item for item in items if item.get("state") == PRESENTED]
    asks = {entry["id"]: entry for entry in entries if entry.get("kind") == "ask" and entry.get("id")}
    refs_by_key = {
        key: (lead_decisions.answer_key_ref(key, asks) if key.startswith("answer:")
              else ask_state.reference(key, entries) if PREFIXED_ASK.fullmatch(f"ask:{key}") or key in asks else None)
        for item in presented if (key := item["id"])
    }
    answers = inbox_read.answer_records(inbox_read.answers_path()) if any(
        key.startswith("row:") or ref for key, ref in refs_by_key.items()) else {}
    scanned = {f"row:{scan_sessions.row_identity(row)}": row for row in rows}
    selected: dict[str, list[lead_decisions.PullRequest]] = {}
    by_repo: dict[str, set[int]] = {}
    for item in presented:
        key = item["id"]
        link = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)/(?:pull|issues)/(\d+)/?", item.get("link") or "")
        refs = lead_decisions.pull_requests(key)
        if link:
            refs.append(lead_decisions.PullRequest(link[1], int(link[2])))
        selected[key] = list(dict.fromkeys(refs))
        for ref in refs:
            by_repo.setdefault(ref.repo.casefold(), set()).add(ref.number)
    states = {repo: lead_decisions.github_pr_states(repo, sorted(numbers), include_issues=True) or {}
              for repo, numbers in by_repo.items()}
    transcripts: dict[Path, list[answer_evidence.Answer]] = {}
    lead = appointed_lead(data)
    shared = answer_evidence.shared_questions(
        {"questions": [{"question": item["text"]}]} for key, item in data["presented"].items() if key in selected)
    for item in presented:
        key = item["id"]
        refs = selected[key]
        resolved = [(ref, states[ref.repo.casefold()].get(ref.number)) for ref in refs]
        if resolved:
            item["prs"] = [{"repo": ref.repo, "number": ref.number, "type": state.type if state else None,
                            "state": state.state if state else None, "head": state.head if state else None,
                            "updatedAt": state.updated_at if state else None} for ref, state in resolved]
        candidates = [{"source": "GitHub", "pr": f"{ref.repo}#{ref.number}", "state": state.state,
                       "at": state.closed_at or state.updated_at,
                       "text": ("PR がマージ済み" if state.state == "MERGED"
                                else f"{'Issue' if state.type == 'issue' else 'PR'} がクローズ済み")}
                      for ref, state in resolved if state and state.state in CLOSED_STATES]
        if len(candidates) != len(refs):
            candidates = []
        if answers and (reference := refs_by_key[key]):
            ask_id, parts = reference
            if all(0 < number <= len(inbox_read.questions_of(asks[ask_id])) for number in parts):
                records = whole_answer(asks[ask_id], parts, answers)
                if all(record.get("how") != "triage-notify --withdraws" for record in records):
                    candidates.extend(map(answer_candidate, records))
        if key.startswith("row:"):
            candidates.extend(row_wait_candidates(key, data["presented"][key], scanned.get(key), entries, asks, answers))
        text = data["presented"][key]["text"]
        check = {"id": key, "ts": item["presented_at"], "questions": [{"question": text}]}
        local_owner = item.get("owner")
        spaces = {Path(owner) for owner in (local_owner, lead) if owner and str(owner).startswith("/")}
        for workspace in sorted(spaces):
            if workspace not in transcripts:
                try:
                    transcripts[workspace] = [answer for answer in answer_evidence.asked_user(
                        answer_evidence.transcripts_of(projects, [workspace])) if answer.answered]
                except (OSError, ValueError) as error:
                    print(f"hourly state: {workspace} の回答を確認できません: {error}", file=sys.stderr)
                    transcripts[workspace] = []
            for answer in answer_evidence.answers_to(check, transcripts[workspace], shared=shared):
                candidates.append({"source": answer.source, "workspace": str(workspace),
                                   "at": answer.at.isoformat(), "text": dict(answer.selections).get(text, answer.text)})
        if candidates:
            item["resolution_candidates"] = candidates
            item["close_command"] = shlex.join(["hourly_state.py", "--state-file", str(state_file), "presented-close",
                                                "--key", key, "--evidence-file", "evidence.txt"])


def check_line(check: dict) -> str:
    if check["kind"] == "command":
        return f"{check['command']}: " + (f"読めない（{check['unread']}）" if check["unread"]
                                         else f"exit {check['exit_code']}")
    if check["kind"] == "pr_check":
        return (f"{check['repo']}#{check['number']} {check['name']} "
                + (f"読めない（{check['unread']}）" if check["unread"] else check["state"]))
    return f"{check['name']}: " + ", ".join(
        f"{holder['repo']} " + (f"読めない（{holder['unread']}）" if holder["unread"]
                                else "有り" if holder["present"] else "無し") for holder in check["repos"])


def inbox_entries() -> list[dict]:
    """The triage inbox's entries; none while it does not exist yet."""
    inbox = inbox_read.paths()[0]
    return inbox_read.inbox_entries(inbox) if inbox.exists() else []


def question_ask(item: dict, entries: list[dict]) -> tuple[str, frozenset[int]] | None:
    """The full id of the inbox ask a recorded question came from, and the numbers of that ask's questions it puts
    (none when it puts the whole ask or they are unknown): the ask an `asked-many` "ask" line recorded, else the one
    its `ask:<lane>::<id>[:<n>[+<n>…]]` decision names."""
    if ":" in str(item.get("ask_id") or ""):
        return ask_state.reference(item["ask_id"], entries)
    found = ASK_DECISION.fullmatch(str(item.get("decision") or ""))
    wanted = item.get("ask_id") or (found[1] if found else None)
    ids = [str(entry["id"]) for entry in entries
           if wanted and entry.get("kind") == "ask" and entry.get("id") and inbox_read.names(str(entry["id"]), wanted)]
    if len(ids) != 1:
        return None
    return ids[0], frozenset(int(number) for number in found[2].split("+")) if found and found[2] else frozenset()


def active_question_records(questions: dict, entries: list[dict], *,
                            bindings: Mapping[str, ask_state.HandoffBinding] | None = None) -> dict:
    closed = backlog_closures(entries)
    if not closed:
        return questions
    if bindings is None:
        bindings = ask_state.handoff_bindings((item.decision, item.ask_id) for item in
                                              lead_decisions.handed_off(lead_decisions.HANDED_OFF_LOG.expanduser()) if item.ask_id)
    return {key: question for key, question in questions.items()
            if not any(ident in closed for ident, _ in ask_state.references(question, entries, bindings=bindings))}


def backlog_closures(entries: list[dict]) -> dict[str, str | None]:
    withdrawn = inbox_read.withdrawal_times(entries)
    reviews = {item["id"] for item in entries if item.get("id") and inbox_read.backlog_confirmation(item)}
    return {**{key.partition(":")[0]: None for key in withdrawn if key.partition(":")[0] in reviews},
            **inbox_read.superseded_backlog_asks(entries)}


def recorded_backlog_corrections(ask_id: str, number: int, entries: list[dict]) -> list[str]:
    state = read(Path(os.environ.get("TRIAGE_HOURLY_STATE") or DEFAULT_STATE).expanduser())
    bindings = ask_state.handoff_bindings((item.decision, item.ask_id) for item in
                                          lead_decisions.handed_off(lead_decisions.HANDED_OFF_LOG.expanduser()) if item.ask_id)
    return [replacement["replaced_at"] for question in state["questions"].values()
            if (changes := question.get("replaced"))
            and any(ident == ask_id and (not parts or number in parts)
                    for ident, parts in ask_state.references(question, entries, bindings=bindings))
            for replacement in changes[-1:]]


def withdrawn_by(ask: tuple[str, frozenset[int]] | None, entries: list[dict]) -> list[dict]:
    """The later asks of the lane that withdrew the ask, or one of its questions the record puts (any of them when it
    names none), with `triage-notify --withdraws`: the lane asked again, and the question shown may be the old one."""
    if ask is None:
        return []
    ask_id, numbers = ask
    return [reissue.view() for reissue in inbox_read.reissues(ask_id, entries)
            if (any(reissue.covers(number) for number in numbers) if numbers else reissue.withdrawn)]


def worktree() -> Path:
    value = os.environ.get("ORCA_WORKTREE_ID") or os.environ.get("ORCA_WORKTREE_PATH")
    return Path(value.split("::", 1)[-1]).expanduser().absolute() if value else Path.cwd()


def appointed_lead(state: dict) -> Path | None:
    if role := triage_roles.load_roles().get("lead"):
        return role.workspace
    lead = state.get("lead") or {}
    return Path(lead["worktree"]) if lead.get("worktree") else None


def hourly_workspace(orca: str, workspace: str) -> bool:
    """Whether the hourly triage automation runs in the workspace. Outside an Orca tab it is not, and Orca is not
    asked."""
    if not os.environ.get("ORCA_PANE_KEY"):
        return False
    here = os.path.realpath(workspace)
    return any(hourly_runtime.workspace_path(automation.get("workspaceId")) == here
               for automation in hourly_runtime.hourly_automations(orca))


def headline(question: str) -> str:
    first = next((line.strip() for line in question.splitlines() if line.strip()), "")
    return first[:HEADLINE] + ("…" if len(first) > HEADLINE else "")


def workspace_comment(data: dict, workspace: str) -> str:
    """「要判断: 」 and the headline of each question asked in the workspace still open, in the order recorded, then
    the line of its last run; either is left out when there is none, so with neither the comment is empty."""
    active = active_question_records(data["questions"], inbox_entries())
    asked = [headline(item["question"]) for item in active.values()
             if item.get("asked_in") == workspace and item["answer"] is None and not item.get("withdrawn_at")]
    lines = [f"{DECISION_MARKER}: " + "／".join(asked)] if asked else []
    run = data["comments"].get(workspace, {}).get("run")
    return "\n".join([*lines, *([run] if run else [])])


def write_comment(orca: str, workspace: str, text: str) -> str | None:
    """Set the workspace's Orca comment (an empty text clears it); None once Orca took it, else why it did not."""
    try:
        hourly_runtime.orca_result(orca, "worktree", "set", "--worktree", f"path:{workspace}", "--comment", text)
    except READ_ERRORS as error:
        said = " ".join(str(getattr(error, "stderr", "") or "").split())
        return f"作業場 {workspace} の Orca のコメントを書けなかった: {error}{f'（{said[:200]}）' if said else ''}"
    return None


def session_record() -> Path:
    """This Claude Code session's record, which names the session and when it started."""
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
    return config / "sessions" / f"{os.environ.get('CLAUDE_PID', '')}.json"


def run_line(result: str) -> tuple[str, str | None]:
    """「HH:MM の定時: RESULT」 at the local session start time, with any normalization or fallback notice."""
    text, removed = re.subn(r"^(?:[0-9]{2}:[0-9]{2} の(?:定時|回) *[:：] *)+", "", " ".join(result.split()))
    if not text:
        raise ValueError("--result is empty")
    notices = ["--result の定時の接頭辞を除きました。"] if removed else []
    if current := role_run():
        if isinstance(started_at := current.get("startedAt"), (int, float)):
            return f"{datetime.fromtimestamp(started_at / 1000):%H:%M} の定時: {text}", "\n".join(notices) or None
    record = session_record()
    try:
        started = datetime.fromtimestamp(json.loads(record.read_text(encoding="utf-8"))["startedAt"] / 1000)
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        started = datetime.now()
        notices.append(f"回の開始時刻を {record} から取得できないため、現在時刻を使用しました: {error!r}")
    return f"{started:%H:%M} の定時: {text}", "\n".join(notices) or None


def role_run() -> dict | None:
    role = triage_roles.role_for("hourly", worktree())
    if role is None or not os.environ.get("ORCA_PANE_KEY"):
        return None
    orca = os.environ.get("ORCA_CLI_COMMAND", "orca")
    try:
        provider = triage_providers.provider_for_role("hourly", role, orca)
        if provider is None or provider.agent_id == "claude":
            return None
        return hourly_runtime.own_run(orca)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return None


def row_question(row: dict, final: dict) -> str:
    # The question --row shows, then what a scan saved before marker_question existed leaves.
    if question := scan_sessions.row_question(row).strip():
        return question
    question = str((row.get("verdict") or {}).get("question") or "").strip()
    if question:
        return str(question)
    comment = re.search(r"要判断[:：]\s*(.+)", row.get("comment") or "", re.DOTALL)
    if comment:
        return comment.group(1).strip()
    return final["text"] or next((message for card in reversed(row.get("done_cards") or [])
                                  if (message := scan_sessions.screen_message(
                                      {"tail": card.get("screen_tail") or []}))), "")


# The worktrees of adoption-triage's consolidation sessions; their questions are proposals put to the board.
CONSOLIDATE_PREFIX = "adoption-consolidate-"


def blocked_by_user(row: dict) -> bool:
    verdict = row.get("verdict") or {}
    return verdict.get("class") == "blocked" and bool(verdict.get("needs_user")) and bool(re.search(
        r"三浦|miura", str(verdict.get("waits_on") or row.get("waits_on") or ""), re.IGNORECASE))


def row_prs(rows: list[dict]) -> dict[str, dict]:
    wanted = [(scan_sessions.row_identity(row), scan_sessions.github_of(row),
               (row.get("pr") or row.get("linked_pr") or {}).get("number"))
              for row in rows]
    repos = {repo: list(dict.fromkeys(number for _, slug, number in wanted if slug == repo and number))
             for _, repo, _ in wanted if repo}
    states = {repo: lead_decisions.github_pr_states(repo, numbers) for repo, numbers in repos.items() if numbers}
    return {identity: {"state": found.state, "head": found.head, "updatedAt": found.updated_at}
            for identity, repo, number in wanted if (found := (states.get(repo) or {}).get(number))}


def related_issues(ask: dict) -> list[str]:
    """The 「関わる issue」 the ask's structured questions name, once each."""
    return list(dict.fromkeys(issue for question in inbox_read.questions_of(ask) if isinstance(question, dict)
                              if (issue := str(question.get("issue") or "").strip())))


def with_issue_states(items: list[dict]) -> None:
    """Replace each item's `related_issues` with their states, read in one GraphQL query per repository, and set
    `related_issues_closed` when every one is closed or merged. A reference that is not on GitHub has no state."""
    refs = {ref: GITHUB_REF.fullmatch(ref) for item in items for ref in item.get("related_issues") or []}
    numbers: dict[str, set[int]] = {}
    for found in filter(None, refs.values()):
        numbers.setdefault(found.group(1), set()).add(int(found.group(2)))
    states = {repo: lead_decisions.github_pr_states(repo, sorted(wanted), include_issues=True) or {}
              for repo, wanted in numbers.items()}
    for item in items:
        shown = []
        for ref in item.get("related_issues") or []:
            found = (states[match.group(1)].get(int(match.group(2))) if (match := refs[ref]) else None)
            shown.append({"ref": ref, "state": found.state if found else None,
                          "updatedAt": found.updated_at if found else None})
        item["related_issues"] = shown
        item["related_issues_closed"] = bool(shown) and all(ref["state"] in CLOSED_STATES for ref in shown)


def covering_answers(question: dict, decisions: dict[str, lead_decisions.Decision],
                     bindings: Mapping[str, ask_state.HandoffBinding] | None = None) -> list[lead_decisions.Decision]:
    asked_at = question.get("asked_at")
    return [decisions[key] for key in question.get("covers") or [] if key in decisions
            and ask_state.same_bound_ask(question, (bindings or {}).get(key), key)
            and asked_at and ask_state.answer_follows_question(decisions[key], asked_at)]


def current_decisions(
    state: dict, log: Path, handoffs: Path, *, reports: list[dict] | None = None,
    scoped_refs: Mapping[str, list[tuple[str, frozenset[int]]]] | None = None,
    decisions: dict[str, lead_decisions.Decision] | None = None,
) -> tuple[dict[str, lead_decisions.Decision], dict[str, ask_state.HandoffBinding],
           dict[str, list[lead_decisions.Decision]]]:
    if decisions is None:
        decisions = lead_decisions.latest(lead_decisions.records(log.expanduser()))
    history = list(lead_decisions.handed_off(handoffs.expanduser()))
    bindings = ask_state.handoff_bindings((item.decision, item.ask_id) for item in history if item.ask_id)
    handoff_keys = {item.decision for item in history}
    decisions = {key: value for key, value in decisions.items() if key not in handoff_keys or not value.from_ask}
    if not state["questions"]:
        return decisions, bindings, {}
    inbox = reports if reports is not None else inbox_entries()
    asks = {item["id"]: item for item in inbox if item.get("id") and item.get("kind") == "ask"}
    entries = list(asks.values())
    answers = lead_decisions.ask_answers(inbox_read.answers_path())
    resolved = {}
    for identifier, item in state["questions"].items():
        if item.get("answer") is not None or item.get("withdrawn_at"):
            continue
        manual = covering_answers(item, decisions, bindings)
        refs = (scoped_refs or {}).get(identifier)
        if refs is None:
            refs = ask_state.references(item, entries, bindings=bindings)
        if not refs:
            if manual and len(manual) == len(item.get("covers") or []):
                resolved[identifier] = manual
            continue
        covered_keys = {answer.decision for answer in manual}
        targets = {key: ask_state.handoff_target(key, bindings[key].ask_id if key in bindings else None,
                                                entries, (item,))
                   for key in (item["decision"], *(item.get("covers") or []))
                   if ask_state.same_bound_ask(item, bindings.get(key), key)}
        if any(key not in covered_keys and not targets.get(key) for key in item.get("covers") or []):
            continue
        handed_parts = [f"{ask_id}:{number}" if number else ask_id
                        for key, target in targets.items() if key in handoff_keys and target
                        for ask_id, numbers in (target,) for number in numbers or (0,)]
        manual_refs = [target for key in covered_keys if (target := targets.get(key))]
        evidence = []
        if manual_refs:
            refs = list(dict.fromkeys(
                (ask_id, frozenset({number}) if number else frozenset())
                for ask_id, numbers in refs
                for number in sorted(numbers) or range(1, len(inbox_read.questions_of(asks[ask_id])) + 1) or (0,)))
        for ref in refs:
            if any(ask_state.includes(manual_ref, ref) for manual_ref in manual_refs):
                continue
            proof = lead_decisions.ask_answer_for_handoff(ref, answers, asks)
            issued = scan_sessions.parse_time(asks[ref[0]].get("ts"))
            parts = proof.get("answers", [proof]) if proof else []
            parts = [part for part in parts
                     if (at := scan_sessions.parse_time(part.get("ts"))) and (not issued or at >= issued)
                     and (part.get("how") != "triage-notify --withdraws"
                          or ask_state.covered(ref, handed_parts, entries)
                          or ":" in part["id"] and part["id"] in handed_parts)]
            if not proof or len(parts) != len(proof.get("answers", [proof])):
                break
            evidence.extend(lead_decisions.Decision(part["id"], item["decision"], part.get("note") or "回答済み",
                                                    part["ts"], from_ask=True, sender=part.get("sender"))
                            for part in parts)
        else:
            resolved[identifier] = [*manual, *evidence]
    return decisions, bindings, resolved


def stale_asks(rows: list[dict], entries: list[dict], open_ids: frozenset[str],
               answers: list[answer_evidence.Answer], now: datetime, *, state: dict,
               handed: list[lead_decisions.HandOff],
               failed: Iterable[inbox_read.UndeliveredAnswer] = (),
               bindings: dict[str, ask_state.HandoffBinding] | None = None,
               claimed: dict[str, inbox_read.Claim] | None = None,
               decided: dict[str, list[lead_decisions.Decision]] | None = None,
               rejected: list[dict] | None = None,
               proposals: Mapping[str, scan_sessions.LedgerProposal] | None = None) -> list[dict]:
    """Waiting rows, rows blocked on the user, and rows an unanswered handoff key names, longest waiting first.
    The lane's asks that count are
    those still open and those it sent in its last turn:
    - `unanswered`: one of them has no answer that proves it answered (answer_evidence.py), whether it is open
      or was marked answered; the oldest is `ask`;
    - `stopped_after_answer`: they are answered, one after the lane's last message, and the lane has not spoken
      since; `answer` is the newest such answer, `since` the first;
    - `settled`: none of the above, and a lead decision key naming the row (`ask:<name>::…`) has a record after
      the lane's last message; `evidence` holds each such key's newest record that decides something, past a
      later one that only says it was passed on (lead_decisions.substance);
    - `unasked`: they were answered before the lane's last message, or it has none, so open-asks does not show
      its question; `choices_in_info` lists choices it sent as info since its last turn began;
    - `rejected`: an AskUserQuestion of `rejected` (answer_evidence.rejected_questions), closed without an
      answer, with its `questions`, `since` (asked) and `closed_at`; `name` is the worktree that asked it.
    `candidates` holds the newest answers that name only the lane or its PR numbers, for the lead to check: the
    lead may ask the user a waiting row's question itself. `reissued` lists the later asks of the lane that withdrew
    the item's ask, or the recorded question's (withdrawn_by): the question to put or relay may be the old one. An unanswered item's `ask.claimed` names the tab that
    claimed it with `inbox_read.py claim` and is asking the user now: `claimed` holds, by ask id, the claim on each
    open ask itself or on every one of its open questions (inbox_read.ask_claim).
    A row whose question is only its Orca comment's summary carries `question_sources`, the lane's ask and info
    reports naming its question label (scan_sessions.question_sources).
    A consolidation lane's row (`adoption-consolidate-*`) is left out once `proposals` (the adoption ledger) has
    every proposal its final message, waits_on or next_step names decided, unless it still asks a question of its
    own (a screen question, an unanswered ask); while one is not, its item carries
    `undecided_proposals` (their 8-character IDs) and `undecided_count`.
    """
    found: list[tuple[datetime, dict[str, Any]]] = []
    failed_refs = []
    for delivery in failed:
        refs = ",".join(delivery.asks)
        at = scan_sessions.parse_time(delivery.received_at) or now
        item = {"id": f"board-answer:{refs}", "state": "undelivered_board_answer", "row": None,
                "name": delivery.lane, "since": at.isoformat(), "question": f"ask {refs}",
                "ask": None, "answer": None, "resend_command": delivery.resend()}
        if item["resend_command"] is None:
            item["resend_guidance"] = delivery.resend_guidance()
        found.append((at, item))
        failed_refs.extend(delivery.asks)
    failed_asks = {ref.partition(":")[0] for ref in failed_refs}
    entries = [item for item in entries if not inbox_read.is_handoff(item)]
    shared = answer_evidence.shared_questions(entries)
    latest_decisions = {key: items[-1] for key, items in (decided or {}).items() if items}
    suppressions = no_handoff_decisions(latest_decisions)
    ask_entries = {item["id"]: item for item in entries if item.get("kind") == "ask" and item.get("id")}
    known_asks = list(ask_entries.values())
    withdrawn = inbox_read.withdrawal_times(entries)
    closed_backlog = inbox_read.superseded_backlog_asks(entries).keys() | {
        key for key in withdrawn if inbox_read.backlog_confirmation(ask_entries.get(key, {}))}
    retained_questions = {key: [number for number in range(1, len(questions) + 1) if f"{key}:{number}" not in withdrawn]
                          for key, ask in ask_entries.items() if (questions := inbox_read.questions_of(ask))}
    answered_ids = [answer.ask_id for answer in answers if answer.source in inbox_read.SUBSTANTIVE_ANSWERS
                    and answer.ask_id and (ask := ask_entries.get(answer.ask_id.partition(":")[0]))
                    and (asked_at := inbox_read.asked_at(ask)) and answer.at >= asked_at]
    closed_ids = [*answered_ids, *withdrawn, *closed_backlog]
    direct: dict[str, list[tuple[tuple[str, frozenset[int]], lead_decisions.Decision]]] = {}
    for key, decision in latest_decisions.items():
        if ((ref := lead_decisions.answer_key_ref(key, ask_entries))
                and (at := scan_sessions.parse_time(decision.decided_at))
                and (opened := inbox_read.asked_at(ask_entries[ref[0]])) and at >= opened):
            direct.setdefault(ref[0], []).append((ref, decision))
    direct_ids = [f"{ask_id}:{number}" if number else ask_id for ask_id, proofs in direct.items()
                  for (_, numbers), _ in proofs for number in numbers or (0,)]
    all_answered = [*closed_ids, *direct_ids]
    hidden = [*all_answered, *failed_refs]
    hidden_handoffs = [*closed_ids, *failed_refs]
    questions = state.get("questions", {}).values()
    handoff_refs = {item.decision: ask_state.handoff_target(item.decision, item.ask_id, known_asks, questions)
                    for item in handed}
    bound_asks = bindings if bindings is not None else ask_state.handoff_bindings(
        (item.decision, item.ask_id) for item in handed if item.ask_id)
    handoff_fallbacks = {item.decision: None if item.ask_id else answer_evidence.key_ask_id(item.decision)
                         for item in handed}
    if hidden_handoffs:
        def cover_resolved(cover: str, item: dict) -> bool:
            if cover in handoff_refs:
                ref = handoff_refs[cover]
                return (not ask_state.same_bound_ask(item, bound_asks.get(cover), cover)
                        or bool(ref and ask_state.covered(ref, hidden_handoffs, known_asks)))
            if ask_state.reference(cover, known_asks):
                return True
            bound = ask_state.registered_ask_id(item, cover)
            ref = ask_state.handoff_ref(bound, cover, known_asks, [item]) if bound else None
            return bool(ref and ask_state.covered(ref, hidden_handoffs, known_asks))

        handed = [item for item in handed if not ((ref := handoff_refs[item.decision])
                                                  and ask_state.covered(ref, hidden_handoffs, known_asks))]
        pending = {key: item for key, item in state.get("questions", {}).items()
                   if not (refs := ask_state.references(item, known_asks, bindings=bound_asks))
                   or not all(ask_state.covered(ref, hidden_handoffs, known_asks) for ref in refs)
                   or any(not cover_resolved(cover, item)
                          and cover not in {answer.decision for answer in covering_answers(item, latest_decisions)}
                          for cover in item.get("covers") or [])}
        state = {**state, "questions": pending}
    for row in rows:
        identity = scan_sessions.row_identity(row)
        own_handle = os.environ.get("ORCA_TERMINAL_HANDLE")
        if not row.get("environment") and (Path(row["path"]).resolve() == worktree().resolve()
                or own_handle and any(term.get("handle") == own_handle for term in row.get("terminals") or [])):
            continue
        final = scan_sessions.final_message(row)
        if state.get("left", {}).get(identity, {}).get("final_message") == final["text"].strip():
            continue
        said_at = scan_sessions.parse_time(final["at"])
        began = (scan_sessions.parse_time((row.get("claude") or {}).get("last_user_at"))
                 if final["source"] == "claude" else None) or said_at
        name = Path(row["path"]).name
        for job in row.get("lost_schedules") or []:
            since = said_at or scan_sessions.parse_time(row.get("scanned_at")) or now
            found.append((since, {"row": identity, "name": scan_sessions.row_name(row),
                                   "state": "lost_schedule", "since": since.isoformat(),
                                   "question": f"予約が消えた: {job['cron']} {job['prompt'][:100]}",
                                   "schedule": job, "ask": None, "answer": None}))
        undecided: list[str] = []
        settled = False
        if proposals and name.startswith(CONSOLIDATE_PREFIX):
            verdict = row.get("verdict") or {}
            named = scan_sessions.named_proposals("\n".join(str(value or "") for value in (
                verdict.get("waits_on"), verdict.get("next_step"), final["text"])), proposals)
            undecided = [proposal[:8] for proposal in named if not proposals[proposal].settles(name)]
            settled = bool(named) and not undecided
        lane = [(at, item) for item in entries if item.get("worktree") == name
                and (item.get("repo") or "") in scan_sessions.row_repos(row)
                and (at := scan_sessions.parse_time(item.get("ts"))) is not None]
        keys = {item["id"]: [handoff.decision for handoff in handed
                            if (key := (handoff_refs[handoff.decision] or (handoff_fallbacks[handoff.decision], ()))[0])
                            and answer_evidence.names_ask_id(key, str(item["id"]))]
                for _, item in lane if item.get("kind") == "ask" and item.get("id")}
        shared_pending = [dict(id=key, **item) for key, item in state.get("questions", {}).items()
                          if item.get("row") == identity and item.get("answer") is None and not item.get("withdrawn_at")
                          and not (item.get("covers") and
                                   len(covering_answers(item, latest_decisions)) == len(item["covers"]))]
        in_progress = (row.get("verdict") or {}).get("class") == "in_progress"
        progress_question = in_progress and bool(row.get("prompt_waiting") or
                                                  (row.get("claude") or {}).get("pending_questions"))
        next_step = str((row.get("verdict") or {}).get("next_step") or "")
        unanswered_comment = (in_progress and not row.get("agents") and not row.get("terminals")
                              and bool(row.get("comment")) and bool(re.search(
                                  r"コメント.{0,100}(?:問い|質問).{0,160}(?:答え|回答)", next_step)))
        counted = [(at, item, answer_evidence.answers_to(item, answers, retained_questions.get(item["id"]), shared))
                   for at, item in lane
                   if item.get("kind") == "ask" and item.get("id") and item["id"] not in closed_backlog
                   and retained_questions.get(item["id"]) != []
                   and (item["id"] in open_ids or keys.get(item["id"]) or began is not None and at >= began)]
        # The ledger settles only the proposals the lane waited on, not a question it is asking now.
        if settled and not (row.get("prompt_waiting") or (row.get("claude") or {}).get("pending_questions")
                            or shared_pending or any(not proof or keys.get(item["id"]) for _, item, proof in counted)):
            continue
        verdict = row.get("verdict") or {}
        received = [{**report_view(item), "worktree": item.get("worktree"), "repo": item.get("repo")}
                    for item in entries if item.get("kind") in ("info", "done")
                    and said_at is not None and (at := scan_sessions.parse_time(item.get("ts"))) is not None
                    and at > said_at and waiting_sender(str(verdict.get("waits_on") or ""), item)]
        if (((row.get("verdict") or {}).get("class") or row.get("class")) != "waiting"
                and not blocked_by_user(row) and not any(keys.values()) and not shared_pending
                and not received
                and not (in_progress and (progress_question or counted or unanswered_comment))):
            continue
        comment = row.get("comment") or ""
        question = row_question(row, final)
        view = {"row": identity, "name": scan_sessions.row_name(row),
                "question": excerpt(question), "merge_question": scan_sessions.asks_merge(question, comment),
                "review": scan_sessions.review_result(row, scan_sessions.github_of(row)),
                "final_at": scan_sessions.jst_timestamp(final["at"]),
                "ask": None, "answer": None, "candidates": [], "choices_in_info": []}
        view.update(waits_on=verdict.get("waits_on"), next_step=verdict.get("next_step"))
        view["waiting_reports"] = received
        if sources := scan_sessions.question_sources(row, entries):
            view["question_sources"] = sources
        view["asking"] = ask_state.asking(state, latest_decisions, bound_asks, row=identity)
        if undecided:
            view.update(undecided_proposals=undecided, undecided_count=len(undecided))
        if blocked_by_user(row):
            proven = [answer for _, _, proof in counted for answer in proof]
            if proven:
                view["answer"] = answer_view(max(proven, key=lambda answer: answer.at))
        remaining_asks = []
        for at, ask, proof in counted:
            answers_for_ask = direct.get(ask["id"], [])
            parts = retained_questions.get(ask["id"])
            if ask["id"] in failed_asks and ask_state.covered((ask["id"], frozenset(parts or [])), hidden, known_asks):
                continue
            if not answers_for_ask or not ask_state.covered((ask["id"], frozenset(parts or [])), all_answered, known_asks):
                remaining_asks.append((at, ask, proof))
                continue
            decisions = [decision for _, decision in answers_for_ask]
            newest = max(decisions, key=lambda decision: scan_sessions.parse_time(decision.decided_at) or now)
            found.append((scan_sessions.parse_time(newest.decided_at) or now, {
                **view, "state": "settled", "since": newest.decided_at,
                "question": excerpt("\n".join(answer_evidence.questions_of(ask)) or ask.get("text")) or view["question"],
                "ask": report_view(ask), "evidence": [decision.view() for decision in decisions]}))
        if counted and not remaining_asks and not (shared_pending or progress_question or unanswered_comment):
            continue
        counted = remaining_asks
        unanswered = [(at, item) for at, item, proof in counted if not proof or keys.get(item["id"])]
        decision = suppressions.get(identity)
        prompt_at = (row.get("prompt_waiting") or {}).get("asked_at")
        question_at = prompt_question_at(row)
        hide_older = decision is not None and no_handoff_applies(decision, row)
        newer_prompt = decision is not None and hide_older and not no_handoff_applies(decision, row, question_at)
        newer_registered = ([item for item in shared_pending if not no_handoff_applies(decision, row, item.get("asked_at"))]
                            if decision and hide_older else [])
        if unanswered:
            oldest = min(unanswered, key=itemgetter(0))
            first_new = (next((item for item in sorted(unanswered, key=itemgetter(0))
                               if not no_handoff_applies(decision, row, item[1].get("ts"))), None)
                         if decision and hide_older else None)
            for asked_at, ask in unanswered:
                if (asked_at, ask) not in (oldest, first_new) and not keys.get(ask["id"]):
                    continue
                remaining = [(number, question) for number, question in enumerate(answer_evidence.questions_of(ask), 1)
                             if not ask_state.covered((ask["id"], frozenset((number,))), hidden, known_asks)]
                asked = "\n".join(question for _, question in remaining) or ask.get("text")
                found.append((asked_at, {
                    **view, "state": "unanswered", "since": ask.get("ts"),
                    "question": excerpt(asked) or view["question"],
                    "merge_question": scan_sessions.asks_merge(asked or question, comment),
                    "decisions": keys.get(ask["id"], []), "related_issues": related_issues(ask),
                    "reissued": withdrawn_by((ask["id"], frozenset()), entries),
                    "ask": {**report_view(ask), "marked": ask["id"] not in open_ids,
                            "question_numbers": [number for number, _ in remaining],
                            "claimed": (claim.view() if (claim := (claimed or {}).get(ask["id"])) else None)},
                    "candidates": [answer_view(answer) for answer in answer_evidence.related_to(ask, answers)[-3:]]}))
            if first_new is not None or not (newer_registered or newer_prompt):
                continue
        if shared_pending or progress_question:
            current = newer_registered or ([] if newer_prompt else shared_pending)
            item = min(current, key=lambda item: item.get("asked_at") or "", default={})
            since_text = item.get("asked_at") or prompt_at or final["at"]
            since = scan_sessions.parse_time(since_text) or now
            found.append((since, {**view, "state": "unanswered", "since": since_text or since.isoformat(),
                                   "question_at": item.get("asked_at") or question_at or final["at"],
                                   "id": item.get("id"), "question": excerpt(item.get("question")) or view["question"],
                                   "reissued": withdrawn_by(question_ask(item, entries), entries) if item else []}))
            continue
        later = [(answer, item) for _, item, proof in counted for answer in proof
                 if said_at is None or answer.at > said_at]
        if later:
            first = min(answer.at for answer, _ in later)
            answer, ask = max(later, key=lambda pair: pair[0].at)
            if any(at > answer.at and item.get("kind") in ("done", "info") for at, item in lane):
                continue
            asked = "\n".join(answer_evidence.questions_of(ask)) or ask.get("text")
            found.append((first, {**view, "state": "stopped_after_answer", "since": first.isoformat(),
                                  "question": excerpt(asked) or view["question"],
                                  "merge_question": scan_sessions.asks_merge(asked or question, comment),
                                  "related_issues": related_issues(ask),
                                  "reissued": withdrawn_by((ask["id"], frozenset()), entries),
                                  "ask": {**report_view(ask), "marked": ask["id"] not in open_ids},
                                  "answer": answer_view(answer)}))
            continue
        # A question on the lane's screen or pending in its transcript asks now, after every record: montly-report
        # asked a new one on 2026-11-06.
        keyed = [lead_decisions.substance(items) for key, items in (decided or {}).items()
                 if not scan_sessions.prompt_question(row.get("prompt_waiting") or {})
                 and not (row.get("claude") or {}).get("pending_questions")
                 and key.startswith(f"ask:{view['name']}::") and any(
                     said_at is None or (at := scan_sessions.parse_time(item.decided_at)) is not None and at > said_at
                     for item in items)]
        if keyed:
            newest = max(keyed, key=lambda item: scan_sessions.parse_time(item.decided_at) or now)
            found.append((scan_sessions.parse_time(newest.decided_at) or now, {
                **view, "state": "settled", "since": newest.decided_at,
                "evidence": [{"decision": item.decision, "decided_at": item.decided_at, "answer": item.answer}
                             for item in keyed]}))
            continue
        if unanswered_comment:
            since = said_at or scan_sessions.parse_time(row.get("scanned_at")) or now
            found.append((since, {**view, "state": "unanswered_user_comment", "since": since.isoformat(),
                                  "question": excerpt(next_step)}))
            continue
        since = scan_sessions.parse_time(prompt_at) or said_at or scan_sessions.parse_time(row.get("scanned_at")) or now
        asked_directly = answer_evidence.related_to(
            {"worktree": name, "ts": final["at"], "text": f"{view['question']}\n{final['text']}"},
            answers) if said_at else []
        choices = [report_view(item) for at, item in lane if item.get("kind") == "info" and began and at >= began
                   and CHOICE.search(str(item.get("text") or ""))]
        found.append((since, {**view, "state": "unasked", "since": prompt_at or final["at"] or since.isoformat(),
                              "question_at": question_at or final["at"],
                              "candidates": [answer_view(answer) for answer in asked_directly[-3:]],
                              "choices_in_info": choices}))
    listed = {key for _, item in found for key in item.get("decisions", [])}
    registered = [question for question in questions if not question.get("withdrawn_at")]
    for item in handed:
        key, target = item.decision, item.ask_id
        ref = handoff_refs[key]
        if key in listed:
            continue
        if target and not any(key in (question.get("decision"), *(question.get("covers") or []))
                              for question in registered):
            continue
        if not target and not any(ask_state.registered_ask_id(question, key) for question in registered):
            continue
        ask = ask_entries.get(ref[0] if ref else (target or "").partition(":")[0])
        if ref and ref[0] in failed_asks and ask_state.covered(ref, hidden, known_asks):
            continue
        remaining = [(number, question) for number, question in enumerate(answer_evidence.questions_of(ask or {}), 1)
                     if ref and (not ref[1] or number in ref[1])
                     and not ask_state.covered((ref[0], frozenset((number,))), hidden_handoffs, known_asks)]
        since = scan_sessions.parse_time(item.handed_off_at) or now
        found.append((since, {"row": None, "name": (ask or {}).get("worktree") or target or key,
                              "state": "unanswered", "since": item.handed_off_at, "decisions": [key],
                              "question": excerpt("\n".join(question for _, question in remaining) or (ask or {}).get("text") or key),
                              "ask": {**report_view(ask), "question_numbers": [number for number, _ in remaining]} if ask else None,
                              "asking": ask_state.for_key(state, key, known_asks, bound_asks),
                              "answer": None}))
    for item in rejected or []:
        asked = "\n".join(str(question.get("question") or "") for question in item["questions"]
                          if isinstance(question, dict))
        found.append((scan_sessions.parse_time(item["asked_at"]) or now, {
            "row": None, "name": item["worktree"], "state": "rejected", "id": item["id"], "since": item["asked_at"],
            "closed_at": item["closed_at"], "question": excerpt(asked), "questions": item["questions"],
            "ask": None, "answer": None}))
    found.sort(key=itemgetter(0))
    return [{**item, "id": stale_id(item), "age_minutes": int((now - at).total_seconds() // 60),
             **({"answer_age_minutes": int((now - (scan_sessions.parse_time(item["answer"]["at"]) or now)).total_seconds() // 60)}
                if item["answer"] else {})} for at, item in found]


def stale_id(item: dict) -> str:
    return (item.get("id") or (item.get("ask") or {}).get("id") or item.get("decision")
            or next(iter(item.get("decisions") or []), None)
            or next((proof["decision"] for proof in item.get("evidence", []) if proof.get("decision")), None)
            or f"row:{item['row']}")


def no_handoff_decisions(decisions: Mapping[str, lead_decisions.Decision]) -> dict[str, lead_decisions.Decision]:
    prefix = lead_decisions.NO_HANDOFF_PREFIX
    return {key.removeprefix(prefix): value for key, value in decisions.items()
            if key.startswith(prefix) and value.value is not False}


def prompt_question_at(row: dict) -> str | None:
    return ((row.get("prompt_waiting") or {}).get("asked_at")
            or (row.get("claude") or {}).get("pending_question_at"))


def no_handoff_applies(decision: lead_decisions.Decision, row: dict, *question_times: str | None) -> bool:
    decided = scan_sessions.parse_time(decision.decided_at)
    final = scan_sessions.final_message(row)
    spoke = scan_sessions.parse_time(final["at"])
    waiting = row.get("prompt_waiting") or (row.get("claude") or {}).get("pending_questions")
    return (decided is not None and not (final["text"] and spoke is None)
            and not (waiting and scan_sessions.parse_time(prompt_question_at(row)) is None)
            and (spoke is None or spoke <= decided)
            and not any((at := scan_sessions.parse_time(value)) and at > decided for value in question_times))


def live_handoff_row(identity: str, orca: str, projects: Path) -> dict | None:
    environment, sep, path = identity.partition("::")
    args = scan_sessions.parse_args(["--orca", orca, "--claude-projects", str(projects)])
    try:
        return scan_sessions.read_live_row(args, path if sep else identity, environment if sep else None)
    except READ_ERRORS as error:
        print(f"引き継がない決定を確認できません（{identity}）: {error}", file=sys.stderr)
        return None


def handoff_owner(item: dict) -> str | None:
    key = stale_id(item)
    return item.get("row") or item.get("owner") or (key.removeprefix("row:") if key.startswith("row:") else None)


def exclude_handoffs(items: list[dict], rows: list[dict], decisions: Mapping[str, lead_decisions.Decision],
                     entries: list[dict], *, resolve_aliases: bool = True) -> tuple[list[dict], list[dict]]:
    active = {identity: (decision, row) for row in rows
              if (decision := decisions.get(identity := scan_sessions.row_identity(row)))
              and no_handoff_applies(decision, row)}
    if not active:
        return items, []
    kept, excluded = [], []
    asks = {item["id"]: item for item in entries if item.get("kind") == "ask" and item.get("id")}
    for item in items:
        owner = handoff_owner(item)
        key = stale_id(item)
        if not owner and resolve_aliases:
            keys = (key, *(item.get("decisions") or []))
            scope = next((name.partition(":")[2].rpartition("::")[0] for name in keys
                          if name.startswith(("next:", "ask:")) and "::" in name), None)
            ask = asks.get((item.get("ask") or {}).get("id") or item.get("ask_id"))
            if ask is None and (ref := key_ask(key, asks)):
                ask = asks.get(ref[0])
            if ask:
                matches = [row for row in rows if (ask.get("host") or not row.get("environment"))
                           and scan_sessions.ask_targets(ask, row, set(), set())]
            else:
                matches = scan_sessions.matching_rows(same_environment_rows(rows, scope), scope) if scope else []
            owner = scan_sessions.row_identity(matches[0]) if len(matches) == 1 else None
        if (isinstance(owner, str) and item["state"] in HANDOFF_QUESTIONS and not key.startswith("user:")
                and (target := active.get(owner))
                and no_handoff_applies(*target, item.get("question_at", item["since"]))):
            decision, _ = target
            excluded.append({"id": key, "row": owner, "name": Path(owner.split("::", 1)[-1]).name, "state": NO_HANDOFF,
                             "since": item["since"], "decided_at": decision.decided_at, "answer": decision.answer})
        else:
            kept.append(item)
    return kept, excluded


def no_handoff_count(count: int) -> str:
    return f"引き継がない {count} 件"


def waiting_list(rows: list[dict], destination: Path) -> str:
    groups: dict[str, list[dict]] = {"未提示": [], PRESENTED: [], UNDELIVERED_BOARD_ANSWER: [], SETTLED_CANDIDATES: [],
                                   "担当の未回答": [], "回答後の停滞": [], "予約の復旧確認": []}
    for row in rows:
        state = row.get("state")
        if state == "undelivered_board_answer":
            groups[UNDELIVERED_BOARD_ANSWER].append(row)
        elif state in ("stopped_after_answer", "回答済み・作業場なし"):
            groups["回答後の停滞"].append(row)
        elif state == "lost_schedule":
            groups["予約の復旧確認"].append(row)
        elif state == "unanswered_user_comment":
            groups["担当の未回答"].append(row)
        elif state == PRESENTED and row.get("resolution_candidates"):
            groups[SETTLED_CANDIDATES].append(row)
        elif state in ("unasked", "unanswered", "unpresented_handoff", "user_wait", "rejected", PRESENTED):
            shown = state in (PRESENTED, "rejected") or row.get("asking")
            groups[PRESENTED if shown else "未提示"].append(row)
    lines = ["# 確認待ち（日本時間）"]
    for label, items in groups.items():
        items.sort(key=lambda row: scan_sessions.parse_time(row.get("since")) or datetime.max.replace(tzinfo=JST))
        for index, row in enumerate(items):
            if index % 5 == 0:
                lines.extend(["", f"## {label}（{index + 1}〜{min(index + 5, len(items))} 件目）", ""])
            at = scan_sessions.parse_time(row.get("since"))
            stamp = f"{at.astimezone(JST):%Y-%m-%d %H:%M}" if at else "時刻不明"
            if row.get("age_minutes") is not None:
                stamp += f"（{row['age_minutes']} 分経過）"
            label_text = excerpt(row.get("question") or (row.get("ask") or {}).get("text") or stale_id(row))
            details = [row.get("name"), row.get("link"), excerpt(row.get("next_step"))]
            tail = "".join(f" / {part}" for part in details if part and part != "-")
            lines.append(f"{index + 1}. {stamp}　{label_text}{tail}")
            if label == UNDELIVERED_BOARD_ANSWER:
                command = row["resend_command"]
                lines.append(f"   - `{command}`" if command else f"   - {row['resend_guidance']}")
            if label == SETTLED_CANDIDATES:
                lines.extend(f"   - 根拠: {scan_sessions.jst_timestamp(proof.get('at')) or '時刻不明'} {proof['source']} {excerpt(proof['text'])}"
                             for proof in row["resolution_candidates"])
                if row.get("latest"):
                    lines.append(f"   - 担当の最新の発言: {excerpt(row['latest']['question'])}")
                lines.append(f"   - 閉じるコマンド: `{row['close_command']}`")
    counts = "、".join([*(f"{label} {len(items)} 件" for label, items in groups.items()),
                       no_handoff_count(sum(row.get("state") == NO_HANDOFF for row in rows))])
    lines.insert(1, f"\n{counts}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return f"{counts} | {destination}"


def waiting_sender(waits_on: str, report: dict) -> bool:
    """Match the named worker as a token, keeping repo-qualified names from matching another repo."""
    name = str(report.get("worktree") or "")
    if not name:
        return False
    repo = str(report.get("repo") or "")
    names = [f"{repo}/{name}"] if repo else []
    return any(re.search(r"(?<![A-Za-z0-9_/.-])" + re.escape(value) + r"(?![A-Za-z0-9_/.-])", waits_on)
               for value in [*names, name])


def presentation_key(key: str) -> str:
    """An inbox ask's id is one key, with or without the `ask:` an hourly tab may put before it."""
    return key.removeprefix("ask:") if PREFIXED_ASK.fullmatch(key) else key


def key_forms(key: str) -> frozenset[str]:
    plain = presentation_key(key)
    return frozenset((plain, f"ask:{plain}")) if PREFIXED_ASK.fullmatch(f"ask:{plain}") else frozenset((key,))


def merged_presentations(presented: dict[str, dict]) -> dict[str, dict]:
    merged = {key: item for key, item in presented.items() if presentation_key(key) == key}
    for key, item in presented.items():
        plain = presentation_key(key)
        if plain == key:
            continue
        kept = merged.get(plain)
        if kept is None or (kept["closed_at"] is not None and item["closed_at"] is None):
            merged[plain] = item
        elif item["closed_at"] is None:
            first = min(kept, item, key=lambda listed: datetime.fromisoformat(listed["presented_at"]))
            merged[plain] = {**kept, "since": first["since"], "presented_at": first["presented_at"]}
    return merged


def read(path: Path) -> dict:
    document = read_document(path)
    if document is None:
        return {"version": 1, "left": {}, "questions": {}, "handoffs": {}, "requests": {}, "user_waits": {},
                "presented": {}, "comments": {}}
    data = json.loads(document)
    if not isinstance(data, dict) or data.get("version") != 1 or any(
            not isinstance(data.get(key), dict) for key in ("left", "questions", "handoffs")) or any(
                not isinstance(data.get(key, {}), dict) for key in ("requests", "user_waits", "presented", "comments")):
        raise ValueError(f"invalid hourly state: {path}")
    data.setdefault("requests", {})
    data.setdefault("user_waits", {})
    data["presented"] = merged_presentations(data.get("presented", {}))
    # By workspace whose Orca comment this script writes: {"run": the line of its last run, or None}.
    data.setdefault("comments", {})
    return data


def save(path: Path, data: dict) -> None:
    document = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    for retry_after in (0.1, 0.25, None):
        try:
            save_document(path, document)
            return
        except CommitmentWriteError as error:
            cause = error.__cause__
            while cause is not None and not isinstance(cause, sqlite3.Error):
                cause = cause.__cause__
            code = getattr(cause, "sqlite_errorcode", 0)
            if retry_after is None or code & 255 not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            time.sleep(retry_after)


def save_document(path: Path, document: str) -> None:
    with writing(path, document=document) as write_file:
        if not write_file:
            return
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", delete=False) as output:
            temp = Path(output.name)
            try:
                output.write(document)
                output.flush()
                os.fsync(output.fileno())
            except BaseException:
                temp.unlink(missing_ok=True)
                raise
        temp.replace(path)


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def recorded_at(value: str | None) -> str:
    if value is None:
        return stamp()
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp needs a timezone offset")
    return parsed.isoformat()


def identifier(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:16]


def file_text(path: str | Path) -> str:
    value = Path(path).read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError(f"empty text file: {path}")
    return value


def owner_name(value: str) -> str:
    owner = value.strip()
    environment, separator, path = owner.partition("::")
    if not owner or not Path(path if separator else owner).is_absolute() or (separator and not environment):
        raise ValueError("owner must be a scan row identity: PATH or ENVIRONMENT::PATH")
    return owner


SAVED_READ = re.compile(r"\d{8}T\d{6}Z-.+")


SAVED_SCAN_DEFAULT = "; default: the scan.json of this pane's latest hourly_read.py run under --reads-dir"
DEFAULT_READS = Path("~/.cache/orca-session-triage/reads")


def saved_scan(reads: Path) -> str | None:
    """The scan.json of this pane's latest hourly_read.py run, which handoff.py send also reads for its offset."""
    pane = os.environ.get("ORCA_PANE_KEY")
    if not pane:
        return None
    runs = [path for path in reads.expanduser().glob("*") if SAVED_READ.fullmatch(path.name)]
    for directory in sorted(runs, key=lambda path: path.name, reverse=True):
        scan = directory / "scan.json"
        if directory.is_symlink() or not scan.is_file():
            continue
        try:
            marker = json.loads((directory / "inbox.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(marker, dict) and marker.get("pane") == pane:
            return str(scan)
    return None


def same_environment_rows(rows: list[dict], value: str) -> list[dict]:
    environment, separator, _ = value.partition("::")
    return [row for row in rows if row.get("environment") == (environment if separator else None)]


def selected_worktree(value: str, rows: list[dict] | None, option: str) -> str:
    wanted = value.strip()
    if rows is None:
        path = wanted.split("::", 1)[-1]
        if option != "--row" and not Path(path).is_absolute():
            raise ValueError(f"{option} {wanted}: a worktree name or repo/name needs --from SCAN_JSON "
                             "(this pane has no saved hourly read with scan.json); or pass the row path")
        return wanted if option == "--row" else owner_name(wanted)
    path = wanted.split("::", 1)[-1]
    if Path(path).is_absolute():
        if option == "--row" and not scan_sessions.matching_rows(rows, wanted):
            return owner_name(wanted)
        rows = same_environment_rows(rows, wanted)
    return owner_name(scan_sessions.row_identity(scan_sessions.select_row(rows, wanted, option)))


def repository_names(owner: str) -> frozenset[str]:
    """The names of the repositories gh lists for an organization or user; none, named on stderr, when gh cannot."""
    listed, why = gh_json(["repo", "list", owner, "--limit", str(ISSUE_LIMIT), "--json", "name"])
    if why is None and isinstance(listed, list):
        return frozenset(str(item["name"]) for item in listed if isinstance(item, dict) and item.get("name"))
    print(f"hourly state: the repositories of {owner} were not listed, so a question's name#N stays unread: "
          f"{why or 'gh repo list printed no list'}", file=sys.stderr)
    return frozenset()


# A word of letters written before ` #N` (or ` PR #N`): a repository, or prose such as "merge #10".
SPACED_WORD = re.compile(r"(?<![\w.-])([A-Za-z]+)(?: PR)? #\d")


def prose_words(text: str, names: frozenset[str]) -> frozenset[str]:
    """The words written before ` #N` that no repository of `names` (the organization's, as gh listed them) has as
    a hyphen-separated part of its name: prose, so the `#N` is bare. With no names listed, none: `cvm #12` is read
    as no repository, never as the row's own."""
    return frozenset(word for word in map(str.lower, SPACED_WORD.findall(text)) if names and not any(
        f"-{word}-" in f"-{name.lower()}-" for name in names))


def question_references(questions: dict[str, dict]) -> dict[str, list[dict]]:
    """Each question's issues and PRs, read once per repository, by the rule scan_sessions.waited_items reads a
    verdict's waits_on with: `owner/name#N` and GitHub URLs as written, `name#N` as the repository of the row's
    organization so named (or the only one whose name ends in `-name`), and a bare `#N` in the repository named before
    it, else the row's checkout's origin; so does a `#N` after an ordinary word (prose_words). A repository it
    cannot tell leaves `repo` None and no state: a name no repository of the organization has (infra-aws#526 was
    read as the row's own #526 until 2026-11-11), or a bare `#N` of a row on another Mac, whose path here may hold
    another repository. The organization's names are listed once,
    only for a question naming a repository other than the row's own."""
    wanted: dict[str, list[tuple[str | None, int]]] = {}
    origins: dict[str, str | None] = {}
    listed: dict[str, frozenset[str]] = {}
    for key, item in questions.items():
        text, row = item["question"], item["row"]
        if not scan_sessions.WAITED_ITEM.search(text):
            continue
        if row not in origins:
            origins[row] = scan_sessions.origin_slug(row) if "::" not in row else None
        owner, _, own = (origins[row] or "").partition("/")
        if owner and not scan_sessions.short_repo_names(text) <= {own.lower()} and owner not in listed:
            listed[owner] = repository_names(owner)
        known = {f"{owner}/{name}" for name in {own, *listed.get(owner, ())}}
        prose = prose_words(text, listed.get(owner, frozenset()))
        refs = [(repo or None, number)
                for repo, number in scan_sessions.waited_items(text, origins[row] or "", known, prose)]
        if refs:
            wanted[key] = refs
    repos: dict[str, set[int]] = {}
    for refs in wanted.values():
        for repo, number in refs:
            if repo:
                repos.setdefault(repo, set()).add(number)
    states = {repo: lead_decisions.github_pr_states(repo, sorted(numbers), include_issues=True)
              for repo, numbers in repos.items()}
    return {key: [{"repo": repo, "number": number, "type": found.type if found else None,
                   "state": found.state if found else None, "head": found.head if found else None,
                   "updatedAt": found.updated_at if found else None}
                  for repo, number in refs for found in [(states.get(repo) or {}).get(number) if repo else None]]
            for key, refs in wanted.items()}


LINKED_PRS = ("closedByPullRequestsReferences(first: {n}, includeClosedPrs: true) "
              "{{ pageInfo {{ hasNextPage }} nodes {{ ...Linked }} }} "
              "timelineItems(itemTypes: [CROSS_REFERENCED_EVENT], last: 50) "
              "{{ pageInfo {{ hasPreviousPage }} nodes {{ "
              "... on CrossReferencedEvent {{ source {{ ... on PullRequest {{ ...Linked }} }} }} }} }}")
LINKED = "fragment Linked on PullRequest { number title url mergedAt repository { nameWithOwner } }"
OPEN_PRS = ("fragment Linked on PullRequest { url state isDraft updatedAt headRefName "
            "headRepository { nameWithOwner } }")


def issue_open_prs(repo: str, numbers: list[int]) -> dict[str, list[dict]]:
    owner, name = repo.split("/", 1)
    references = {}
    for start in range(0, len(numbers), scan_sessions.GRAPHQL_CHUNK):
        part = numbers[start:start + scan_sessions.GRAPHQL_CHUNK]
        fields = " ".join(f"i{number}: issue(number: {number}) {{ url state "
                          + LINKED_PRS.format(n=scan_sessions.GRAPHQL_CHUNK) + " }" for number in part)
        query = f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {fields} }} }} {OPEN_PRS}"
        document = scan_sessions.graphql_repository(repo, query)
        if document is None:
            raise ValueError(f"Could not read linked PRs in {repo}")
        for number in part:
            issue = document.get(f"i{number}") or {}
            if issue.get("state") != "OPEN" or not issue.get("url"):
                continue
            closing = issue.get("closedByPullRequestsReferences") or {}
            timeline = issue.get("timelineItems") or {}
            mentioned = ((event or {}).get("source") for event in timeline.get("nodes") or [])
            open_prs = [pr for pr in [*(closing.get("nodes") or []), *mentioned]
                        if isinstance(pr, dict) and pr.get("state") == "OPEN" and pr.get("url")]
            incomplete = closing.get("pageInfo", {}).get("hasNextPage") or timeline.get("pageInfo", {}).get("hasPreviousPage")
            if open_prs or not incomplete:
                references[issue["url"]] = open_prs
    return references


def merged_prs(repo: str, numbers: list[int]) -> dict[int, list[dict]]:
    """By issue, the merged PRs that close it or name it (Refs, Closes, a mention in any repository), newest merge
    first, read in one GraphQL query per scan_sessions.GRAPHQL_CHUNK issues; an issue gh cannot read has none."""
    owner, _, name = repo.partition("/")
    found: dict[int, dict[str, dict]] = {}
    for start in range(0, len(numbers), scan_sessions.GRAPHQL_CHUNK):
        chunk = numbers[start:start + scan_sessions.GRAPHQL_CHUNK]
        fields = " ".join(f"issue_{number}: issue(number: {number}) {{ "
                          + LINKED_PRS.format(n=scan_sessions.GRAPHQL_CHUNK) + " }" for number in chunk)
        repository = scan_sessions.graphql_repository(
            repo, f"query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {fields} }} }} {LINKED}")
        for number in chunk:
            issue = (repository or {}).get(f"issue_{number}") or {}
            nodes = [*((issue.get("closedByPullRequestsReferences") or {}).get("nodes") or []),
                     *((event or {}).get("source") for event in (issue.get("timelineItems") or {}).get("nodes") or [])]
            for pr in nodes:
                if isinstance(pr, dict) and pr.get("mergedAt") and isinstance(pr.get("number"), int):
                    ref = f"{(pr.get('repository') or {}).get('nameWithOwner') or repo}#{pr['number']}"
                    found.setdefault(number, {})[ref] = {"pr": ref, "title": excerpt(pr.get("title")),
                                                         "url": pr.get("url"), "merged_at": pr["mergedAt"]}
    return {number: sorted(prs.values(), key=lambda pr: pr["merged_at"], reverse=True)
            for number, prs in found.items()}


@dataclass(frozen=True)
class Asking:
    """A question about to be put to the user, and the decision it settles."""
    row: str
    decision: str
    final_message: str
    question: str
    asked_at: str
    covers: tuple[str, ...] = ()
    ask: str | None = None  # the full inbox ask id, optionally followed by :<question number>
    based_at: str | None = None  # when what the question rests on was said: that ask's time
    session: str | None = None  # the session that put it; None for this one (CLAUDE_CODE_SESSION_ID)
    header: str | None = None

    @property
    def key(self) -> str:
        return identifier(self.row, self.decision)


@dataclass(frozen=True)
class Answering:
    """The user's answer to a recorded question, named by its id or by the decision it was asked under."""
    answer: str
    id: str | None = None
    decision: str | None = None
    answered_at: str | None = None
    replace_reason: str | None = None


def current_question(data: dict, asking: Asking) -> str | None:
    return next((key for key, item in reversed(list(data["questions"].items()))
                 if asking.row in (item["row"], item.get("row_alias")) and item["decision"] == asking.decision
                 and not item.get("withdrawn_at")), None)


def reuse_question_rows(data: dict, askings: list[Asking], rows: list[dict]) -> None:
    for asking in askings:
        if current_question(data, asking) is not None:
            continue
        for item in reversed(list(data["questions"].values())):
            if item["decision"] != asking.decision or item.get("withdrawn_at"):
                continue
            old = item["row"]
            scoped = same_environment_rows(rows, old)
            matches = scan_sessions.matching_rows(scoped, old)
            if len(matches) == 1 and scan_sessions.row_identity(matches[0]) == asking.row:
                item["row"] = asking.row
                item["row_alias"] = old
                break


def new_references(data: dict, askings: list[Asking]) -> dict[str, list[dict]]:
    """By key, the issues and PRs each question not yet recorded names (question_references)."""
    return question_references({asking.key: {"row": asking.row, "question": asking.question}
                                for asking in askings if current_question(data, asking) is None})


def record_question(data: dict, asking: Asking, references: dict[str, list[dict]], *,
                    open_asks: frozenset[str] = frozenset()) -> dict:
    """Record the question unless every reference is CLOSED and there is no open inbox ask or existing call."""
    refs = references.get(asking.key) or []
    existing = current_question(data, asking)
    closed = bool(refs) and all(ref.get("state") == "CLOSED" for ref in refs)
    backed = asking.ask in open_asks
    if existing is None and asking.session is None and closed and not backed:
        return {"state": "settled", "recorded": False, "row": asking.row, "question": asking.question,
                "evidence": refs}
    new = existing is None
    key = existing or (asking.key if asking.key not in data["questions"] else uuid.uuid4().hex[:16])
    data["questions"].setdefault(key, {"row": asking.row, "decision": asking.decision,
                                              "final_message": asking.final_message,
                                              "question": asking.question, "asked_at": asking.asked_at,
                                              "header": asking.header,
                                              "owner_pane": os.environ.get("ORCA_PANE_KEY"),
                                              "session": asking.session or os.environ.get("CLAUDE_CODE_SESSION_ID"),
                                              "ask_id": asking.ask,
                                              "asked_in": str(worktree()), "covers": list(dict.fromkeys(asking.covers)),
                                              "answer": None})
    return {"id": key, **data["questions"][key], "asking": ask_state.asking(data, None, {}, row=data["questions"][key]["row"]),
            **({"closed_references": refs} if new and backed and closed else {}),
            **({"merged_after_basis": merged} if new and (merged := merged_after(asking, refs)) else {})}


def merged_after(asking: Asking, refs: list[dict]) -> list[dict]:
    """For each issue the question names, its newest merged PRs (merged_prs) merged after what the question rests on
    (the ask's time), or after nothing when that time is not known: on 2026-11-11 a question rested on an issue
    comment that a PR merged the same day had made untrue."""
    issues = [ref for ref in refs if ref.get("type") == "issue" and ref.get("repo")]
    by_repo = {repo: merged_prs(repo, sorted({ref["number"] for ref in issues if ref["repo"] == repo}))
               for repo in dict.fromkeys(ref["repo"] for ref in issues)}
    basis = scan_sessions.parse_time(asking.based_at)
    found = []
    for ref in issues:
        prs = [pr for pr in by_repo[ref["repo"]].get(ref["number"], [])
               if basis is None or (at := scan_sessions.parse_time(pr["merged_at"])) is not None and at > basis]
        if prs:
            found.append({"issue": f"{ref['repo']}#{ref['number']}", "since": asking.based_at,
                          "prs": prs[:MERGED_SHOWN]})
    return found


def asked_under(data: dict, decision: str) -> str:
    """The id of the one open question asked under `decision`, else of the only question ever asked under it."""
    named = {key: item for key, item in data["questions"].items()
             if item["decision"] == decision and not item.get("withdrawn_at")}
    waiting = [key for key, item in named.items() if item["answer"] is None]
    found = waiting or list(named)
    if not found:
        command = shlex.join([sys.executable, str(Path(lead_decisions.__file__).resolve()), "record",
                              "--decision", decision, "--answer-file", "/dev/stdin"])
        raise ValueError(f"no question was asked under decision {decision}。指揮の回答を記録する場合は次のコマンドを実行し、"
                         f"回答を入力して Ctrl-D で確定してください。\n{command}")
    if len(found) > 1:
        raise ValueError(f"decision {decision} names {len(found)} {'open ' if waiting else ''}questions; "
                         "give the id of one: "
                         + ", ".join(f"{key} ({named[key]['row']})" for key in found))
    return found[0]


def stamped_answer(answer: str, answered_at: str) -> str:
    """The answer with {answered_at} as its recorded time in JST. A text without it may not give a time of day
    ANSWER_CLOCK_SLACK minutes or more from that time: on 2026-11-10 an answer of 13:03 was recorded as 「12:1x」.
    Beside {answered_at}, other times (the hourly tab's, a time the user names) are left as written."""
    at = datetime.fromisoformat(answered_at).astimezone(JST)
    if ANSWERED_AT in answer:
        return answer.replace(ANSWERED_AT, f"{at:%H:%M}")
    minute = at.hour * 60 + at.minute
    off = []
    for found in CLOCK.finditer(answer):
        if HOURLY_TAB_CLOCK.match(answer, found.end()):
            continue
        start = int(found[1]) * 60 + int(found[2]) * 10
        minutes = range(start, start + 10) if found[3] == "x" else (start + int(found[3]),)
        gap = min(min(abs(given - minute), 1440 - abs(given - minute)) for given in minutes)
        if gap >= ANSWER_CLOCK_SLACK:
            off.append(f"{found[0]} is {gap} minutes from answered_at {at:%H:%M} JST")
    if off:
        raise ValueError("; ".join(off) + f"; write {ANSWERED_AT} where the answer's time goes")
    return answer


def record_answer(data: dict, answering: Answering, *, skip_recorded: bool = False, prechecked: bool = False,
                  delivered_after_post: frozenset[str] = frozenset(), entries: list[dict] | None = None) -> dict:
    key = answering.id if answering.id is not None else asked_under(data, str(answering.decision))
    if key not in data["questions"]:
        presented_key = presentation_key(key)
        if presented_key in data["presented"]:
            raise ValueError("use " + shlex.join(["presented-close", "--key", presented_key,
                                                 "--evidence-file", "evidence.txt"]))
        raise ValueError(f"unknown question id: {key}")
    question = data["questions"][key]
    if question.get("withdrawn_at"):
        return {"id": key, **question, "state": "withdrawn", "recorded": False}
    if skip_recorded and question["answer"] is not None and not answering.replace_reason:
        return {"id": key, **question, "state": "already_recorded", "recorded": False}
    if not answering.replace_reason and not (skip_recorded and question.get("replaced")):
        entries = inbox_entries() if entries is None else entries
        closed = backlog_closures(entries)
        bindings = ask_state.handoff_bindings((item.decision, item.ask_id) for item in
                                              lead_decisions.handed_off(lead_decisions.HANDED_OFF_LOG.expanduser()) if item.ask_id)
        for ident, _ in ask_state.references(question, entries, bindings=bindings):
            if ident in delivered_after_post:
                continue
            if replacement := closed.get(ident):
                raise ValueError(f"確認 {ident} は更新されています。新しい確認 {replacement} を参照してください。")
            if ident in closed:
                raise ValueError(f"確認 {ident} は受付を終了しています。")
    # A recorded answer keeps its time, so recording the same text again changes nothing.
    when = (question["answered_at"] if question["answer"] is not None and not answering.replace_reason
            else recorded_at(answering.answered_at))
    answer = answering.answer if prechecked else stamped_answer(answering.answer, when)
    earlier = {name: question.get(name) for name in ("answer", "answered_at", "answered_in")}
    if answering.replace_reason:
        # A checked reading replaces the answer; the one it replaces stays beside it with the reason.
        question.setdefault("replaced", []).append(
            {**earlier, "reason": answering.replace_reason, "replaced_at": stamp()})
        question["answer"] = None
    if question["answer"] is not None and question["answer"] != answer:
        raise ValueError("answer already recorded: " + json.dumps(earlier, ensure_ascii=False))
    if question["answer"] is None:
        question.update(answer=answer, answered_at=when,
                        answered_in=os.environ.get("ORCA_TERMINAL_HANDLE") or str(worktree()),
                        answered_by=inbox_read.answer_sender())
    elif not prechecked and not question.get("answered_by"):
        question["answered_by"] = inbox_read.answer_sender()
    return {"id": key, **question}


ASKED_KEYS = frozenset(("ask", "row", "final_message", "decision", "question", "asked_at", "covers", "session", "header"))
ANSWERED_KEYS = frozenset(("id", "decision", "answer", "answered_at", "replace_reason"))


def line_text(item: dict, key: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be non-empty text")
    return value.strip()


def line_object(raw: str, keys: frozenset[str], either: tuple[str, str] | None = None) -> dict:
    """A JSON Lines line as an object with only `keys` and exactly one of `either`."""
    try:
        item = json.loads(raw)
    except ValueError as error:
        raise ValueError(f"not JSON: {error}") from error
    if not isinstance(item, dict):
        raise ValueError("not a JSON object")
    if unknown := sorted(set(item) - keys):
        raise ValueError("unknown keys: " + ", ".join(unknown))
    if either and (either[0] in item) == (either[1] in item):
        raise ValueError(f"give either {either[0]} or {either[1]}")
    return item


class Inbox:
    """The inbox asks and the saved scan's rows, read once, that an `asked-many` line names by ask id."""

    def __init__(self, scan: str | None) -> None:
        self.scan = scan

    @cached_property
    def asks(self) -> list[dict]:
        return [item for item in inbox_entries()
                if item.get("kind") == "ask" and item.get("id")]

    def check_claims(self, questions: list[Asking], state_file: Path, orca: str) -> frozenset[str]:
        if not questions:
            return frozenset()
        entries = inbox_entries()
        groups = [ask_state.references(
            {"decision": question.decision, "ask_id": question.ask, "covers": question.covers}, entries)
            for question in questions]
        refs = [ref for group in groups for ref in group]
        if not refs:
            return frozenset()
        open_keys = inbox_read.open_claim_keys(inbox_read.open_asks(
            entries, inbox_read.answered_ids(inbox_read.answers_path()) | set(inbox_read.withdrawal_times(entries))))
        wanted = {f"{ask_id}:{number}" if number else ask_id for ask_id, numbers in refs for number in numbers or (0,)}
        ids = wanted & open_keys
        if ids:
            by = str(worktree())
            claims = inbox_read.read_claims(inbox_read.claims_path())
            inbox_read.check_claim_lead(ids, entries, by, state_file=state_file, orca=orca,
                                        claims=claims, open_keys=open_keys, mixed_call=not all(groups) or ids != wanted)
            taken = inbox_read.claim_conflicts(claims, ids, by, open_keys, pane=inbox_read.claimant_pane())
            if taken:
                raise ValueError("。".join(f"ask {claim.id} は {inbox_read.claim_label(claim)}" for claim in taken)
                                 + "。重ねて伺わないでください")
        return open_keys

    @cached_property
    def rows(self) -> list[dict]:
        if self.scan is None:
            raise ValueError("--from SCAN_JSON is needed to find the row of an ask")
        return scan_sessions.saved_rows(self.scan)

    def lane(self, ask_id: str) -> tuple[str, str, dict]:
        """The scan row of the worktree that sent the ask, found by its tab (which tells two Macs' same path apart),
        else by its repository, the ask's text (the lane's final message), and the ask.
        A numbered reference is range-checked like send --ask and retained in the returned id."""
        resolved = inbox_read.checked_answer_ids(ask_id, self.asks)
        if len(resolved) != 1:
            raise ValueError(f"ask must name one inbox ask or question: {ask_id}")
        bound = resolved[0]
        ask = next(item for item in self.asks if item["id"] == bound.partition(":")[0])
        named = [row for row in self.rows if Path(row["path"]).name == ask.get("worktree")]
        lanes = [row for row in named if ask.get("handle") and any(
            term.get("handle") == ask["handle"] for term in row.get("terminals") or [])] or [
            row for row in named if (ask.get("repo") or "") in scan_sessions.row_repos(row)]
        if len(lanes) != 1:
            raise ValueError(f"ask {ask_id} from {ask.get('worktree')} matches {len(lanes)} scan rows; give row: "
                             + (", ".join(scan_sessions.row_identity(row) for row in lanes) or "(none)"))
        return scan_sessions.row_identity(lanes[0]), line_text(ask, "text"), {**ask, "id": bound}


def asking_line(raw: str, inbox: Inbox) -> Asking:
    item = line_object(raw, ASKED_KEYS, ("ask", "row"))
    if "ask" in item and "final_message" in item:
        raise ValueError("an ask gives the final message; leave final_message out")
    row, message, ask = (inbox.lane(line_text(item, "ask")) if "ask" in item
                         else (line_text(item, "row"), line_text(item, "final_message"), {}))
    if "row" in item and inbox.scan is not None:
        row = selected_worktree(row, inbox.rows, "--row")
    covers = item.get("covers", [])
    if not isinstance(covers, list) or not all(isinstance(key, str) and key.strip() for key in covers):
        raise ValueError("covers must be a list of lead decision keys")
    when = item.get("asked_at")
    if when is not None and not isinstance(when, str):
        raise ValueError("asked_at must be an ISO 8601 time with its timezone offset")
    return Asking(row=row, decision=line_text(item, "decision"), final_message=message,
                  question=line_text(item, "question"), asked_at=recorded_at(when),
                  covers=tuple(key.strip() for key in covers), ask=ask.get("id"), based_at=ask.get("ts"),
                  header=line_text(item, "header") if "header" in item else None,
                  session=line_text(item, "session") if "session" in item else None)


def answering_line(raw: str) -> Answering:
    item = line_object(raw, ANSWERED_KEYS, ("id", "decision"))
    when = item.get("answered_at")
    if when is not None and not isinstance(when, str):
        raise ValueError("answered_at must be an ISO 8601 time with its timezone offset")
    if when is not None:
        recorded_at(when)
    key = "id" if "id" in item else "decision"
    return Answering(answer=line_text(item, "answer"), answered_at=when,
                     replace_reason=line_text(item, "replace_reason") if "replace_reason" in item else None,
                     **{key: line_text(item, key)})


def checked_lines[T](text: str, parse: Callable[[str], T]) -> list[tuple[int, T | str]]:
    """Each non-blank line, numbered from 1, as what `parse` makes of it or the reason it cannot."""
    checked: list[tuple[int, T | str]] = []
    for number, raw in enumerate(text.split("\n"), start=1):
        if not raw.strip():
            continue
        try:
            checked.append((number, parse(raw)))
        except (OSError, ValueError, KeyError, TypeError) as error:
            checked.append((number, str(error)))
    return checked


def record_lines[T](lines: list[tuple[int, T | str]], record: Callable[[T], dict]) -> list[dict]:
    """Record every line, or raise naming each line that is wrong so the caller writes nothing."""
    results, wrong = [], []
    for number, line in lines:
        if isinstance(line, str):
            wrong.append((number, line))
            continue
        try:
            results.append(record(line))
        except ValueError as error:
            wrong.append((number, str(error)))
    if wrong or not results:
        raise ValueError("nothing was recorded" + ("".join(f"\nline {number}: {reason}" for number, reason in wrong)
                                                   or ": no lines were given"))
    return results


LAST_MESSAGE = "last_message"


def since_basis(key: str, since: str, rows: list[dict] | None) -> str | None:
    if not key.startswith("row:") or rows is None:
        return None
    row = next((row for row in rows if scan_sessions.row_identity(row) == key.removeprefix("row:")), None)
    if row is None:
        return None
    said = scan_sessions.parse_time((row.get("prompt_waiting") or {}).get("asked_at")
                                    or scan_sessions.final_message(row)["at"])
    return LAST_MESSAGE if said is not None and said == scan_sessions.parse_time(since) else None


@dataclass(frozen=True)
class Presentation:
    key: str
    text: str | None
    since: str
    link: str | None
    owner: str | None
    since_basis: str | None = None

    @classmethod
    def parse(cls, raw: str, rows: list[dict] | None) -> Presentation:
        item = line_object(raw, frozenset(("key", "text", "since", "link", "owner")))
        owner = line_text(item, "owner") if item.get("owner") is not None else None
        key = presentation_key(
            lead_decisions.checked_key(line_text(item, "key"), "key", "キーごとに JSON Lines の行を分けてください"))
        since = recorded_at(line_text(item, "since"))
        return cls(key, line_text(item, "text") if "text" in item else None, since,
                   line_text(item, "link") if item.get("link") is not None else None,
                   selected_worktree(owner, rows, "--owner") if owner is not None else None,
                   since_basis(key, since, rows))


@dataclass(frozen=True)
class PresentedAsks:
    asks: Mapping[str, dict]
    entries: list[dict]
    bindings: Mapping[str, ask_state.HandoffBinding]
    answered: Mapping[str, datetime]

    @classmethod
    def read(cls, data: dict) -> PresentedAsks:
        entries = [entry for entry in inbox_entries() if entry.get("kind") == "ask" and entry.get("id")]
        history = lead_decisions.handed_off(lead_decisions.HANDED_OFF_LOG.expanduser())
        bindings = ask_state.handoff_bindings((presentation_key(item.decision), item.ask_id)
                                              for item in history if item.ask_id)
        answered = presented_answer_times(data, entries, inbox_read.answers_path(), bound_asks(history))
        return cls({entry["id"]: entry for entry in entries}, entries, bindings, answered)

    def of(self, key: str, questions: list[dict]) -> str | None:
        bound = self.bindings.get(presentation_key(key))
        return ask_label(lead_decisions.answer_key_ref(key, self.asks) or ask_state.handoff_target(
            key, bound.ask_id if bound else None, self.entries, questions))

    def question(self, key: str, questions: list[dict]) -> str:
        ask_id, _, numbers = (self.of(key, questions) or "").partition(":")
        if ask_id not in self.asks:
            raise ValueError(f"{key} は受信箱の伺いではないため、本文を --text-file（JSON Lines では text）で指定してください")
        ask = self.asks[ask_id]
        asked = inbox_read.questions_of(ask)
        wanted = [int(number) for number in numbers.split("+") if number] or range(1, len(asked) + 1)
        named = [str(asked[number - 1].get("question") or "") for number in wanted if 0 < number <= len(asked)]
        return "\n".join(filter(None, named)) or str(ask.get("text") or "")

    def presented(self, key: str, record: dict) -> str | None:
        return record.get("ask_ref") or ask_label(
            lead_decisions.answer_key_ref(key, self.asks) or ask_state.reference(key, self.entries))


def ask_label(ref: tuple[str, frozenset[int]] | None) -> str | None:
    if ref is None:
        return None
    ask_id, numbers = ref
    return ask_id + (":" + "+".join(map(str, sorted(numbers))) if numbers else "")


def record_presentation(data: dict, item: Presentation,
                        decisions: Mapping[str, lead_decisions.Decision], asks: PresentedAsks) -> dict:
    ask = asks.of(item.key, list(data["questions"].values()))
    if ask:
        for key, presented in data["presented"].items():
            if key == item.key or asks.presented(key, presented) != ask:
                continue
            answered_at, listed = asks.answered.get(key), scan_sessions.parse_time(presented["presented_at"])
            if answered_at and listed and answered_at >= listed:
                raise ValueError(f"ask {ask} は回答済みです（{answered_at.astimezone(JST):%Y-%m-%d %H:%M}、{key}）。"
                                 "提示として記録しません")
            if presented_state(data, key, presented, decisions) != "settled":
                raise ValueError(f"ask {ask} は {key} で提示済みです（since {presented['since']}）。"
                                 "この鍵で記録してください")
    earlier = data["presented"].get(item.key)
    kept = earlier if earlier and presented_state(data, item.key, earlier, decisions) != "settled" else None
    same_since = bool(kept) and scan_sessions.parse_time(kept["since"]) == scan_sessions.parse_time(item.since)
    replaced = None
    if kept and not same_since and item.since_basis == LAST_MESSAGE and kept.get("since_basis") == LAST_MESSAGE:
        if datetime.fromisoformat(item.since) < datetime.fromisoformat(kept["since"]):
            raise ValueError(f"{item.key} は since {kept['since']} の待ちとして提示済みです。今回の since {item.since} は"
                             "それより古いため記録しません。最新の走査の結果（--from）と since を指定してください")
        replaced = {**{field: kept.get(field) for field in ("text", "link", "owner", "since", "presented_at", "ask_ref")},
                    "closed_at": stamp(),
                    "closure_evidence": f"担当の新しい発言（since {kept['since']} → {item.since}）"}
        kept = None
    text = item.text if item.text is not None else asks.question(item.key, list(data["questions"].values()))
    record = {"text": text, "link": item.link, "owner": item.owner,
              "since": kept["since"] if kept else item.since,
              "presented_at": kept["presented_at"] if kept else stamp(), "closed_at": None, "closure_evidence": None}
    basis = kept.get("since_basis") if kept and not same_since else item.since_basis or (kept or {}).get("since_basis")
    if basis:
        record["since_basis"] = basis
    if ask_ref := ask or (kept or {}).get("ask_ref"):
        record["ask_ref"] = ask_ref
    if replaced := replaced or (kept or {}).get("replaced"):
        record["replaced"] = replaced
    data["presented"][item.key] = record
    return {"id": item.key, **record}


def unpaired(questions: list[hourly_runs.Question],
             records: list[dict]) -> tuple[list[hourly_runs.Question], set[int]]:
    """The questions left once each record is paired, most shared words first, with a question not yet paired, and
    the indexes of the records paired."""
    words = [set(answer_evidence.QUESTION_WORD.findall(question.question)) for question in questions]
    pairs = sorted(((len(words[asked] & set(answer_evidence.QUESTION_WORD.findall(record["question"]))), asked, kept)
                    for asked in range(len(questions)) for kept, record in enumerate(records)), reverse=True)
    paired: set[int] = set()
    used: set[int] = set()
    for _, asked, kept in pairs:
        if asked not in paired and kept not in used:
            paired.add(asked)
            used.add(kept)
    return [question for index, question in enumerate(questions) if index not in paired], used


def paired_calls(records: list[dict], path: Path) -> Iterator[
        tuple[list[hourly_runs.Question], list[dict], list[hourly_runs.Question]]]:
    """Each AskUserQuestion call of a transcript, in order, with the records paired with it and its questions no
    record accounts for. A call pairs (unpaired) with the records asked in the RECORDED_BEFORE up to it, only those of
    its session when a record names one, that no earlier call, answered or not, was paired with."""
    calls: dict[str, list[hourly_runs.Question]] = {}
    for question in hourly_runs.conversation(path).questions:
        calls.setdefault(question.tool_use_id, []).append(question)
    unused = [item for item in records if item.get("session") in (None, path.stem)]
    for asked in calls.values():
        at = scan_sessions.parse_time(asked[0].asked_at)
        kept = [item for item in unused if at is not None
                and (when := scan_sessions.parse_time(item["asked_at"])) is not None
                and at - RECORDED_BEFORE <= when <= at]
        left, used = unpaired(asked, kept)
        taken = [kept[index] for index in sorted(used)]
        unused = [item for item in unused if not any(item is record for record in taken)]
        yield asked, taken, left


def call_records(records: list[dict], transcript: Path, tool_use_id: str) -> list[dict]:
    """The records paired with the AskUserQuestion call `tool_use_id` of the transcript (paired_calls)."""
    return next((taken for asked, taken, _ in paired_calls(records, transcript)
                 if asked[0].tool_use_id == tool_use_id), [])


def unrecorded_questions(data: dict, projects: Path, workspaces: list[Path]) -> list[dict]:
    """The questions of each AskUserQuestion still waiting for its answer (no tool_result), read as
    `hourly_runs.py --questions` reads them, that no record accounts for (paired_calls), in the transcripts of
    `workspaces` (the current one and each --asked-in) and of the workspaces questions were recorded in (each record's
    `asked_in`: the triage workspace). A transcript pairs with the records of its workspace and those naming its
    session, wherever they were recorded (a run records the lead's question it read with --asked-in). A record
    rarely repeats AskUserQuestion's wording, so their count decides and the words only pick which is left: on
    2026-11-10 a run put three questions and recorded two, and no tool showed the third."""
    records = [item for item in data["questions"].values() if item.get("asked_in")]
    found = []
    finding_in = list(dict.fromkeys([*workspaces, *(Path(item["asked_in"]) for item in records)]))
    inbox = inbox_entries()
    claims = inbox_read.read_claims(inbox_read.claims_path())
    orca = os.environ.get("ORCA_CLI_COMMAND", "orca")
    for name, role in triage_roles.load_roles().items():
        if role.workspace not in finding_in:
            continue
        provider = triage_providers.provider_for_role(name, role, orca)
        if provider is None or provider.input_history is None:
            continue
        for path in triage_providers.transcript_paths(provider, role.workspace, Path.home()):
            history = provider.input_history(path)
            for call in (history.calls[key] for key in history.active_calls):
                for question in call.questions:
                    if question.answered_at:
                        continue
                    ref = answer_evidence.input_reference(question.id, question.wording, inbox)
                    if ref:
                        ask_id, numbers = ref
                        keys = (ask_id, *(f"{ask_id}:{number}" for number in numbers))
                        if any((claim := claims.get(key)) and ask_state.same_workspace(claim.by, str(role.workspace))
                               for key in keys):
                            continue
                    if any(item["asked_in"] == str(role.workspace) and item["question"] == question.wording
                           and (not item.get("session") or item["session"] == provider.session_id(path)) for item in records):
                        continue
                    found.append({"name": role.workspace.name, "workspace": str(role.workspace),
                                  "session": provider.session_id(path), "tool_use_id": call.id,
                                  "state": "unrecorded", "since": call.at, "question": question.wording})
    for workspace in map(str, finding_in):
        for path in answer_evidence.transcripts_of(projects, [Path(workspace)]):
            here = [item for item in records if item["asked_in"] == workspace or item.get("session") == path.stem]
            for asked, _, left in paired_calls(here, path):
                if not asked[0].result_received:
                    found.extend({"name": Path(workspace).name, "workspace": workspace, "session": path.stem,
                                  "tool_use_id": question.tool_use_id, "state": "unrecorded",
                                  "since": question.asked_at, "question": question.question}
                                 for question in left)
    return found


def pending(data: dict, decisions: dict[str, lead_decisions.Decision],
            answers: list[answer_evidence.Answer], now: datetime, entries: list[dict] | None = None,
            unrecorded: list[dict] | None = None, *,
            bindings: Mapping[str, ask_state.HandoffBinding] | None = None,
            resolved: Mapping[str, list[lead_decisions.Decision]] | None = None) -> dict[str, list[dict]]:
    """Open items as lists, settled questions with evidence, transcript answers still missing from state, and the
    asked questions never recorded (`unrecorded`, from unrecorded_questions). An unanswered question carries
    `reissued` (withdrawn_by) from the inbox `entries`."""
    questions, settled = [], []
    active = active_question_records(data["questions"], entries or [], bindings=bindings)
    open_keys = inbox_read.open_claim_keys(inbox_read.open_asks(
        entries or [], inbox_read.answered_ids(inbox_read.answers_path()) | set(inbox_read.withdrawal_times(entries or []))))
    references = question_references({key: item for key, item in active.items()
                                      if item["answer"] is None and not item.get("withdrawn_at")})
    for key, item in active.items():
        if item["answer"] is not None:
            continue
        view = {"id": key, **item}
        asked_at = scan_sessions.parse_time(item["asked_at"])
        covered = covering_answers(item, decisions, bindings)
        direct = (resolved or {}).get(key)
        if item.get("withdrawn_at"):
            settled.append({**view, "state": "withdrawn", "since": item["withdrawn_at"],
                            "reason": item["withdrawal_reason"]})
        elif direct or resolved is None and covered and len(covered) == len(item["covers"]):
            covered = direct or covered
            settled.append({**view, "state": "settled", "since": max(
                covered, key=lambda answer: scan_sessions.parse_time(answer.decided_at) or now).decided_at,
                            "evidence": [{"id": answer.id, "decision": answer.decision, "decided_at": answer.decided_at,
                                          "answer": answer.answer, "sender": answer.sender} for answer in covered]})
        elif ((refs := references.get(key, [])) and all(ref.get("state") == "CLOSED" for ref in refs)
              and item.get("ask_id") not in open_keys):
            settled.append({**view, "state": "settled", "since": max(ref.get("updatedAt") or "" for ref in refs),
                            "evidence": refs})
        else:
            unrecorded_answers = [{"at": answer.at.isoformat(), "source": answer.source, "text": answer.text}
                                  for answer in answers if not answer.free_text
                                  and asked_at and answer.at >= asked_at and item["question"] in answer.answered]
            questions.append({**view, "state": "unanswered", "since": item["asked_at"],
                              "prs": references.get(key, []),
                              "age_minutes": int((now - asked_at).total_seconds() // 60) if asked_at else None,
                              "unrecorded_answers": unrecorded_answers,
                              "reissued": withdrawn_by(question_ask(item, entries or []), entries or [])})
    return {
        "questions": questions, "settled": settled,
        "handoffs": [{"id": key, **item, **({} if scan_sessions.promise_due(item, now)
                                            else {"state": scan_sessions.not_before_label(item)})}
                     for key, item in data["handoffs"].items() if item["delivered_at"] is None],
        "requests": [{"id": key, **item} for key, item in data["requests"].items() if item["closed_at"] is None],
        "user_waits": [{"id": key, **item} for key, item in data["user_waits"].items() if item["closed_at"] is None],
        "presented": presented_now(data, decisions, now, entries),
        "unpresented_answers": unpresented_answers(data, entries or [], now),
        "left": [{"row": row, **item} for row, item in data["left"].items()],
        "unrecorded_questions": unrecorded or [],
    }


def change(data: dict, args: argparse.Namespace, selected_rows: list[dict] | None = None) -> dict:
    if args.action == "appoint-lead":
        at = datetime.fromisoformat(recorded_at(args.appointed_at)).astimezone(timezone.utc).isoformat()
        data["lead"] = {"worktree": str(args.worktree.expanduser().resolve()), "appointed_at": at}
        return data["lead"]
    if args.action == "request-open":
        key = uuid.uuid4().hex[:16]
        data["requests"][key] = {"original": file_text(args.original_file),
                                 "symptom": file_text(args.symptom_file),
                                 "owner": owner_name(args.owner) if args.owner is not None else None,
                                 "opened_at": recorded_at(args.opened_at),
                                 "closed_at": None, "closure_evidence": None}
        return {"id": key, **data["requests"][key]}
    if args.action == "request-assign":
        request = data["requests"][args.id]
        if request["closed_at"] is not None:
            raise ValueError("request is already closed")
        request["owner"] = owner_name(args.owner)
        return {"id": args.id, **request}
    if args.action == "request-close":
        request = data["requests"][args.id]
        evidence = file_text(args.evidence_file)
        if request["closed_at"] is not None and request["closure_evidence"] != evidence:
            raise ValueError("request already closed; inspect the state before changing it")
        if request["closed_at"] is None:
            request["closed_at"] = recorded_at(args.closed_at)
            request["closure_evidence"] = evidence
        return {"id": args.id, **request}
    if args.action == "user-wait":
        if any(not command.strip() for command in args.check_command):
            raise ValueError("--check-command must not be empty")
        checks = [*(pr_check(ref, name) for ref, name in args.pr_check), *map(secret_check, args.secret),
                  *({"kind": "command", "command": command, "cwd": str(worktree())}
                    for command in args.check_command)]
        if not checks:
            raise ValueError("give --pr-check, --secret or --check-command: a user wait needs a check")
        text, row = file_text(args.text_file), owner_name(args.row) if args.row is not None else None
        key = identifier("user-wait", text, row, checks)
        data["user_waits"].setdefault(key, {"text": text, "row": row, "started_at": recorded_at(args.started_at),
                                            "checks": checks, "closed_at": None, "closure_evidence": None})
        return {"id": key, **data["user_waits"][key]}
    if args.action == "user-wait-close":
        if args.id not in data["user_waits"] and args.id in data["presented"]:
            raise ValueError("use " + shlex.join(["presented-close", "--key", args.id,
                                                 "--evidence-file", args.evidence_file]))
        wait = data["user_waits"][args.id]
        evidence = file_text(args.evidence_file)
        if wait["closed_at"] is not None and wait["closure_evidence"] != evidence:
            raise ValueError("user wait already closed; inspect the state before changing it")
        if wait["closed_at"] is None:
            wait.update(closed_at=recorded_at(args.closed_at), closure_evidence=evidence)
        return {"id": args.id, **wait}
    if args.action == "presented-close":
        args.key = presentation_key(args.key)
        if args.key not in data["presented"] and args.key in data["user_waits"]:
            raise ValueError("use " + shlex.join(["user-wait-close", "--id", args.key,
                                                 "--evidence-file", args.evidence_file]))
        item = data["presented"][args.key]
        evidence = file_text(args.evidence_file)
        if item["closed_at"] is not None and item["closure_evidence"] != evidence:
            raise ValueError("presented item already closed; inspect the state before changing it")
        if item["closed_at"] is None:
            item.update(closed_at=stamp(), closure_evidence=evidence)
        return {"id": args.key, **item}
    if args.action == "leave":
        data["left"][args.row] ={"final_message": file_text(args.final_message_file), "left_at": stamp()}
        return data["left"][args.row]
    if args.action == "asked":
        decision = args.decision.strip()
        if not decision:
            raise ValueError("decision is empty")
        asking = Asking(row=args.row, decision=decision, final_message=file_text(args.final_message_file),
                        question=file_text(args.question_file), asked_at=recorded_at(args.asked_at),
                        covers=tuple(args.covers), session=args.session, header=args.header)
        if selected_rows is not None:
            reuse_question_rows(data, [asking], selected_rows)
        open_keys = Inbox(args.from_file).check_claims([asking], Path(args.state_file).expanduser(), args.orca)
        return record_question(data, asking, new_references(data, [asking]), open_asks=open_keys)
    if args.action == "answered":
        return record_answer(data, Answering(
            answer=file_text(args.answer_file), id=args.id, answered_at=args.answered_at,
            decision=args.decision.strip() if args.decision is not None else None,
            replace_reason=file_text(args.replace_reason_file) if args.replace_reason_file else None))
    if args.action == "withdraw":
        key = args.id if args.id is not None else asked_under(data, args.decision.strip())
        question = data["questions"][key]
        reason = file_text(args.reason_file)
        replacement_id = None
        if args.replaced_by is not None:
            replacement_id = (args.replaced_by if args.replaced_by in data["questions"]
                              else asked_under(data, args.replaced_by.strip()))
            replacement = data["questions"][replacement_id]
            if replacement_id == key or replacement.get("withdrawn_at"):
                raise ValueError("--replaced-by must name another existing question that is not withdrawn")
            if question.get("replaced_by") not in (None, replacement_id):
                raise ValueError("question already has a different replacement")
        if question["answer"] is not None:
            raise ValueError("question already has an answer")
        if question.get("withdrawn_at") and question["withdrawal_reason"] != reason:
            raise ValueError("question already withdrawn; inspect its reason before changing it")
        if not question.get("withdrawn_at"):
            question.update(withdrawn_at=stamp(), withdrawal_reason=reason)
        if replacement_id is not None:
            question["replaced_by"] = replacement_id
        return {"id": key, **question}
    if args.action == "promise":
        key = identifier(args.from_row, args.to_row, args.condition, args.task)
        data["handoffs"].setdefault(key, {"from": args.from_row, "to": args.to_row,
                                          "condition": args.condition, "task": args.task,
                                          **({"not_before": args.not_before.isoformat()} if args.not_before else {}),
                                          "promised_at": stamp(), "delivered_at": None})
        return {"id": key, **data["handoffs"][key]}
    if args.action == "delivered":
        handoff = data["handoffs"][args.id]
        if handoff["delivered_at"] is None:
            handoff["delivered_at"] = stamp()
            handoff["delivery"] = args.delivery
        elif handoff["delivery"] != args.delivery:
            raise ValueError("handoff already delivered; inspect the state before changing it")
        return {"id": args.id, **handoff}
    raise ValueError(args.action)


def default_send_bin() -> Path:
    return Path(os.environ.get("ORCA_BRIEFS_BIN") or "~/.local/share/eotel-harness/current/bin").expanduser() / "send"


def host_environment(host: object) -> str | None:
    if not isinstance(host, str) or not host:
        return None
    local = os.environ.get("TRIAGE_HOST") or socket.gethostname()
    if host == local:
        return None
    config = Path(os.environ.get("TRIAGE_PULL_CONFIG") or "~/.cache/orca-briefs/remote-inboxes.json").expanduser()
    try:
        hosts = json.loads(config.read_text(encoding="utf-8")).get("hosts", {})
    except (OSError, ValueError, AttributeError):
        hosts = {}
    if isinstance(hosts, dict):
        for env, info in hosts.items():
            if env == host or (isinstance(info, dict) and info.get("report_host") == host):
                return str(env)
    return host


def ask_delivery_target(ask: Mapping[str, Any], items: list[dict[str, Any]]) -> tuple[str, str | None]:
    ask_worktree = str(ask.get("worktree") or "")
    ask_env = host_environment(ask.get("host"))
    for item in items:
        row = str(item.get("row") or "")
        if not row:
            continue
        row_env, sep, row_path = row.rpartition("::")
        env = row_env or None if sep else None
        path_str = row_path if sep else row
        if path_str and (not ask_worktree or Path(path_str).name == ask_worktree) and env == ask_env:
            return path_str, env
    repo = str(ask.get("repo") or "")
    target = f"{repo}/{ask_worktree}" if repo and ask_worktree else ask_worktree or str(ask.get("handle") or "")
    return target, ask_env


def reissued_ask_ids(value: str, entries: list[dict[str, Any]]) -> list[str]:
    ask_id, _, number = value.partition(":")
    return [item.id for item in inbox_read.reissues(ask_id, entries, {int(number)} if number.isdigit() else ())]


def recorded_backlog_pair_state(
    records: list[dict[str, Any]], ask_id: str,
) -> tuple[tuple[str, str | None], tuple[str, str | None]] | str | None:
    calls: dict[tuple[str, str, str], dict[str, str]] = {}
    order: list[tuple[str, str, str]] = []
    corrections: dict[str, tuple[int, str | None, str]] = {}
    whole_correction: tuple[int, str | None, str] | None = None
    for idx, record in enumerate(records):
        raw_id = str(record.get("id") or "")
        ident, _, part = raw_id.partition(":")
        if ident != ask_id:
            continue
        how = record.get("how")
        note = record.get("note")
        ts = str(record.get("ts") or "") or None
        if how == inbox_read.HOURLY_CORRECTION and isinstance(note, str) and note.strip():
            if part in ("1", "2"):
                corrections[part] = (idx, ts, note.strip())
            elif not part:
                whole_correction = (idx, ts, note.strip())
            continue
        if part not in ("1", "2") or how != inbox_read.HOURLY_ANSWER or not isinstance(note, str) or not note.strip():
            continue
        sender = record.get("sender")
        if isinstance(sender, dict) and sender.get("worktree") and sender.get("session") and sender.get("call"):
            receipt = (str(sender["worktree"]), str(sender["session"]), str(sender["call"]))
            if receipt not in calls:
                order.append(receipt)
            calls.setdefault(receipt, {})[part] = note.strip()
    for receipt in reversed(order):
        parts = calls[receipt]
        if "1" in parts and "2" in parts:
            first: tuple[str, str | None] = (parts["1"], None)
            second: tuple[str, str | None] = (parts["2"], None)
            if whole_correction is not None:
                whole_idx, whole_ts, whole_text = whole_correction
                parsed_pair = parse_numbered_answers(whole_text, 2)
                if parsed_pair and 1 in parsed_pair and 2 in parsed_pair:
                    c1, c2 = parsed_pair[1], parsed_pair[2]
                else:
                    lines = [line.strip() for line in whole_text.splitlines() if line.strip()]
                    if len(lines) == 2:
                        c1 = re.sub(r"^1\s*[:：.]\s*", "", lines[0]).strip() or lines[0]
                        c2 = re.sub(r"^2\s*[:：.]\s*", "", lines[1]).strip() or lines[1]
                    else:
                        return "ambiguous_whole_correction"
                first = ((corrections["1"][2], corrections["1"][1])
                         if "1" in corrections and corrections["1"][0] > whole_idx else (c1, whole_ts))
                second = ((corrections["2"][2], corrections["2"][1])
                          if "2" in corrections and corrections["2"][0] > whole_idx else (c2, whole_ts))
                return first, second
            if "1" in corrections:
                first = (corrections["1"][2], corrections["1"][1])
            if "2" in corrections:
                second = (corrections["2"][2], corrections["2"][1])
            return first, second
    return None


def recorded_backlog_pair_notes(records: list[dict[str, Any]], ask_id: str) -> tuple[str, str] | str | None:
    state = recorded_backlog_pair_state(records, ask_id)
    if isinstance(state, tuple):
        return state[0][0], state[1][0]
    return state


def parse_numbered_answers(text: str, q_count: int) -> dict[int, str] | None:
    parsed: dict[int, list[str]] = {}
    current: int | None = None
    lines = text.splitlines()
    question_indent = max((len(line) - len(line.lstrip()) for line in lines
                           if (header := re.match(r"^\s*(\d+)\s*[:：]", line))
                           and 1 <= int(header[1]) <= q_count), default=0)
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            if current is not None:
                parsed[current].append(raw_line)
            continue
        matched = re.match(r"^(\d+)\s*[:：]\s*(.+)$", line)
        if matched:
            num = int(matched.group(1))
            indent = len(raw_line) - len(raw_line.lstrip())
            if current is not None and indent > question_indent and q_count > 0 and num > q_count:
                parsed[current].append(raw_line)
                continue
            if num < 1 or (q_count > 0 and num > q_count) or num in parsed:
                return None
            current = num
            parsed[num] = [matched.group(2).strip()]
        elif current is not None:
            parsed[current].append(raw_line)
        else:
            return None
    if not parsed:
        return None
    return {num: "\n".join(lines).strip() for num, lines in parsed.items()}


def extract_part_text(text: str | None, number: int | None, q_count: int) -> str | None:
    if not text:
        return text
    if number is not None and q_count > 1:
        parsed = parse_numbered_answers(text, q_count)
        if parsed:
            return parsed.get(number)
        if re.match(r"^\s*\d+\s*[:：]", text):
            return None
    return text


def recorded_answer_matches(
    ask_id: str, number: int | None, q_count: int, ans_text: str,
    recorded_by_id: Mapping[str, dict[str, Any]], *, is_whole: bool,
) -> tuple[bool, str]:
    ref = f"{ask_id}:{number}" if number is not None else ask_id
    parts = inbox_read.answer_parts(ask_id, (number,) if number is not None else (), recorded_by_id)
    if not parts:
        return True, ""
    rec = parts[0]
    if rec.get("how") not in inbox_read.HOURLY_ANSWERS:
        return True, ""
    recorded_note = str(rec.get("note") or "").strip()
    if not recorded_note or not ans_text:
        return True, ""
    if recorded_note == ans_text:
        return True, ""
    rec_id = str(rec.get("id") or "")
    if q_count > 1 and number is not None:
        if rec_id == ask_id and not is_whole:
            parsed = parse_numbered_answers(recorded_note, q_count)
            if parsed and number in parsed:
                if parsed[number] == ans_text:
                    return True, ""
                return False, (
                    f"ask {ref} の既存回答記録（「{excerpt(parsed[number])}」）と"
                    f"入力（「{excerpt(ans_text)}」）が一致しないため自動配達を保留します。"
                    "訂正する場合は --replace-reason-file を指定してください"
                )
            return False, (
                f"ask {ref} の既存一括回答記録（「{excerpt(recorded_note)}」）から対応する回答を確定できないため"
                "自動配達を保留します。訂正する場合は --replace-reason-file を指定してください"
            )
        if rec_id == ref and is_whole:
            parsed = parse_numbered_answers(ans_text, q_count)
            if parsed and number in parsed:
                if parsed[number] == recorded_note:
                    return True, ""
                return False, (
                    f"ask {ref} の既存回答記録（「{excerpt(recorded_note)}」）と"
                    f"入力（「{excerpt(parsed[number])}」）が一致しないため自動配達を保留します。"
                    "訂正する場合は --replace-reason-file を指定してください"
                )
            return False, (
                f"ask {ref} の既存回答記録（「{excerpt(recorded_note)}」）と一括入力の対応を確定できないため"
                "自動配達を保留します。訂正する場合は --replace-reason-file を指定してください"
            )
    return False, (
        f"ask {ref} の既存回答記録（「{excerpt(recorded_note)}」）と"
        f"入力（「{excerpt(ans_text)}」）が一致しないため自動配達を保留します。"
        "訂正する場合は --replace-reason-file を指定してください"
    )


def extract_recovery_command(output: str) -> tuple[str, list[str]]:
    marker = "回答の記録だけを再試行するコマンド:"
    start = output.find(marker)
    tail = output[start + len(marker):].lstrip() if start >= 0 else ""
    if not tail:
        lines = output.splitlines()
        idx = next((i for i, line in enumerate(lines) if "record-sent-answer" in line), None)
        if idx is None:
            return output.strip(), []
        tail = "\n".join(lines[idx:]).lstrip()
    candidate_lines: list[str] = []
    for line in tail.splitlines():
        candidate_lines.append(line)
        candidate = "\n".join(candidate_lines).strip()
        try:
            argv = shlex.split(candidate)
        except ValueError:
            continue
        if argv:
            return shlex.join(argv), argv
    return tail.strip(), []


def latest_hourly_ref_revision(
    ask_id: str, ref: str, records: list[dict[str, Any]],
) -> tuple[int, str, str] | None:
    latest: tuple[int, str, str] | None = None
    for idx, rec in enumerate(records):
        if rec.get("how") not in inbox_read.HOURLY_ANSWERS:
            continue
        if rec.get("id") not in (ref, ask_id):
            continue
        latest = (idx, str(rec.get("ts") or ""), str(rec.get("how") or ""))
    return latest


def record_failures_path(state_path: Path) -> Path:
    return state_path.parent / "answer-deliveries" / "record-failures.json"


def save_record_failure(
    state_path: Path,
    refs: list[str],
    output: str,
    *,
    part_texts: Mapping[str, str] | None = None,
    revisions: Mapping[str, tuple[int, str, str] | None] | None = None,
    replaced_ats: Mapping[str, str | None] | None = None,
    records_len: int | None = None,
) -> None:
    path = record_failures_path(state_path)
    recovery, recovery_argv = extract_recovery_command(output)
    sender = inbox_read.answer_sender()
    session = sender.get("session")
    try:
        loaded = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        existing = loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        existing = {}
    for ref in refs:
        rev = (revisions or {}).get(ref)
        existing[ref] = {
            "session": session,
            "recovery": recovery,
            "recovery_argv": recovery_argv,
            "output": output,
            "part_text": (part_texts or {}).get(ref),
            "answer_index": rev[0] if rev is not None else None,
            "answer_ts": rev[1] if rev is not None else None,
            "answer_how": rev[2] if rev is not None else None,
            "replaced_at": (replaced_ats or {}).get(ref),
            "records_len": records_len,
            "at": stamp(),
        }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        retro.atomic_text(path, json.dumps(existing, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        pass


def load_record_failures(state_path: Path) -> dict[str, Any]:
    path = record_failures_path(state_path)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def _argv_answer_option(argv: list[str]) -> str | None:
    for idx, token in enumerate(argv):
        if token.startswith("--answer="):
            return token.partition("=")[2]
        if token == "--answer" and idx + 1 < len(argv):
            return argv[idx + 1]
    return None


def matching_record_failure(
    failures: Mapping[str, Any],
    ask_id: str,
    ref: str,
    records: list[dict[str, Any]],
    *,
    part_text: str | None = None,
    replaced_at: str | None = None,
    session_id: str | None = None,
) -> str | None:
    entry = failures.get(ref)
    if not isinstance(entry, dict) and ":" in ref:
        entry = failures.get(ask_id)
    if not isinstance(entry, dict):
        return None
    if session_id is not None and entry.get("session") != session_id:
        return None
    recovery_argv_raw = entry.get("recovery_argv")
    argv: list[str] = []
    if isinstance(recovery_argv_raw, list) and recovery_argv_raw:
        argv = [str(item) for item in recovery_argv_raw]
        recovery = shlex.join(argv)
    elif isinstance(entry.get("output"), str) and "record-sent-answer" in entry["output"]:
        recovery, argv = extract_recovery_command(entry["output"])
    else:
        recovery = str(entry.get("recovery") or "").strip()
        if recovery:
            try:
                argv = shlex.split(recovery)
            except ValueError:
                argv = []
    if not recovery:
        return None
    rev = latest_hourly_ref_revision(ask_id, ref, records)
    is_new_format = "answer_index" in entry or "part_text" in entry
    if is_new_format:
        saved_index = entry.get("answer_index")
        saved_len = entry.get("records_len")
        if rev is not None and isinstance(saved_index, int):
            if saved_index != rev[0] or entry.get("answer_ts") != rev[1]:
                if any(
                    idx > saved_index and rec.get("id") in (ref, ask_id)
                    and rec.get("how") == inbox_read.HOURLY_CORRECTION
                    for idx, rec in enumerate(records)
                ):
                    return None
            cutoff = saved_len if isinstance(saved_len, int) else saved_index + 1
            if any(
                idx >= cutoff and rec.get("id") in (ref, ask_id)
                and rec.get("how") in inbox_read.DELIVERY_ANSWERS | inbox_read.LANE_ANSWERS
                for idx, rec in enumerate(records)
            ):
                return None
        if replaced_at and entry.get("replaced_at") != replaced_at:
            return None
        if part_text is not None and isinstance(entry.get("part_text"), str) and entry["part_text"] != part_text:
            return None
        return recovery
    entry_at = scan_sessions.parse_time(entry.get("at"))
    if replaced_at:
        rep_dt = scan_sessions.parse_time(replaced_at)
        if entry_at is None or rep_dt is None or entry_at < rep_dt:
            return None
    if entry_at is not None:
        for rec in records:
            if rec.get("id") not in (ref, ask_id):
                continue
            if rec.get("how") not in (inbox_read.HOURLY_CORRECTION, *(inbox_read.DELIVERY_ANSWERS | inbox_read.LANE_ANSWERS)):
                continue
            rec_dt = scan_sessions.parse_time(rec.get("ts"))
            if rec_dt is not None and rec_dt > entry_at:
                return None
    if part_text is not None and argv:
        recorded_ans = _argv_answer_option(argv)
        if recorded_ans is not None and recorded_ans.strip() != part_text.strip():
            _, _, part_str = ref.partition(":")
            matched_part = False
            if part_str.isdigit():
                num = int(part_str)
                parsed = parse_numbered_answers(recorded_ans, 0)
                if parsed and parsed.get(num) == part_text.strip():
                    matched_part = True
                else:
                    raw_lines = [line.strip() for line in recorded_ans.splitlines() if line.strip()]
                    expected_lines = [
                        f"{num}: {part_text.strip()}",
                        f"{num}: {num}: {part_text.strip()}",
                    ]
                    if any(line in expected_lines for line in raw_lines):
                        matched_part = True
            if not matched_part:
                return None
    return recovery


def ref_delivered(ask_id: str, ref: str, records: list[dict[str, Any]], *,
                  after: datetime | None = None, answer_at: str | None = None,
                  expected_answer: str | None = None, q_count: int = 0) -> bool:
    def single_delivered(target_id: str) -> bool:
        correction_index: int | None = None
        if after is not None or answer_at is not None:
            for idx, rec in enumerate(records):
                if rec.get("how") != inbox_read.HOURLY_CORRECTION:
                    continue
                if rec.get("id") not in (target_id, ask_id):
                    continue
                if answer_at is None or rec.get("ts") == answer_at:
                    correction_index = idx
        for idx, rec in enumerate(records):
            if rec.get("how") not in inbox_read.DELIVERY_ANSWERS | inbox_read.LANE_ANSWERS:
                continue
            if rec.get("id") not in (target_id, ask_id):
                continue
            if after is None and correction_index is None:
                return True
            if correction_index is not None:
                if idx <= correction_index:
                    continue
                if answer_at and rec.get("answer_at") and rec.get("answer_at") != answer_at:
                    continue
                if expected_answer and rec.get("note") and expected_answer not in str(rec.get("note")):
                    continue
                return True
            if answer_at and rec.get("answer_at") == answer_at:
                return True
            if answer_at and rec.get("answer_at") and rec.get("answer_at") != answer_at:
                continue
            at = scan_sessions.parse_time(rec.get("ts"))
            if after is not None and at is not None:
                if at > after:
                    return True
                if at == after and expected_answer and rec.get("note") and expected_answer in str(rec.get("note")):
                    return True
        return False

    if single_delivered(ref):
        return True
    if ref == ask_id and q_count > 0:
        return all(single_delivered(f"{ask_id}:{number}") for number in range(1, q_count + 1))
    return False


def delivery_lock_path() -> Path:
    inbox = inbox_read.paths()[0].absolute()
    if inbox == Path.home() / ".cache/orca-briefs/triage-inbox.jsonl":
        inbox = Path.home() / ".local/state/eotel-harness/briefs/triage-inbox.jsonl"
    return inbox.with_name(inbox.name + ".auto-proceed") / "answer.lock"


def save_delivery_answer(state_path: Path, ask_id: str, answer_text: str) -> Path:
    digest = hashlib.sha256(answer_text.encode("utf-8")).hexdigest()[:8]
    path = state_path.parent / "answer-deliveries" / f"{ask_id[:12]}-{digest}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    retro.atomic_text(path, answer_text + "\n")
    return path


def deliver_answered_asks(items: list[dict[str, Any]], data: dict[str, Any], state_path: Path,
                          send_bin: Path, notices: list[str]) -> None:
    entries = inbox_entries()
    if not entries:
        return
    answers_path = inbox_read.answers_path()
    answer_entries = list(inbox_read.answer_entries(answers_path))
    withdrawn = inbox_read.withdrawal_times(entries)
    closed_backlog = backlog_closures(entries)
    sending = inbox_read.backlog_sends_in_progress(entries)
    posted = inbox_read.posted_backlog_approvals(entries, withdrawn)
    bindings = ask_state.handoff_bindings((item.decision, item.ask_id) for item in
                                          lead_decisions.handed_off(lead_decisions.HANDED_OFF_LOG.expanduser()) if item.ask_id)
    asks_by_id = {str(entry["id"]): entry for entry in entries
                  if entry.get("kind") == "ask" and entry.get("id") and not inbox_read.is_handoff(entry)}
    paired_ids = {key for key, value in asks_by_id.items() if inbox_read.backlog_confirmation_pair(value)}
    grouped: dict[str, tuple[list[dict[str, Any]], dict[int, tuple[str, str | None]], bool, str | None, str | None]] = {}
    for item in items:
        if item.get("withdrawn_at") or item.get("state") == "already_recorded" or not item.get("answer"):
            continue
        answer_val = str(item["answer"]).strip()
        replaced = item.get("replaced") or []
        replaced_at = replaced[-1].get("replaced_at") if replaced and isinstance(replaced[-1], dict) else None
        replaced_str = replaced_at if isinstance(replaced_at, str) and replaced_at else None
        for ask_id, parts in ask_state.references(item, entries, bindings=bindings):
            if ask_id not in asks_by_id:
                continue
            items_list, part_map, whole, whole_answer, whole_replaced = grouped.get(
                ask_id, ([], {}, False, None, None)
            )
            if item not in items_list:
                items_list.append(item)
            if parts:
                for number in sorted(parts):
                    part_map[number] = (answer_val, replaced_str)
            else:
                whole = True
                whole_answer = answer_val
                if replaced_str and (whole_replaced is None or datetime.fromisoformat(replaced_str) >= datetime.fromisoformat(whole_replaced)):
                    whole_replaced = replaced_str
            grouped[ask_id] = (items_list, part_map, whole, whole_answer, whole_replaced)
    for ask_id, (items_for_ask, part_map, whole, whole_answer, whole_replaced) in grouped.items():
        if (ask_id in withdrawn or ask_id in closed_backlog
                or inbox_read.backlog_approval_for(sending, ask_id)
                or inbox_read.backlog_approval_for(posted, ask_id)):
            continue
        ask = asks_by_id[ask_id]
        q_count = len(inbox_read.questions_of(ask))
        pending_refs: list[str]
        answer_text: str
        part_texts: dict[str, str] = {}
        replaced_ats: dict[str, str | None] = {}
        if ask_id in paired_ids:
            pair_state = recorded_backlog_pair_state(answer_entries, ask_id)
            if pair_state is None:
                notices.append(f"確認 {ask_id[:8]} は承認・補足の組の記録が無いため自動配達しません")
                continue
            if pair_state == "ambiguous_whole_correction":
                notices.append(f"確認 {ask_id[:8]} の一括訂正を承認・補足の 2 問へ対応付けられないため自動配達を保留します")
                continue
            assert isinstance(pair_state, tuple)
            has_open_sibling = (not whole) and any(
                q.get("answer") is None and not q.get("withdrawn_at")
                and any(ref_id == ask_id for ref_id, _ in ask_state.references(q, entries, bindings=bindings))
                for q in data.get("questions", {}).values()
            )
            if has_open_sibling:
                continue
            pair_refs = [f"{ask_id}:1", f"{ask_id}:2"]
            reissued = list(dict.fromkeys(
                rep for ref in pair_refs for rep in reissued_ask_ids(ref, entries)
            ))
            if reissued:
                notices.append(f"ask {ask_id[:8]} には後続 ask（{'・'.join(reissued)}）があるため自動配達しません。"
                               "新しい ask を確認してください")
                continue

            def part_delivered(idx: int, ref: str) -> bool:
                part_note, part_rep_str = pair_state[idx]
                part_rep = scan_sessions.parse_time(part_rep_str) if part_rep_str else None
                return ref_delivered(ask_id, ref, answer_entries, after=part_rep, answer_at=part_rep_str,
                                     expected_answer=part_note)
            if all(part_delivered(idx, ref) for idx, ref in enumerate(pair_refs)):
                continue
            pending_refs = pair_refs
            part_texts = {pair_refs[0]: pair_state[0][0], pair_refs[1]: pair_state[1][0]}
            replaced_ats = {pair_refs[0]: pair_state[0][1], pair_refs[1]: pair_state[1][1]}
            answer_text = f"1: {pair_state[0][0]}\n2: {pair_state[1][0]}"
        else:
            if part_map and not whole:
                numbers = sorted(number for number in part_map if f"{ask_id}:{number}" not in withdrawn)
                candidates = [
                    (f"{ask_id}:{number}", part_map[number][0], part_map[number][1], number, False)
                    for number in numbers
                ]
            elif q_count > 0:
                candidates = []
                for number in range(1, q_count + 1):
                    ref = f"{ask_id}:{number}"
                    if ref in withdrawn:
                        continue
                    if number in part_map:
                        ans_text, rep_str = part_map[number]
                        is_whole_part = False
                    else:
                        ans_text, rep_str = whole_answer or "", whole_replaced
                        is_whole_part = True
                    candidates.append((ref, ans_text, rep_str, number, is_whole_part))
            else:
                candidates = [(ask_id, whole_answer or "", whole_replaced, None, True)]
            recorded_by_id = inbox_read.answer_records(answers_path)
            pending_items: list[tuple[str, str, int | None, bool, str | None]] = []
            whole_held = False
            for ref, ans_text, rep_str, number, is_whole_part in candidates:
                if replacements := reissued_ask_ids(ref, entries):
                    notices.append(f"ask {ref} には後続 ask（{'・'.join(replacements)}）があるため自動配達しません。"
                                   "新しい ask を確認してください")
                    continue
                if not rep_str:
                    ok, hold_notice = recorded_answer_matches(
                        ask_id, number, q_count, ans_text, recorded_by_id, is_whole=is_whole_part,
                    )
                    if not ok:
                        notices.append(hold_notice)
                        if is_whole_part:
                            whole_held = True
                            break
                        continue
                rep_at = scan_sessions.parse_time(rep_str) if rep_str else None
                effective = extract_part_text(ans_text, number, q_count) if is_whole_part else ans_text
                if not effective:
                    notices.append(f"ask {ref} の回答を特定できないため、自動配達を保留します")
                    whole_held = True
                    break
                if ref_delivered(ask_id, ref, answer_entries, after=rep_at, answer_at=rep_str,
                                 expected_answer=effective, q_count=q_count):
                    continue
                pending_items.append((ref, effective, number, is_whole_part, rep_str))
            if whole_held or not pending_items:
                continue
            pending_refs = [ref for ref, _, _, _, _ in pending_items]
            for ref, text, _, _, rep_str in pending_items:
                part_texts[ref] = text
                replaced_ats[ref] = rep_str
            existing_failures = load_record_failures(state_path)
            recovered_refs: list[str] = []
            recovered_cmds: list[str] = []
            send_items: list[tuple[str, str, int | None, bool, str | None]] = []
            for item_tuple in pending_items:
                ref = item_tuple[0]
                rec_cmd = matching_record_failure(
                    existing_failures, ask_id, ref, answer_entries,
                    part_text=part_texts.get(ref), replaced_at=replaced_ats.get(ref),
                )
                if rec_cmd:
                    recovered_refs.append(ref)
                    recovered_cmds.append(rec_cmd)
                else:
                    send_items.append(item_tuple)
            if recovered_refs:
                target_preview, _ = ask_delivery_target(ask, items_for_ask)
                cmds = " / ".join(dict.fromkeys(recovered_cmds))
                notices.append(f"配達済み・記録のみ失敗（再送不要）（{target_preview or '-'} / ask {','.join(recovered_refs)}）: "
                               f"記録だけを再試行してください: {cmds}")
            if not send_items:
                continue
            pending_refs = [ref for ref, _, _, _, _ in send_items]
            if q_count > 1:
                if all(is_w for _, _, _, is_w, _ in send_items) and whole_answer and len(send_items) == q_count:
                    parsed_w = parse_numbered_answers(whole_answer, q_count)
                    answer_text = (
                        "\n".join(f"{num}: {eff}" for _, eff, num, _, _ in send_items if eff).strip()
                        if parsed_w else whole_answer.strip()
                    )
                else:
                    answer_text = "\n".join(
                        f"{number}: {eff}" if number is not None else eff
                        for _, eff, number, _, _ in send_items if eff
                    ).strip()
            else:
                answer_text = "\n".join(dict.fromkeys(eff for _, eff, _, _, _ in send_items if eff)).strip()
        if not answer_text:
            continue
        target, environment = ask_delivery_target(ask, items_for_ask)
        if not target:
            notices.append(f"配達に失敗しました（ask {','.join(pending_refs)}）: 送り先の作業場が不明です")
            continue
        if ask_id in paired_ids:
            existing_failures = load_record_failures(state_path)
            prior_recoveries = [
                rec_cmd for ref in pending_refs
                if (rec_cmd := matching_record_failure(
                    existing_failures, ask_id, ref, answer_entries,
                    part_text=part_texts.get(ref), replaced_at=replaced_ats.get(ref),
                ))
            ]
            if prior_recoveries and len(prior_recoveries) == len(pending_refs):
                cmds = " / ".join(dict.fromkeys(prior_recoveries))
                notices.append(f"配達済み・記録のみ失敗（再送不要）（{target} / ask {','.join(pending_refs)}）: "
                               f"記録だけを再試行してください: {cmds}")
                continue
        try:
            answer_path = save_delivery_answer(state_path, ask_id, answer_text)
        except OSError as error:
            notices.append(f"配達に失敗しました（{target} / ask {','.join(pending_refs)}）: 回答ファイルを保存できません: {error}")
            continue
        command = [str(send_bin), target, "--file", str(answer_path),
                   "--ask", ",".join(pending_refs), "--answer-file", str(answer_path)]
        if environment:
            command.extend(["--environment", environment])
        if not send_bin.is_file():
            notices.append(f"配達に失敗しました（{target} / ask {','.join(pending_refs)}）: "
                           f"send が見つかりません（{send_bin}）。再実行: {shlex.join(command)}")
            continue
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
            stdout_stripped = (completed.stdout or "").lstrip()
            output = (completed.stdout or "").strip() or (completed.stderr or "").strip()
            is_failed = stdout_stripped.startswith("FAILED:")
            is_limited = completed.returncode == 3 or stdout_stripped.startswith("LIMITED:")
            if is_limited and not is_failed:
                notices.append(f"配達結果（到達済み・利用上限で処理停止中・再送不要）"
                               f"（{target} / ask {','.join(pending_refs)}）: {output}")
            elif completed.returncode == 0 and not is_failed:
                notices.append(f"配達結果（{target} / ask {','.join(pending_refs)}）: {output or 'sent'}")
            elif "本文は送信済みですが" in output:
                revisions = {ref: latest_hourly_ref_revision(ask_id, ref, answer_entries) for ref in pending_refs}
                save_record_failure(
                    state_path, pending_refs, output,
                    part_texts=part_texts, revisions=revisions, replaced_ats=replaced_ats,
                    records_len=len(answer_entries),
                )
                notices.append(f"配達済み・記録のみ失敗（再送不要）（{target} / ask {','.join(pending_refs)}）: {output}")
            else:
                notices.append(f"配達に失敗しました（{target} / ask {','.join(pending_refs)}）: "
                               f"{output or f'exit {completed.returncode}'}。再実行: {shlex.join(command)}")
        except (OSError, subprocess.TimeoutExpired) as error:
            notices.append(f"配達に失敗しました（{target} / ask {','.join(pending_refs)}）: "
                           f"{error}。再実行: {shlex.join(command)}")


def reissue_notices(items: list[dict]) -> list[str]:
    """Set `reissued_by` on each answered question whose ask later asks of its lane withdrew or ask
    again by name (inbox_read.reissues), and name each: on 2026-11-11 an answer to an ask withdrawn and asked again with other
    choices was recorded and relayed as it stood. A failed read of the inbox is named; the answers stay recorded."""
    try:
        entries = inbox_entries()
    except OSError as error:
        return [f"受信箱を読めず、答えた問いの ask が出し直されたかを確かめていない: {error}"]
    notices = []
    for item in items:
        if (ask := question_ask(item, entries)) is None or not (found := inbox_read.reissues(ask[0], entries, ask[1])):
            continue
        item["reissued_by"] = [reissue.view() for reissue in found]
        notices.extend(f"注意: 問い {item['id']} の ask {ask[0][:8]} を、後から同じ担当の ask {reissue.id[:8]}"
                       f"（{reissue.ts}）が" + ("取り下げて出し直しています" if reissue.withdrawn else "名指しして同じことを伺っています")
                       + "。答えが今の問いに合うかを確かめてから担当へ送ってください" for reissue in found)
    return notices


def delivered_answer_at(answer: dict) -> datetime | None:
    if answer.get("how") == "triage-notify --withdraws":
        return None
    if parts := answer.get("answers"):
        times = [delivered_answer_at(part) for part in parts] if isinstance(parts, list) else []
        if times:
            return max(at for at in times if at is not None) if all(times) else None
    return lead_decisions.moment(answer.get("ts"))


def stalled_spawns(rows: list[dict], state: dict, decided: Mapping[str, list[lead_decisions.Decision]],
                   latest_handoffs: Mapping[str, lead_decisions.HandOff], evidence: Mapping[str, dict],
                   entries: list[dict], now: datetime) -> list[dict]:
    answered = {key: answer.decided_at for key, history in decided.items() if key.startswith("spawn:")
                and not lead_decisions.delivery_only((answer := lead_decisions.substance(history)).answer)}
    if evidence:
        asks = {item["id"]: item for item in entries if item.get("id") and item.get("kind") == "ask"}
        for key, item in latest_handoffs.items():
            if (key.startswith("spawn:") and key not in answered and (answer := lead_decisions.bound_handoff_answer(
                    key, item.ask_id, evidence, asks, state["questions"].values()))
                    and lead_decisions.genuine_answer(answer) and (at := delivered_answer_at(answer))):
                answered[key] = at.isoformat()
    for question in state["questions"].values():
        stamp = question.get("answered_at")
        if question.get("withdrawn_at") or not question.get("answer") or not (at := lead_decisions.moment(stamp)):
            continue
        for key in (question.get("decision") or "", *(question.get("covers") or ())):
            previous = lead_decisions.moment(answered.get(key))
            if key.startswith("spawn:") and (previous is None or at > previous):
                answered[key] = at.isoformat()
    due = {key: (stamp, int((now - at).total_seconds() // 60)) for key, stamp in answered.items()
           if (at := lead_decisions.moment(stamp)) and now - at >= timedelta(hours=2)}
    if not due:
        return []
    checkouts = [(checkout, checkout.repo.casefold()) for checkout in SavedScan(rows).checkouts()]
    backlog = {match[1].upper() for row in rows for item in row.get("linked_items") or []
               if isinstance(item, dict) and (match := re.search(r"/view/([A-Z][A-Z0-9_]+-\d+)(?:[/?#]|$)",
                                                                 item.get("url") or "", re.IGNORECASE))}
    refs = {key: lead_decisions.pull_requests(key) for key in due}
    linked = set()
    indirect = {}
    for key, targets in refs.items():
        for target in targets:
            wanted = target.repo.casefold()
            related = [checkout for checkout, repo in checkouts if repo in (wanted, wanted.split("/")[-1])]
            if any(target.number in checkout.issues or target.number in checkout.prs for checkout in related):
                linked.add(key)
            elif any(checkout.prs for checkout in related):
                indirect.setdefault(target.repo, {}).setdefault(target.number, []).append((key, related))
    unknown = set()
    for repo, numbers in indirect.items():
        wanted = {number: [(key, related) for key, related in candidates if key not in linked]
                  for number, candidates in numbers.items() if any(key not in linked for key, _ in candidates)}
        if not wanted:
            continue
        states = lead_decisions.github_item_states(repo, list(wanted))
        if states is None:
            unknown.update(key for candidates in wanted.values() for key, _ in candidates)
            continue
        for number, candidates in wanted.items():
            if (issue := states.get(number)) and issue.type == "issue":
                linked.update(key for key, related in candidates
                              if any(checkout.prs & issue.closing_prs for checkout in related))
    return [{"id": key, "state": "回答済み・作業場なし", "since": stamp, "answered_at": stamp, "age_minutes": minutes}
            for key, (stamp, minutes) in due.items() if key not in linked and key not in unknown and not (
                (match := re.match(r"spawn:backlog:([A-Z][A-Z0-9_]+-\d+)(?=[:/\?#]|$)", key, re.IGNORECASE))
                and match[1].upper() in backlog)]


def summary(items: list[dict], now: datetime, kind: str = "") -> str:
    excluded = sum(item.get("state") == NO_HANDOFF for item in items)
    lines = [no_handoff_count(excluded)] if excluded else []
    for item in items:
        if item.get("state") == NO_HANDOFF:
            continue
        row = item.get("row") or item.get("owner") or item.get("from") or ""
        since = item.get("since") or next((item[key] for key in
                    ("asked_at", "promised_at", "opened_at", "started_at", "left_at") if item.get(key)), "")
        at = scan_sessions.parse_time(since)
        age = item.get("age_minutes", int((now - at).total_seconds() // 60) if at else None)
        name = item.get("name") or row.rsplit("::", 1)[-1].rstrip("/").rsplit("/", 1)[-1] or "-"
        state = item.get("state") or {"handoffs": "undelivered", "requests": "open", "user_waits": "user_wait",
                                      "left": "left"}.get(kind, kind)
        if state == "unpresented_handoff":
            state = f"未提示（指揮へ {item['handoff_count']} 回持ち越し）"
        elif state == "unanswered_user_comment":
            state = "三浦さんの問いに担当が未回答"
        elif state == "unpresented_answer":
            state = "未提示の答え"
        elif state == "undelivered_board_answer":
            state = UNDELIVERED_BOARD_ANSWER
        ask_id = (item.get("ask") or {}).get("id")
        info = item.get("info") or {}
        question = (item.get("question") or item.get("original") or item.get("task") or item.get("text")
                    or item.get("final_message") or info.get("text"))
        line = (f"{name} | {state} | since={scan_sessions.jst_timestamp(since) or '-'} | age_minutes={age} "
                f"| {f'ask={ask_id}' if ask_id else f'id={item.get('id') or '-'}'} | {excerpt(question)}")
        if info.get("id"):
            line += f" | info={info['id']}"
        if item.get("link"):
            line += f" | {item['link']}"
        if item.get("evidence"):
            line += " | 済み: " + "; ".join(
                f"{proof['decision']}@{proof['decided_at']} {excerpt(proof.get('answer'))}" if "decision" in proof
                else f"{proof['repo']}#{proof['number']} {proof['state']}@{proof.get('updatedAt') or '-'}"
                for proof in item["evidence"])
        if item.get("pr"):
            line += (f" | PR {item['pr'].get('state') or '-'} head={item['pr'].get('head') or '-'}"
                     f"@{item['pr'].get('updatedAt') or '-'}")
        for pr in item.get("prs") or []:
            line += (f" | {pr['repo'] or '（リポジトリ不明）'}#{pr['number']} {pr['state'] or '-'} "
                     f"head={pr['head'] or '-'}@{pr['updatedAt'] or '-'}")
        if "checks_done" in item:
            line += " | 確かめ: " + "; ".join(map(check_line, item["checks"]))
            if item["checks_done"]:
                line += " | 確かめ方の条件がそろった（閉じる前に確かめる）"
        elif item.get("checks"):
            line += " | 確かめ方: " + "; ".join(
                f"{check['repo']}#{check['number']} {check['name']}" if check["kind"] == "pr_check"
                else check["command"] if check["kind"] == "command"
                else f"{check['name']}: {', '.join(check['repos'])}" for check in item["checks"])
        if item.get("reissued"):
            line += " | 出し直しあり（" + ", ".join(reissue["id"] for reissue in item["reissued"]) + "）"
        if claimed := (item.get("ask") or {}).get("claimed"):
            if claimed.get("inactive_minutes") is not None:
                line += f" | 伺っていない（claim のみ、{claimed['inactive_minutes']} 分）{claimed['by']}"
            else:
                line += f" | 伺い中 {claimed['by']}（{claimed['at']}〜）。重ねて伺わない"
        for asking in item.get("asking") or []:
            line += f" | 伺い中 {asking['by']}（{asking['at']}、{', '.join(asking['keys'])}）。重ねて伺わない"
        for report in item.get("waiting_reports") or []:
            line += (f" | 解消の候補: {report['id'][:8]} {headline(report['text'])}" if item.get("state") == PRESENTED
                     else f" | 待ち先から届いた（{report['ts']}・報告 {report['id']}・{report['worktree']}）")
        for candidate in item.get("resolution_candidates") or []:
            line += f" | 解消の候補: {candidate.get('pr') or candidate['source']} {candidate['at']} {headline(candidate['text'])}"
        if latest := item.get("latest"):
            line += f" | 担当の最新の発言（{scan_sessions.jst_timestamp(latest['since'])}）: {excerpt(latest['question'])}"
        if item.get("close_command"):
            line += f" | {item['close_command']}"
        if item.get("present_command"):
            line += f" | {item['present_command']}"
        for missed in item.get("unpresented", []):
            line += f" | 未提示（指揮へ {missed['handoff_count']} 回持ち越し） {missed['present_command']}"
        if item.get("lead_unseen"):
            line += " | 指揮が未読"
        if item.get("waits_on"):
            line += f" | waits_on={item['waits_on']} | next_step={item.get('next_step') or ''}"
        if item.get("related_issues_closed"):
            line += " | 関わる issue が閉じた（" + ", ".join(
                f"{ref['ref']} {ref['state']}" for ref in item["related_issues"]) + "）"
        if item.get("merge_question"):
            line += " | merge の問い"
        if review := item.get("review"):
            line += (f" | review {review['head']}{'（今の head ではない）' if review['head_matches'] is False else ''}: "
                     f"{review['verdict'][:60]}")
        if item.get("answer_age_minutes") is not None:
            line += f" | answer_age_minutes={item['answer_age_minutes']}"
        if item.get("withdrawal_reason"):
            line += " | " + excerpt(item["withdrawal_reason"])
        if item.get("unrecorded_answers"):
            line += " | 未記録の答え: " + "; ".join(
                f"{answer['at']} {excerpt(answer['text'])}" for answer in item["unrecorded_answers"])
        lines.append(line)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    board = os.environ.get("ORCA_BOARD_DB") or "~/.local/share/orca-board/board.sqlite3"
    parser = argparse.ArgumentParser(description=__doc__, epilog=f"presented and presented-many save to --state-file "
                                     f"(default: {DEFAULT_STATE}); in db-only mode, the shared state goes to "
                                     f"the Board DB (ORCA_BOARD_DB: {board}).")
    parser.add_argument("--state-file", default=DEFAULT_STATE, help="shared hourly state JSON path")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("show", help="read all saved decisions, questions, handoffs, requests, and user waits")
    asking = commands.add_parser("asking", help="list the rows and decision keys being asked, with workspace and time")
    asking.add_argument("--summary", action="store_true", help="one 伺い中 line per question")
    asking.add_argument("--decisions-file", type=Path, default=lead_decisions.DEFAULT_LOG)
    asking.add_argument("--handed-off-file", type=Path, default=lead_decisions.HANDED_OFF_LOG)
    pending_command = commands.add_parser(
        "pending", help="list open items with their ids (an unanswered question with the prs its #numbers name and the "
                        "later asks that withdrew its ask as reissued), settled questions with evidence, unrecorded "
                        "answers, and as unrecorded_questions each question an AskUserQuestion of the triage "
                        "workspace still waits on that no record accounts for",
        description="List pending items, including answers whose forwarded key has no presentation 30 minutes after "
                    "the recipient's first info report.")
    pending_command.add_argument("--summary", action="store_true", help="print one line per item with its age and question")
    pending_command.add_argument("--kind", choices=("question", "presented", "user_wait", "request", "left"),
                                 help="show only this kind of item")
    pending_command.add_argument("--open-only", action="store_true",
                                 help="exclude settled questions and left worktrees")
    pending_command.add_argument("--from", dest="from_file", metavar="SCAN_JSON",
                                 help="check no-handoff decisions against this scan instead of live Orca")
    pending_command.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"),
                                 help="Orca CLI used to check the worktrees named in no-handoff decisions")
    answer_evidence.add_arguments(pending_command)
    get = commands.add_parser("get", help="read a saved question, handoff, request, user wait, presented item, or left row",
                              description="Read a saved question, handoff, request, user wait, presented item, or left row.")
    get_id = get.add_mutually_exclusive_group(required=True)
    get_id.add_argument("item_id", nargs="?", metavar="ID")
    get_id.add_argument("--id")
    appoint = commands.add_parser("appoint-lead", help="record the appointed lead's worktree, replacing an earlier one")
    appoint.add_argument("--worktree", type=Path, required=True, metavar="PATH")
    appoint.add_argument("--appointed-at", metavar="ISO", help="original ISO 8601 appointment time (saved in UTC)")
    needs_owner = commands.add_parser(
        "requests-needing-owner",
        help="print {needs_owner, closed_issues}: open requests without a live owner, and apart from them the "
             "requests whose GitHub issue gh no longer lists as open; first record each open GitHub issue of the "
             f"repositories in {ISSUE_REPOS} beside the state file once, owned by the worktree Orca links to it "
             "or to a PR that closes it")
    needs_owner.add_argument("--live-owner", action="append", default=[],
                             help="active scan row identity (PATH or ENVIRONMENT::PATH); repeat per owner")
    needs_owner.add_argument("--summary", action="store_true", help="print counts of needs_owner and closed_issues")
    needs_owner.add_argument("--from", dest="from_file", metavar="SCAN_JSON",
                             help="read the rows scan_sessions.py printed as JSON instead of Orca: each row with an "
                                  "agent tab whose class (the verdict's, else the scan's) is not finished is a live "
                                  "owner, added to --live-owner")
    needs_owner.add_argument("--verdicts", default=scan_sessions.VERDICTS_FILE,
                             help="with --from, the careful reads' verdict store whose verdicts the rows take, "
                                  "including those classed after the scan was saved (default: %(default)s)")
    needs_owner.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"),
                             help="Orca CLI executable, read without --from (default: $ORCA_CLI_COMMAND or orca); "
                                  f"a paired Mac that does not answer within {REMOTE_ORCA_TIMEOUT} s is skipped")
    waiting = commands.add_parser("waiting-list", help="group saved stale-asks into a Markdown waiting list in JST")
    waiting.add_argument("--from", dest="from_file", type=Path, metavar="STALE_ASKS_JSON", required=True)
    waiting.add_argument("--out", type=Path, required=True)
    stale = commands.add_parser(
        "stale-asks", help="print, longest waiting first, waiting rows, rows blocked on Miura, and rows an unanswered "
                           "handed-off ask key names; a question is unasked "
                           "(not in open-asks; choices it sent as info are listed), unanswered (an open or last-turn "
                           "ask without an answer that proves it, marked or not), stopped_after_answer (answered "
                           "after its last message), or settled (a lead decision key ask:<name>::… has a record "
                           "after its last message, given as evidence), with the lane's ask, the answer, candidates "
                           "that name only the lane or its PR numbers, age_minutes, and the ask's 関わる issue "
                           "(related_issues with their states; related_issues_closed when every one is closed or "
                           "merged, 関わる issue が閉じた in --summary) and the later asks that withdrew its ask "
                           "(reissued, 出し直しあり in --summary), and lead_unseen (指揮が未読 in --summary) when "
                           "the ask is one of the appointed lead's unseen_asks (handoff.py lead-state); "
                           "each AskUserQuestion of the --asked-in transcripts "
                           "closed unanswered since the newest saved handoff, as rejected; and each open user-wait, "
                           "its checks read now with gh, as user_wait")
    stale.add_argument("--from", dest="from_file", metavar="SCAN_JSON", required=True,
                       help="the rows scan_sessions.py printed as JSON")
    stale.add_argument("--verdicts", default=scan_sessions.VERDICTS_FILE,
                       help="the careful reads' verdict store whose verdicts the rows take (default: %(default)s)")
    stale_output = stale.add_mutually_exclusive_group()
    stale_output.add_argument("--summary", action="store_true",
                               help="print one line per row with its age, ask id, and question")
    stale_output.add_argument("--out", type=Path, metavar="FILE",
                               help="atomically write JSON to FILE instead of stdout")
    stale.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"),
                       help="Orca CLI used to check the current state of claimed questions")
    stale.add_argument("--handed-off-file", type=Path, default=lead_decisions.HANDED_OFF_LOG,
                       help="the handed-off keys whose unanswered asks remain visible (default: %(default)s)")
    # Imported here: handoff imports this module.
    import handoff
    stale.add_argument("--handoffs-dir", type=Path, default=handoff.HANDOFFS,
                       help="saved handoffs: questions closed unanswered since the newest are listed as rejected "
                            "(default: %(default)s)")
    answer_evidence.add_arguments(stale)
    stale.epilog = "Without --asked-in, read the appointed lead's worktree from shared state."
    user_wait = commands.add_parser(
        "user-wait", help="record a wait on the user's own action (a CLA to sign, a secret to register) with how to "
                          "check it; stale-asks reads each check now, and recording the same wait again changes nothing")
    user_wait.add_argument("--text-file", required=True, help="what the user is to do, in a UTF-8 file")
    user_wait.add_argument("--row", help="the scan row identity (PATH or ENVIRONMENT::PATH) of the lane it holds up")
    user_wait.add_argument("--started-at", help="original ISO 8601 time the wait began (default: now)")
    user_wait.add_argument("--pr-check", nargs=2, action="append", default=[], metavar=("OWNER/NAME#N", "CHECK"),
                           help="a check run on that PR that passes once the user acts, e.g. license/cla; repeat")
    user_wait.add_argument("--secret", nargs="+", action="append", default=[], metavar="NAME_THEN_REPO",
                           help="a secret name, then the OWNER/NAME of each repository that must hold it; repeat")
    user_wait.add_argument("--check-command", action="append", default=[], metavar="COMMAND",
                           help="trusted read-only /bin/sh command; run on every stale-asks in this workspace, "
                                f"exit 0 means done, timeout {GH_TIMEOUT}s; repeat, all checks must pass")
    user_wait_close = commands.add_parser("user-wait-close", help="close a user wait once its result is seen")
    user_wait_close.add_argument("--id", required=True)
    user_wait_close.add_argument("--evidence-file", required=True)
    user_wait_close.add_argument("--closed-at", help="original ISO 8601 time when importing a closure")
    request_open = commands.add_parser("request-open", help="record a user's request and optional assigned lane")
    request_open.add_argument("--original-file", required=True)
    request_open.add_argument("--symptom-file", required=True)
    request_open.add_argument("--owner", help="assigned scan row identity (PATH or ENVIRONMENT::PATH)")
    request_open.add_argument("--opened-at", help="original ISO 8601 time when importing a request")
    request_assign = commands.add_parser("request-assign", help="replace the lane responsible for an open request")
    request_assign.add_argument("--id", required=True)
    request_assign.add_argument("--owner", required=True,
                                help="assigned scan row identity (PATH or ENVIRONMENT::PATH)")
    request_close = commands.add_parser("request-close", help="close after the lead verifies the symptom is gone")
    request_close.add_argument("--id", required=True)
    request_close.add_argument("--evidence-file", required=True)
    request_close.add_argument("--closed-at", help="original ISO 8601 time when importing a closure")
    left_now = commands.add_parser("left-now", help="check if a left row still has the saved final message")
    left_now.add_argument("--row", required=True)
    left_now.add_argument("--final-message-file", required=True)
    leave = commands.add_parser("leave", help="remember a row the user chose to leave")
    leave.add_argument("--row", required=True)
    leave.add_argument("--final-message-file", required=True)
    asked = commands.add_parser(
        "asked", help="record the exact question before presenting it; for each issue it names, print the PRs that "
                      "close or name it merged after what the question rests on (merged_after_basis)")
    asked.add_argument("--row", required=True, help="a scan row identity, unique worktree name, or repository/name")
    asked.add_argument("--from", dest="from_file", metavar="SCAN_JSON",
                       help="resolve worktree names using a saved scan" + SAVED_SCAN_DEFAULT)
    asked.add_argument("--decision", required=True, help="stable subject and action, e.g. merge:PR#10")
    asked.add_argument("--final-message-file", required=True)
    asked.add_argument("--question-file", required=True)
    asked.add_argument("--header", help="the AskUserQuestion header, for matching a question before it opens")
    asked.add_argument("--asked-at", help="original ISO 8601 time when importing a question")
    asked.add_argument("--session", help="the session that put it, when importing a question another session put "
                                         "(an unrecorded question's session in pending); default: this one")
    asked.add_argument("--covers", action="append", default=[], metavar="KEY",
                       help="a lead decision key this question covers; repeat per key")
    asked_many = commands.add_parser(
        "asked-many", help='record several questions from JSON Lines of {"decision", "question", "asked_at"?, '
                           '"covers"?: [KEY, ...], "session"?} with either "ask": ID or ID:N (ID may be its first '
                           '8 or more characters; N selects one question), whose lane and text become the row and final message, or "row" and '
                           '"final_message"; every line is checked first, and a wrong one writes nothing. A line '
                           'whose #numbers are all CLOSED is not recorded: each is named after the output '
                           '(記録しなかった: 行 N), and the exit code is 2. A line bound to an open ask is still recorded')
    asked_many.add_argument("--file", type=Path, help="UTF-8 JSON Lines file (default: standard input)")
    asked_many.add_argument("--summary", action="store_true", help="print one ID and decision key per recorded question")
    asked_many.add_argument("--from", dest="from_file", metavar="SCAN_JSON",
                            help="the rows scan_sessions.py printed as JSON, where an ask's worktree (and its tab, "
                                 "when the same path is on two Macs) finds its row; needed for an \"ask\" line"
                                 + SAVED_SCAN_DEFAULT)
    answered = commands.add_parser(
        "answered", help="record the user's answer before acting on it; name the later asks of the lane that withdrew "
                         "the question's ask, or name it while repeating the question or its header, "
                         "or without questions of their own (reissued_by), to check the answer still fits")
    which = answered.add_mutually_exclusive_group(required=True)
    which.add_argument("--id")
    which.add_argument("--decision", metavar="KEY",
                       help="the asked --decision of the one open question asked under it (else of the only "
                            "question asked under it); several open ones are refused with their ids")
    answered.add_argument("--answer-file", required=True,
                          help=f"the exact answer; {ANSWERED_AT} in it becomes the recorded time (JST HH:MM), and "
                               f"without it a time of day {ANSWER_CLOCK_SLACK}+ minutes off that time is refused")
    answered.add_argument("--answered-at", help="original ISO 8601 time when importing an answer")
    answered.add_argument("--replace-reason-file",
                          help="replace a different recorded answer with this checked one, keeping the earlier "
                               "answer, its time and tab under `replaced` with this file's reason")
    answered_many = commands.add_parser(
        "answered-many", help='record several answers from JSON Lines of {"answer", "answered_at"?, '
                              '"replace_reason"?} with either "id" or "decision" (as answered --decision), the answer '
                              'checked as answered --answer-file is; every line is checked first, and a wrong one '
                              'writes nothing')
    answered_many.add_argument("--file", type=Path, help="UTF-8 JSON Lines file (default: standard input)")
    answered_many.add_argument("--skip-recorded", action="store_true",
                                help="report existing answers and record the other lines; explicit replacements still apply")
    withdraw = commands.add_parser("withdraw", help="close an unanswered question with a reason, without a user's answer")
    which = withdraw.add_mutually_exclusive_group(required=True)
    which.add_argument("--id")
    which.add_argument("--decision", metavar="KEY", help="decision key as in answered --decision")
    withdraw.add_argument("--reason-file", required=True)
    withdraw.add_argument("--replaced-by", metavar="ID|KEY", help="the existing question that replaces this one")
    presented = commands.add_parser(
        "presented", help="record an item the hourly report listed for the user; pending and stale-asks show it as "
                          f"{PRESENTED} until an answer or a lead decision under its key after its first listing, "
                          "or presented-close; listing a key not yet settled again keeps its first since and listing "
                          "time. A user: item with --owner lists the done and info its owner sent after --since as "
                          "waiting_reports (解消の候補 in --summary). A key naming an inbox ask (by its text or a "
                          "handoff) that another unsettled presented key names is refused with that key, or as answered; "
                          "an open row: key listed again with a newer last-message --since (read from the scan) closes the "
                          "earlier wait and keeps it under `replaced`; an older one is refused")
    presented.add_argument("--key", required=True,
                           help="the decision key an answer or lead decision would use, e.g. merge:OWNER/NAME#N")
    presented.add_argument("--text-file", help="the item as the report put it, in a UTF-8 file (default for a key "
                           "naming an inbox ask: the ask's question)")
    presented.add_argument("--since", required=True, help="ISO 8601 time with offset the item began waiting")
    presented.add_argument("--link", help="the issue, PR, or ticket URL the report linked")
    presented.add_argument("--owner", help="the row identity, unique worktree name, or repository/name of the owner")
    presented.add_argument("--from", dest="from_file", metavar="SCAN_JSON",
                           help="resolve worktree names using a saved scan" + SAVED_SCAN_DEFAULT)
    presented.add_argument("--decisions-file", type=Path, default=lead_decisions.DEFAULT_LOG,
                           help="the lead's decision log, read to tell a settled key from an open one")
    presented_many = commands.add_parser("presented-many", help="validate and record a batch of presented items",
                                         description="Validate each row before saving the batch. Print the stored "
                                         "IDs and the state JSON path or the board DB path in db-only mode.")
    presented_many.add_argument("--file", type=Path, help="JSON Lines with key, since, text (optional for an inbox "
                                "ask), and optional link and owner (default: standard input)")
    presented_many.add_argument("--from", dest="from_file", metavar="SCAN_JSON",
                                help="resolve owner rows" + SAVED_SCAN_DEFAULT)
    presented_many.add_argument("--decisions-file", type=Path, default=lead_decisions.DEFAULT_LOG)
    presented_close = commands.add_parser(
        "presented-close", help="close a presented item that its lane started or that no answer or decision settles")
    presented_close.add_argument("--key", required=True)
    presented_close.add_argument("--evidence-file", required=True)
    promise = commands.add_parser("promise", help="remember when one lane's result should go to another")
    promise.add_argument("--from-row", required=True)
    promise.add_argument("--to-row", required=True)
    promise.add_argument("--condition", required=True)
    promise.add_argument("--task", required=True)
    promise.add_argument("--not-before", type=date.fromisoformat, metavar="YYYY-MM-DD",
                         help="the JST day the task may first go out; before it, pending shows the promise as "
                              "期限前（M/D） and the scan keeps its destination open without counting it stalled")
    delivered = commands.add_parser("delivered", help="mark a promised task sent to its lane")
    delivered.add_argument("--id", required=True)
    delivered.add_argument("--delivery", required=True, choices=("queued", "turn_started"))
    comment = commands.add_parser(
        "comment", help="write this workspace's Orca comment from the state: 「要判断: 」 and the first line of each "
                        "question asked here still open, then the run's line; exit 1 when Orca does not take it")
    comment.add_argument("--result", help="what this run did: the run's line becomes 「HH:MM の定時: RESULT」, HH:MM "
                                          "the local time this Claude Code session started; without it the saved "
                                          "line stays")
    for command in (asked, asked_many, presented, presented_many):
        command.add_argument("--reads-dir", type=Path, default=DEFAULT_READS,
                             help="the hourly_read.py --output-root searched when --from is omitted "
                                  "(default: %(default)s)")
    for command in (asked, asked_many):
        command.add_argument("--comment", action=argparse.BooleanOptionalAction,
                             help="write the asking workspace's Orca comment as `comment` does (default: in the "
                                  "workspace of the hourly triage automation, read from an Orca tab)")
    for command in (asked, asked_many, answered, answered_many, withdraw, comment):
        command.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"),
                             help="Orca CLI that writes the comment (default: $ORCA_CLI_COMMAND or orca); answered "
                                  "and withdraw rewrite the comment of the workspace the question was asked in, "
                                  "once this script has written it")
    for command in (answered, answered_many):
        command.add_argument("--send", type=Path,
                             help="send executable for automatic answer delivery (default: $ORCA_BRIEFS_BIN/send)")
    for command in commands.choices.values():
        command.add_argument("--json", action="store_true", help="print JSON (the default output format)")
    args = parser.parse_args(argv)
    path = Path(args.state_file).expanduser()
    if args.action == "waiting-list":
        try:
            source, destination = args.from_file.expanduser(), args.out.expanduser()
            rows = json.loads(source.read_text(encoding="utf-8"))
            if not isinstance(rows, list) or not all(isinstance(row, dict) and "state" in row for row in rows):
                raise ValueError("expected a stale-asks JSON array")
            if destination.exists() and source.samefile(destination):
                raise ValueError("--out must differ from --from")
            print(waiting_list(rows, destination))
            return 0
        except READ_ERRORS as error:
            print(f"hourly state: {error}", file=sys.stderr)
            return 1
    if args.action == "stale-asks":
        try:
            data = read(path)
            if not args.asked_in and (lead := appointed_lead(data)):
                args.asked_in = [lead]
            rows = scan_sessions.with_verdicts(scan_sessions.saved_rows(args.from_file),
                                               scan_sessions.absorb_verdicts(args.verdicts, write=False))
            entries = inbox_read.inbox_entries(inbox_read.paths()[0])
            answers_log = inbox_read.answers_path()
            closed = inbox_read.answered_ids(answers_log) | inbox_read.withdrawal_times(entries).keys()
            failed = inbox_read.undelivered_answers(entries, closed)
            failed_refs = {ref for delivery in failed for ref in delivery.asks}
            open_ids = frozenset(ask.report["id"] for ask in inbox_read.open_asks(entries, frozenset(closed)))
            asks = inbox_read.unanswered_asks(entries, frozenset(closed), failed)
            claims = inbox_read.read_claims(inbox_read.claims_path())
            open_keys = {key for ask in asks for key in (
                ask.report["id"], *(f"{ask.report['id']}:{number}" for number in ask.open_questions))}
            claims = {key: claim for key, claim in claims.items() if key in open_keys}
            claims = inbox_read.checked_claims(claims, datetime.now(timezone.utc), args.orca, args.claude_projects)
            decided = lead_decisions.history(lead_decisions.records(args.decisions_file.expanduser()))
            latest_handoffs: dict[str, lead_decisions.HandOff] = {}
            history = list(lead_decisions.handed_off(args.handed_off_file.expanduser()))
            for item in history:
                earlier = latest_handoffs.get(item.decision)
                if not item.ask_id and earlier and earlier.ask_id:
                    item = lead_decisions.HandOff(item.decision, item.handed_off_at, earlier.ask_id)
                latest_handoffs[item.decision] = item
            for key in decided.keys() & latest_handoffs.keys():
                if lead_decisions.decision_for_handoff(decided[key][-1].view(), True) is None:
                    del decided[key]
            evidence = lead_decisions.ask_answers(answers_log) if history else {}
            presented_answers = presented_answer_times(data, entries, answers_log, bound_asks(history))
            handed = [item for key, item in latest_handoffs.items() if key not in decided]
            since = handoff.last_sent_at(args.handoffs_dir.expanduser())
            rejected = [{**item, "worktree": worktree.name} for worktree in answer_evidence.asking_worktrees(args)
                        for item in answer_evidence.rejected_questions(answer_evidence.transcripts_of(
                            args.claude_projects.expanduser(), [worktree]), since)]
            result = stale_asks(rows, entries, open_ids, answer_evidence.from_arguments(args, answers_log),
                                datetime.now(timezone.utc), state=data, handed=handed, failed=failed,
                                bindings=ask_state.handoff_bindings((item.decision, item.ask_id) for item in history if item.ask_id),
                                claimed={ask.report["id"]: claim for ask in asks
                                         if (claim := inbox_read.ask_claim(ask, claims))},
                                decided=decided, rejected=rejected,
                                proposals=scan_sessions.ledger_proposals() if any(
                                    Path(row["path"]).name.startswith(CONSOLIDATE_PREFIX) for row in rows) else None)
            now = datetime.now(timezone.utc)
            presented = presented_now(data, {key: items[-1] for key, items in decided.items()}, now,
                                      entries, presented_answers, handoffs=bound_asks(history),
                                      closed=closed, failed=failed_refs)
            result = merge_presentations(result, presented, entries)
            missing = {item["id"]: item for item in unpresented_handoffs(
                history, data, decided, evidence, entries, now, closed=closed, failed=failed_refs)}
            for item in result:
                missed = [missing.pop(key) for key in item.get("decisions", []) if key in missing]
                if missed:
                    item["unpresented"] = [{"id": extra["id"], "handoff_count": extra["handoff_count"],
                                            "present_command": extra["present_command"]} for extra in missed]
            stalled = stalled_spawns(rows, data, decided, latest_handoffs, evidence, entries, now)
            result = sorted([*result, *missing.values(), *user_waits_now(data, now), *stalled],
                            key=lambda item: -item["age_minutes"])
            presented_resolutions(result, data, args.claude_projects.expanduser(), path, entries, rows)
            result = fold_settled_rows(result, rows)
            result, excluded = exclude_handoffs(
                result, rows, no_handoff_decisions({key: items[-1] for key, items in decided.items()}), entries)
            unseen: set[str] = set()
            if lead := appointed_lead(data):
                try:
                    unseen = {item["id"] for item in handoff.lead_unseen_asks(args.claude_projects.expanduser(),
                                                                              str(lead), args.orca)}
                except (*READ_ERRORS, LookupError) as error:
                    print(f"hourly state: 指揮が未読の ask を確かめていない: {error}", file=sys.stderr)
            for item in result:
                if (item.get("ask") or {}).get("id") in unseen:
                    item["lead_unseen"] = True
            identities = {item["row"] for item in result if item.get("row")}
            prs = row_prs([row for row in rows if scan_sessions.row_identity(row) in identities])
            for item in result:
                item["pr"] = prs.get(item.get("row"), {"state": None, "head": None, "updatedAt": None})
            with_issue_states(result)
            result.extend(excluded)
        except (*READ_ERRORS, sqlite3.Error) as error:
            print(f"hourly state: {error}", file=sys.stderr)
            return 1
        try:
            if args.summary:
                print(summary(result, datetime.now(timezone.utc)))
            else:
                json_output.emit(result, args.out)
        except OSError as error:
            print(f"hourly state: {error}", file=sys.stderr)
            return 1
        return 0
    try:
        if args.action in ("asked", "asked-many", "presented", "presented-many") and args.from_file is None:
            args.from_file = saved_scan(args.reads_dir)
        selected_rows = (scan_sessions.saved_rows(args.from_file)
                         if args.action in ("asked", "presented", "presented-many") and args.from_file is not None else None)
        if args.action == "asked":
            args.row = selected_worktree(args.row, selected_rows, "--row")
        if args.action == "presented":
            key = presentation_key(
                lead_decisions.checked_key(args.key, "--key", "複数のキーには presented-many を使ってください"))
            owner = selected_worktree(args.owner, selected_rows, "--owner") if args.owner is not None else None
            since = recorded_at(args.since)
            presentation = Presentation(key, file_text(args.text_file) if args.text_file else None, since, args.link, owner,
                                        since_basis(key, since, selected_rows))
        path.parent.mkdir(parents=True, exist_ok=True)
        live: frozenset[str] = frozenset()
        linked: frozenset[str] = frozenset()
        intake: Intake | None = None
        if args.action == "requests-needing-owner":
            # A saved scan predates the verdicts orca-row-classify wrote after it; take them as scan --from does.
            host: WorktreeHost = (SavedScan(scan_sessions.with_verdicts(
                scan_sessions.saved_rows(args.from_file), scan_sessions.absorb_verdicts(args.verdicts, write=False)))
                if args.from_file else OrcaHost(args.orca))
            live = frozenset(owner_name(value) for value in args.live_owner) | host.live_owners()
            linked = frozenset(key for key, workspace in linked_workspaces(path).items()
                               if live & {workspace, *host.identities(workspace)})
            intake = issue_intake(path, host)
        given = ((args.file.read_text(encoding="utf-8") if args.file else sys.stdin.read())
                 if args.action in ("asked-many", "answered-many", "presented-many") else "")
        notices: list[str] = []  # printed on stderr after the output
        skipped = False
        here = str(worktree())
        comment_here: bool = args.action == "comment"
        if args.action in ("asked", "asked-many"):
            comment_here = args.comment
            if comment_here is None:
                try:
                    comment_here = hourly_workspace(args.orca, here)
                except READ_ERRORS as error:
                    comment_here = False
                    notices.append(f"定時の作業場かを Orca から読めず、Orca のコメントを書いていない: {error}")
        sync_answers = args.action in ("answered", "answered-many") and path.resolve() == Path(DEFAULT_STATE).expanduser().resolve()
        delivery_lock = retro.locked(delivery_lock_path()) if sync_answers else nullcontext()
        with delivery_lock, (path.parent / (path.name + ".lock")).open("a+") as lock:
            read_only = ("show", "get", "pending", "asking", "left-now", "requests-needing-owner")
            writes = args.action not in read_only or intake is not None
            fcntl.flock(lock, fcntl.LOCK_EX if writes else fcntl.LOCK_SH)
            data = read(path)
            answer_positions: list[int | None] = [None]
            if intake is not None:
                import_issues(data, intake)
            left_matches = False
            if args.action == "left-now":
                left_matches = data["left"].get(args.row, {}).get("final_message") == file_text(args.final_message_file)
                result = {"left": left_matches}
            elif args.action == "asking":
                decided, bindings, resolved = current_decisions(data, args.decisions_file, args.handed_off_file)
                active = {**data, "questions": active_question_records(data["questions"], inbox_entries(), bindings=bindings)}
                result = [item for item in ask_state.asking(active, None, bindings) if item["id"] not in resolved]
            elif args.action == "requests-needing-owner":
                result = owner_report(data, live, intake, linked)
            elif args.action == "pending":
                workspaces = [*answer_evidence.asking_worktrees(args), worktree()]
                args.asked_in.extend(Path(item["asked_in"]) for item in data["questions"].values()
                                     if item.get("asked_in"))
                if lead := appointed_lead(data):
                    args.asked_in.append(lead)
                    if lead not in workspaces:
                        workspaces.append(lead)
                decided, bindings, resolved = current_decisions(data, args.decisions_file, lead_decisions.HANDED_OFF_LOG)
                entries = inbox_entries()
                pending_items = pending(data, decided, answer_evidence.from_arguments(args, inbox_read.answers_path()),
                                        datetime.now(timezone.utc), entries, unrecorded_questions(
                                            data, args.claude_projects.expanduser(), workspaces),
                                        bindings=bindings, resolved=resolved)
                presented_resolutions(pending_items["presented"], data, args.claude_projects.expanduser(), path, entries)
                if args.summary or args.kind or args.open_only:
                    pending_items["settled"] = [item for item in pending_items["settled"] if item["state"] != "withdrawn"]
                if args.open_only:
                    del pending_items["settled"], pending_items["left"]
                if args.kind:
                    sections = {"question": ("questions", "unrecorded_questions", "settled"), "presented": ("presented",),
                                "user_wait": ("user_waits",), "request": ("requests",), "left": ("left",)}
                    pending_items = {kind: items for kind, items in pending_items.items() if kind in sections[args.kind]}
                result = pending_items
            elif args.action in ("presented", "presented-many"):
                decisions = lead_decisions.latest(lead_decisions.records(args.decisions_file.expanduser()))
                asks = PresentedAsks.read(data)
                destination = str(write_destination(path))
                if args.action == "presented":
                    result = {**record_presentation(data, presentation, decisions, asks), "saved_to": destination}
                else:
                    rows = checked_lines(given, lambda raw: Presentation.parse(raw, selected_rows))
                    recorded = record_lines(rows, lambda item: record_presentation(data, item, decisions, asks))
                    result = {"items": recorded, "saved_to": destination}
            elif args.action == "get":
                key = presentation_key(args.id or args.item_id)
                result = next(({"id": key, **data[kind][key]} for kind in
                               ("questions", "handoffs", "requests", "user_waits", "presented", "left")
                               if key in data[kind]),
                              None)
                if result is None:
                    raise ValueError(f"unknown id: {key}")
            elif args.action == "asked-many":
                inbox = Inbox(args.from_file)
                askings = checked_lines(given, lambda raw: asking_line(raw, inbox))
                planned = [line for _, line in askings if isinstance(line, Asking)]
                if inbox.scan is not None:
                    reuse_question_rows(data, planned, inbox.rows)
                open_keys = inbox.check_claims(planned, path, args.orca)
                references = new_references(data, planned)
                result = record_lines(askings, lambda asking: record_question(
                    data, asking, references, open_asks=open_keys))
                # record_lines returned, so every line was read: the results follow the lines.
                unrecorded = [f"記録しなかった: 行 {number}（問いの #番号がすべて閉じている: " + "、".join(
                    f"{ref['repo']}#{ref['number']} {ref['state']}" for ref in item["evidence"]) + "）"
                    for (number, _), item in zip(askings, result) if item.get("recorded") is False]
                notices.extend(unrecorded)
                notices.extend(f"注意: 行 {number} の参照はすべて CLOSED です。未回答の ask {item['ask_id']} の問いを記録しました"
                               for (number, _), item in zip(askings, result) if item.get("closed_references"))
                skipped = bool(unrecorded)
            elif args.action == "answered-many":
                answerings = checked_lines(given, answering_line)
                answer_positions = [number for number, _ in answerings]
                result = record_lines(answerings, lambda answering: record_answer(
                    data, answering, skip_recorded=args.skip_recorded))
                notices.extend(f"行 {number} は回答済み {item['id']}: {item['answer']}"
                               for (number, _), item in zip(answerings, result)
                               if item.get("state") == "already_recorded")
            elif args.action == "comment":
                entry = data["comments"].setdefault(here, {"run": None})
                if args.result is not None:
                    entry["run"], why = run_line(args.result)
                    notices.extend([why] if why else [])
                view: dict[str, Any] = {"workspace": here, "comment": workspace_comment(data, here)}
                result = view
            else:
                result = data if args.action == "show" else change(data, args, selected_rows)
            items = result if isinstance(result, list) else [result]
            # A question answered or withdrawn from another tab (the lead's) rewrites the comment of the workspace it
            # was asked in, once this script writes that comment.
            commented = ([item["asked_in"] for item in items if item.get("asked_in") in data["comments"]]
                         if args.action in ("answered", "answered-many", "withdraw") else [here] if comment_here else [])
            for workspace in commented:
                data["comments"].setdefault(workspace, {"run": None})
            planned_answers = []
            save_correction = writes and sync_answers and any(item.get("replaced") for item in items)
            retry = "answered-many --skip-recorded"
            if save_correction:
                with retro.locked(inbox_read.answers_path().resolve().with_suffix(".append.lock")):
                    entries = inbox_entries()
                    sending = inbox_read.backlog_sends_in_progress(entries)
                    posted = inbox_read.posted_backlog_approvals(entries, inbox_read.withdrawal_times(entries))
                    if sending or posted:
                        bindings = ask_state.handoff_bindings((item.decision, item.ask_id) for item in
                                                              lead_decisions.handed_off(lead_decisions.HANDED_OFF_LOG.expanduser()) if item.ask_id)
                        for item in items:
                            for ident, parts in ask_state.references(item, entries, bindings=bindings):
                                for part in parts or (None,):
                                    ref = f"{ident}:{part}" if part else ident
                                    if receipt := inbox_read.backlog_approval_for(posted, ref, approval_only=True):
                                        raise ValueError(f"確認 {ident} は投稿済みです（コメント ID {receipt['comment_id']}）。")
                                    if target := inbox_read.backlog_approval_for(sending, ref, approval_only=True):
                                        key, sent_review = target["key"], target["ask"]
                                        raise ValueError(f"確認 {sent_review} の送信は確定済みです。"
                                                         f"backlog-post {key} --reconcile-report {sent_review} で投稿結果を照合してください。")
                    save(path, data)
            if sync_answers:
                import answer_sync
                try:
                    planned_answers = answer_sync.hourly_answers(list(zip(answer_positions, items, strict=True)))
                except OSError as error:
                    if save_correction:
                        raise ValueError(f"定時の訂正は保存済みです。{retry} で回答ログに再同期してください。{error}") from error
                    raise
                entries = inbox_entries()
                claude_only = {row["id"] for row in entries if inbox_read.backlog_confirmation_pair(row)}
                planned_answers = [answer for answer in planned_answers if answer.how == inbox_read.HOURLY_CORRECTION
                                   or not any(ref.partition(":")[0] in claude_only for ref in answer.ids)]
            if writes and not save_correction:
                save(path, data)
            for answer in planned_answers:
                try:
                    inbox_read.record_answers(inbox_read.answers_path(), answer.ids, answer.how, answer.answer,
                                              at=answer.at, sender=answer.sender)
                except OSError as error:
                    label = f"行 {answer.line}、" if answer.line is not None else ""
                    raise ValueError(f"定時の state は保存済みです。inbox の {', '.join(answer.ids)} に追記できません。"
                                     f"{label}質問 ID {answer.question} を指定し、hourly_state.py {retry} で再実行してください。"
                                     f"{error}") from error
            if sync_answers:
                answer_sync.update_corrected_keys(items, data["questions"].values())
            for workspace in dict.fromkeys(commented):
                if why := write_comment(args.orca, workspace, workspace_comment(data, workspace)):
                    if args.action == "comment":
                        raise ValueError(why)
                    notices.append(why + "。記録は済んでいる。その作業場で hourly_state.py comment を実行して書き直す")
        if args.action == "pending":
            suppressions = no_handoff_decisions(decided)
            waiting_sections = pending_items.keys() & {"questions", "presented"}
            if suppressions and waiting_sections:
                owners = {handoff_owner(item) for kind in waiting_sections for item in pending_items[kind]}
                rows = (scan_sessions.saved_rows(args.from_file) if args.from_file else
                        [row for identity in suppressions.keys() & owners
                         if (row := live_handoff_row(identity, args.orca, args.claude_projects)) is not None])
                excluded = []
                for kind in sorted(waiting_sections):
                    pending_items[kind], hidden = exclude_handoffs(pending_items[kind], rows, suppressions, entries,
                                                                  resolve_aliases=bool(args.from_file))
                    excluded.extend(hidden)
                if excluded:
                    pending_items[NO_HANDOFF] = excluded
        if args.action in ("asked", "asked-many"):
            notices[:0] = [f"注意: {found['issue']} を閉じる・名指しする PR が、問いの根拠（{found['since'] or '時刻不明'}）"
                           "の後に merge されています: " + "、".join(f"{pr['pr']} {pr['merged_at']}" for pr in found["prs"])
                           + "。問いがまだ成り立つかを確かめてから伺ってください"
                           for item in items for found in item.get("merged_after_basis") or []]
        if args.action in ("answered", "answered-many"):
            if sync_answers:
                send_bin = args.send.expanduser() if getattr(args, "send", None) is not None else default_send_bin()
                deliver_answered_asks(items, data, path, send_bin, notices)
            notices.extend(reissue_notices(items))
        if args.action in ("asked", "asked-many", "answered", "answered-many"):
            for item in items:
                if item.get("withdrawn_at"):
                    skipped = True
                    notices.append(f"記録しなかった: 既存 {item['id']}（取り下げ済み）"
                                   + (f"。置き換え先: {item['replaced_by']}" if item.get("replaced_by") else ""))
    except (*READ_ERRORS, CommitmentWriteError) as error:
        key = getattr(args, "key", None) or getattr(args, "id", None) or getattr(args, "decision", None)
        print(f"hourly state: {args.action}{f' {key}' if key else ''}: {error}", file=sys.stderr)
        return 1
    if args.action == "asking" and args.summary and isinstance(result, list):
        for item in result:
            print(f"伺い中 {item['by']}（{item['at']}）行 {item['row']} | 鍵 {', '.join(item['keys'])} | {item['question']}")
    elif args.action == "pending" and args.summary and isinstance(result, dict):
        now = datetime.now(timezone.utc)
        if lines := "\n".join(line for kind, items in pending_items.items() if (line := summary(items, now, kind))):
            print(lines)
    elif args.action == "requests-needing-owner" and args.summary and isinstance(result, dict):
        print(f"needs_owner {len(result['needs_owner'])} | closed_issues {len(result['closed_issues'])}")
    elif args.action == "asked-many" and args.summary and isinstance(result, list):
        for item in result:
            if item.get("id"):
                print(f"{item['id']} {item['decision']}")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.stdout.flush()
    for notice in notices:
        print(f"hourly state: {notice}", file=sys.stderr)
    return 1 if args.action == "left-now" and not left_matches else 2 if skipped else 0


if __name__ == "__main__":
    use_harness_account()
    sys.exit(main())
