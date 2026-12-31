#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Record the lead's answers to questions an hourly triage run handed off, and list the open ones.

The lead never types into a scheduled triage tab, so it appends each answer here with `record`,
or several at once with `record-many` (JSON Lines of {"decision", "answer", "decided_at"?, "value"?}:
every line is checked first, and nothing is written while one is wrong).
{answered_at} in an answer becomes its recorded time in JST (HH:MM), as `hourly_state.py answered` writes it;
an answer that still holds another {snake_case} placeholder is refused.
An answer on an Asana 99 item (asana:<item>:<owner/repo>#<number>) may carry the value it puts
there, which asana99_status.py compares with Asana: true or false for complete, an Asana user gid
for assignee, an option name for priority, review-state and pr-state. No other key takes a value.
Every hourly run reads the log, drops answered questions from its handoff, and follows the answers.
Records are only appended; a later record for the same decision replaces the earlier answer, and
`show --history` also prints the answers it replaced, with their times. `record` and `record-many`
warn on stderr, and still record, when a text that only says the answer was passed on
(「中継済み（…）」) replaces an answer.
handoff.py appends each key it hands off to a second log; `handed_off` reads it, so a tool that
writes what a question decides (asana_pr.py) can hold the write while the key has no answer.
`unanswered` prints open keys and settled keys with their answer records. Open keys carry their
first and last hand-off times and count; a bound inbox ask's answer also settles a key.
For a key naming PRs or issues (`merge:owner/repo#12+#14`, `spawn:owner/repo#159`) it adds each one's
type, state, updatedAt, whether it was updated after that hand-off, named inbox reports, and values
from --asana-status when given; an issue also names the Orca worktrees working on it.
GitHub is read with one query per repository, and Orca once, only when a key names an issue. `show --match` and `--since-last-handoff` print
one line per matching answer, newest first in JST, marking remove keys whose paths still exist; a line cuts
its answer at 160 characters and then says 「…（続きは --json）」, and `--json` prints those answers whole.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import sys
from typing import Protocol
import uuid

import inbox_read
import ask_state
from commitment_store import CommitmentWriteError, read_lines, writing
from harness_github import use_harness_account

DEFAULT_LOG = Path(os.environ.get("TRIAGE_LEAD_DECISIONS", "~/.cache/orca-session-triage/lead-decisions.jsonl"))
HANDED_OFF_LOG = Path(os.environ.get("TRIAGE_HANDED_OFF", "~/.cache/orca-session-triage/handed-off.jsonl"))
NO_HANDOFF_PREFIX = "no-handoff:"
# A PR a decision key names: `owner/repo#12`, or several of one repository as `owner/repo#12+#14`.
PR_REFS = re.compile(r"(?P<repo>[A-Za-z0-9-]+/[A-Za-z0-9._-]+)#(?P<numbers>\d+(?:\+#?\d+)*)")
REMOVAL_KEYS = ("after", "discard", "compose_down", "archive_path", "approve", "restore_nested")


def removal_worktree_path(key: str) -> Path | None:
    if not key.startswith("remove:"):
        return None
    path = Path(key.removeprefix("remove:"))
    if not path.is_absolute():
        path = Path(str(path).partition("::")[2])
    return path if path.is_absolute() else None
DISCARD_IN_ANSWER = re.compile(
    r"(?<![\w/])(?:`([^`\n]+)`|([\w./-]*[./][\w./-]+))\s*(?:は|を)\s*捨て(?:て|る|、)")
ANSWER_KEYS = frozenset(("decision", "answer", "decided_at", "value", *REMOVAL_KEYS))
# The one removal condition: the worktree goes once that PR merged.
PR_MERGED = re.compile(r"pr-merged:https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/pull/(?P<number>\d+)")
ASANA_ITEM = re.compile(r"asana:(?P<item>complete|priority|assignee|review-state|pr-state):")
JST = timezone(timedelta(hours=9))
EXCERPT = 160
CUT = "…（続きは --json）"
# A record that only says an answer was passed on decides nothing: on 2026-11-06 「中継済み（12:2x send
# montly-report）」 hid 「1,000 万円のまま」, recorded under the same key the hour before.
DELIVERY_ONLY = re.compile(r"(?:(?:中継|送達|送信|転送)済み|中継した|送った|伝えた)(?:[（(][^）)]*[）)])?[。.]?")
PLACEHOLDER = re.compile(r"(?<![$@{])\{[a-z][a-z0-9]*(?:_[a-z0-9]+)+\}(?!\})")


@dataclass(frozen=True)
class PullRequest:
    repo: str
    number: int


@dataclass(frozen=True)
class RemovalTerms:
    """What a remove: answer waits for before the worktree goes, and what goes with it first."""
    after: str | None = None  # pr-merged:<PR URL>
    discard: tuple[str, ...] = ()  # files inside the worktree, relative to it
    compose_down: bool = False  # docker compose -p <project> down -v for each project the check lists
    archive_path: tuple[str, ...] = ()
    approve: bool = False
    restore_nested: tuple[str, ...] = ()

    @classmethod
    def checked(cls, decision: str, after: object, discard: object, compose_down: object, *,
                archive_path: object = (), approve: object = False, restore_nested: object = ()) -> RemovalTerms | None:
        """The terms an answer gives, or None without any; ValueError says why its key or a value cannot hold them."""
        if not isinstance(approve, bool):
            raise ValueError("approve must be true or false")
        if not isinstance(archive_path, (list, tuple)) or not all(
                isinstance(path, str) and inside(path)
                and all(part.casefold() != ".git" for part in PurePosixPath(path.strip()).parts)
                for path in archive_path):
            raise ValueError("each archive_path must name a relative path inside the worktree, outside .git")
        if not isinstance(restore_nested, (list, tuple)) or not all(
                isinstance(path, str) and inside(path)
                and all(part.casefold() != ".git" for part in PurePosixPath(path.strip()).parts)
                for path in restore_nested):
            raise ValueError("each restore_nested path must name a nested repository relative to the worktree, outside .git")
        if after is None and not discard and compose_down is False and not archive_path and not approve and not restore_nested:
            return None
        if not decision.startswith("remove:"):
            raise ValueError("removal approval, conditions and cleanup go only with a remove: key")
        if restore_nested and removal_worktree_path(decision) is None:
            raise ValueError("--restore-nested requires a worktree's absolute path in the remove: key")
        if approve and after is not None:
            raise ValueError("approve is for removal without conditions")
        if after is not None and not (isinstance(after, str) and PR_MERGED.fullmatch(after.strip())):
            raise ValueError("after must be pr-merged:https://github.com/<owner>/<repo>/pull/<number>")
        if not isinstance(discard, (list, tuple)) or not all(isinstance(path, str) and inside(path) for path in discard):
            raise ValueError("each discard path must be a relative path inside the worktree, such as .env")
        if not isinstance(compose_down, bool):
            raise ValueError("compose_down must be true or false")
        return cls(after.strip() if isinstance(after, str) else None, tuple(path.strip() for path in discard),
                   compose_down, tuple(path.strip() for path in archive_path), approve,
                   tuple(path.strip() for path in restore_nested))

    @classmethod
    def stored(cls, value: object) -> RemovalTerms | None:
        if not isinstance(value, dict):
            return None
        return cls(value.get("after"), tuple(value.get("discard") or ()), value.get("compose_down") is True,
                   tuple(value.get("archive_path") or ()), value.get("approve") is True,
                   tuple(value.get("restore_nested") or ()))

    def pull_request(self) -> PullRequest | None:
        """The PR whose merge `after` waits for."""
        found = PR_MERGED.fullmatch(self.after or "")
        return PullRequest(found["repo"], int(found["number"])) if found else None


def inside(path: str) -> bool:
    """A relative path that stays inside the directory it is relative to and names something in it."""
    parts = PurePosixPath(path.strip()).parts
    return bool(parts) and not PurePosixPath(path.strip()).is_absolute() and ".." not in parts and parts != (".",)


@dataclass(frozen=True)
class Decision:
    id: str
    decision: str
    answer: str
    decided_at: str
    value: str | bool | None = None  # what an answer on an Asana 99 item puts there (answer_value)
    removal: RemovalTerms | None = None  # a remove: answer's condition and cleanup
    from_ask: bool | None = False
    sender: dict[str, str | None] | None = None
    untimed_answer: str | None = field(default=None, compare=False, repr=False)

    @classmethod
    def parse(cls, raw: str, where: str) -> Decision:
        try:
            item = json.loads(raw)
            return cls(id=str(item["id"]), decision=str(item["decision"]), answer=str(item["answer"]),
                       decided_at=str(item["decided_at"]), value=item.get("value"),
                       removal=RemovalTerms.stored(item.get("removal")),
                       from_ask=None if item.get("from_ask") is None else item["from_ask"] is True,
                       sender=item.get("sender"))
        except (ValueError, TypeError, KeyError) as error:
            raise ValueError(f"damaged decision record at {where}: {error}") from error

    def view(self) -> dict:
        """The decision view omits absent removal terms and nonautomatic provenance."""
        found = asdict(self)
        del found["untimed_answer"]
        if self.removal is None:
            del found["removal"]
        else:
            for key in ("archive_path", "approve", "restore_nested"):
                if not found["removal"][key]:
                    del found["removal"][key]
        if not self.from_ask:
            del found["from_ask"]
        if self.sender is None:
            del found["sender"]
        return found


@dataclass(frozen=True)
class HandOff:
    decision: str
    handed_off_at: str
    ask_id: str | None = None

    @classmethod
    def parse(cls, raw: str, where: str) -> HandOff:
        try:
            item = json.loads(raw)
            return cls(decision=str(item["decision"]), handed_off_at=str(item["handed_off_at"]),
                       ask_id=item.get("ask_id"))
        except (ValueError, TypeError, KeyError) as error:
            raise ValueError(f"damaged handoff record at {where}: {error}") from error

    @classmethod
    def now(cls, decision: str, ask_id: str | None = None) -> HandOff:
        return cls(decision=decision, handed_off_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   ask_id=ask_id)


@dataclass(frozen=True)
class PrState:
    state: str | None
    updated_at: str | None
    head: str | None = None
    type: str | None = None  # "issue" or "pr" when read with include_issues
    closing_prs: frozenset[int] = frozenset()  # an issue's PRs that close it
    closed_at: str | None = None


ITEM_TYPES = {"Issue": "issue", "PullRequest": "pr"}


class PrStates(Protocol):
    """The state and last update of some PRs of one repository, by number; None when it cannot be read."""

    def __call__(self, repo: str, numbers: list[int], /) -> Mapping[int, PrState] | None: ...


class IssueWorkers(Protocol):
    """The worktrees working on an issue: linked to it, or to a PR that closes it; None when they cannot be read."""

    def __call__(self, repo: str, number: int, closing_prs: frozenset[int], /) -> list[str] | None: ...


@dataclass(frozen=True)
class BadLine:
    number: int
    reason: str


def checked_key(value: str, option: str, retry: str) -> str:
    if not value.strip():
        raise ValueError(f"{option} must not be empty")
    if any(char.isspace() for char in value):
        raise ValueError(f"{option} に空白を含むキーが渡されました: {value!r}。"
                         f"zsh は変数を単語に分割しません。{retry}")
    return value


def decided_at(value: str | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"the time {value} needs a timezone offset")
    return parsed.isoformat()


def answer_value(decision: str, value: object) -> str | bool | None:
    """The value an answer puts in its Asana 99 item; ValueError says why the item cannot hold it."""
    if value is None:
        return None
    match = ASANA_ITEM.match(decision)
    if not match:
        raise ValueError("a value goes only with an answer on an Asana item (asana:<item>:<owner/repo>#<number>)")
    item = match["item"]
    if item == "complete":
        if isinstance(value, bool) or value in ("true", "false"):
            return value if isinstance(value, bool) else value == "true"
        raise ValueError("the value of an asana:complete: answer must be true or false")
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        raise ValueError(f"the value of an asana:{item}: answer must be non-empty text")
    if item == "assignee" and not text.isdigit():
        raise ValueError("the value of an asana:assignee: answer must be an Asana user gid")
    return text


def lines(log: Path) -> Iterator[tuple[str, str]]:
    """Each non-empty line of an append-only log, with its place for error messages."""
    with log.open(encoding="utf-8") if log.exists() else nullcontext() as stream:
        if stream is not None:
            fcntl.flock(stream, fcntl.LOCK_SH)
        read = "".join(read_lines(log)).split("\n")
    yield from ((raw, f"{log}:{number}") for number, raw in enumerate(read, start=1) if raw.strip())


def records(log: Path) -> Iterator[Decision]:
    yield from (Decision.parse(raw, where) for raw, where in lines(log))


def handed_off(log: Path) -> Iterator[HandOff]:
    yield from (HandOff.parse(raw, where) for raw, where in lines(log))


def latest(decisions: Iterable[Decision]) -> dict[str, Decision]:
    return {item.decision: item for item in decisions}


def history(decisions: Iterable[Decision]) -> dict[str, list[Decision]]:
    """Every record of each key in log order: the last is its answer, the earlier ones the answers it replaced."""
    found: dict[str, list[Decision]] = {}
    for item in decisions:
        found.setdefault(item.decision, []).append(item)
    return found


def delivery_only(answer: str) -> bool:
    return DELIVERY_ONLY.fullmatch(" ".join(answer.split())) is not None


def substance(items: list[Decision]) -> Decision:
    """A key's newest record that decides something, past later ones that only say it was passed on."""
    return next((item for item in reversed(items) if not delivery_only(item.answer)), items[-1])


def hidden_answers(known: dict[str, list[Decision]], entries: Iterable[Decision]) -> list[str]:
    """A warning for each entry that only says an answer was passed on, replacing that answer of its key."""
    warnings = []
    for entry in entries:
        earlier = known.setdefault(entry.decision, [])
        if delivery_only(entry.answer) and earlier and not delivery_only((answer := substance(earlier)).answer):
            warnings.append(f"lead decisions: warning: {entry.decision}: {entry.answer!r} only says the answer was "
                            f"passed on, and replaces the answer of {answer.decided_at}: "
                            f"{' '.join(answer.answer.split())[:EXCERPT]} (`show --history` still prints it)")
        earlier.append(entry)
    return warnings


@contextmanager
def decision_lock(log: Path, *, exclusive: bool = False) -> Generator[None, None, None]:
    log.parent.mkdir(parents=True, exist_ok=True)
    canonical = log.resolve()
    lock_path = canonical.with_name(canonical.name + ".lock")
    with lock_path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield


@contextmanager
def appending(log: Path) -> Generator[Callable[..., None], None, None]:
    """Serialize decision updates so an explicit decision can supersede automatic answers."""

    def write(*entries: Decision | HandOff) -> None:
        lines = [json.dumps({**entry.view(), "from_ask": entry.from_ask} if isinstance(entry, Decision) else asdict(entry),
                            ensure_ascii=False) + "\n" for entry in entries]
        with writing(log, lines=lines) as write_file:
            if write_file:
                with log.open("a", encoding="utf-8") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX)
                    stream.writelines(lines)
                    stream.flush()

    with decision_lock(log, exclusive=True):
        yield write


def append(log: Path, *entries: Decision | HandOff) -> None:
    with appending(log) as write:
        write(*entries)


def non_empty(path: Path) -> str:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"empty answer file: {path}")
    return text


def stamped(answer: str, at: str) -> str:
    """The answer with {answered_at} as its recorded time `at` in JST, as `hourly_state.py answered` writes it;
    ValueError names a {snake_case} placeholder still in it.
    Other times of day in the text are not checked against `at`: a lead's answer cites the times of earlier events."""
    import hourly_state

    text = hourly_state.stamped_answer(answer, at) if hourly_state.ANSWERED_AT in answer else answer
    if left := list(dict.fromkeys(PLACEHOLDER.findall(text))):
        raise ValueError(f"the answer keeps the placeholder {', '.join(left)}: only {hourly_state.ANSWERED_AT} is "
                         "filled in (with the recorded time, JST HH:MM); write the text itself in place of the others")
    return text


def answer_line(raw: str) -> Decision:
    """A `record-many` line as the record to append; ValueError says what is wrong with it."""
    try:
        item = json.loads(raw)
    except ValueError as error:
        raise ValueError(f"not JSON: {error}") from error
    if not isinstance(item, dict):
        raise ValueError("not a JSON object")
    unknown = sorted(set(item) - ANSWER_KEYS)
    if unknown:
        raise ValueError("unknown keys: " + ", ".join(unknown))
    texts = {key: item.get(key) for key in ("decision", "answer")}
    empty = [key for key, value in texts.items() if not isinstance(value, str) or not value.strip()]
    if empty:
        raise ValueError(" and ".join(empty) + " must be non-empty text")
    when = item.get("decided_at")
    if when is not None and not isinstance(when, str):
        raise ValueError("decided_at must be an ISO 8601 time with its timezone offset")
    decision, at = str(texts["decision"]).strip(), decided_at(when)
    return Decision(id=uuid.uuid4().hex, decision=decision, answer=stamped(str(texts["answer"]).strip(), at),
                    untimed_answer=str(texts["answer"]).strip() if when is None else None,
                    decided_at=at, value=answer_value(decision, item.get("value")),
                    removal=RemovalTerms.checked(decision, item.get("after"), item.get("discard", []),
                                                 item.get("compose_down", False),
                                                 archive_path=item.get("archive_path", []), approve=item.get("approve", False),
                                                 restore_nested=item.get("restore_nested", [])),
                    sender={**inbox_read.answer_sender(), "handle": os.environ.get("ORCA_TERMINAL_HANDLE")})


def checked_line(number: int, raw: str) -> Decision | BadLine:
    try:
        return answer_line(raw)
    except ValueError as error:
        return BadLine(number, str(error))


def answers(text: str) -> tuple[list[Decision], list[BadLine]]:
    """The records JSON Lines give, and every line that cannot be one (blank lines are skipped)."""
    checked = [checked_line(number, raw) for number, raw in enumerate(text.split("\n"), start=1) if raw.strip()]
    return ([item for item in checked if isinstance(item, Decision)],
            [item for item in checked if isinstance(item, BadLine)])


def pull_requests(key: str) -> list[PullRequest]:
    return [PullRequest(match["repo"], int(number)) for match in PR_REFS.finditer(key)
            for number in re.findall(r"\d+", match["numbers"])]


def github_pr_states(repo: str, numbers: list[int], *, include_issues: bool = False) -> Mapping[int, PrState] | None:
    """PrStates read from GitHub with scan_sessions' query, one GraphQL query per GRAPHQL_CHUNK PRs.

    A repository gh cannot read gives None, and scan_sessions names it on stderr; a number GitHub has no
    PR for (an issue, or a typo in the key) is left out and named on stderr. With include_issues, issues are
    read too, with their type and the PRs that close them.
    """
    # Imported here: tools that import this module only to read its logs (asana_pr.py) do not load the scan.
    import scan_sessions

    owner, _, name = repo.partition("/")
    refs: list[scan_sessions.PrRef] = [scan_sessions.Item(number) if include_issues else number for number in numbers]
    queries = [scan_sessions.pr_query(owner, name, refs[start:start + scan_sessions.GRAPHQL_CHUNK])
               for start in range(0, len(refs), scan_sessions.GRAPHQL_CHUNK)]
    read = [(scan_sessions.graphql_repository(repo, query), aliases) for query, aliases in queries]
    if any(repository is None for repository, _ in read):
        return None
    found = {(ref.number if isinstance(ref, scan_sessions.Item) else int(ref)):
             PrState(node.get("state"), node.get("updatedAt"), node.get("headRefOid"),
                     ITEM_TYPES.get(node.get("__typename") or ""), frozenset(
                         closing["number"] for closing in (node.get("closedByPullRequestsReferences") or {}).get(
                         "nodes") or [] if isinstance(closing, dict) and isinstance(closing.get("number"), int)),
                     node.get("mergedAt") or node.get("closedAt"))
             for repository, aliases in read for alias, ref in aliases.items()
             if isinstance(ref, (int, scan_sessions.Item)) and isinstance(node := (repository or {}).get(alias), dict)}
    missing = [f"#{number}" for number in numbers if number not in found]
    if missing:
        print(f"GitHub has no {'issue or ' if include_issues else ''}PR {' '.join(missing)} in {repo}, "
              "so its fields are null", file=sys.stderr)
    return found


def github_item_states(repo: str, numbers: list[int]) -> Mapping[int, PrState] | None:
    """PrStates of issues and PRs alike: a decision key's #number may name either."""
    return github_pr_states(repo, numbers, include_issues=True)


def orca_issue_workers(orca: str) -> IssueWorkers:
    """IssueWorkers from Orca's worktrees, read on the first call, as hourly_state links a checkout to an issue."""
    # Imported here: hourly_state imports this module, and only a key naming an issue needs Orca.
    import hourly_state

    read: list[list[hourly_state.Checkout] | None] = []

    def workers(repo: str, number: int, closing_prs: frozenset[int]) -> list[str] | None:
        if not read:
            try:
                read.append(hourly_state.OrcaHost(orca).checkouts())
            except hourly_state.READ_ERRORS as error:
                print(f"Orca worktrees unreadable, so issue worktrees are null: {error}", file=sys.stderr)
                read.append(None)
        if (checkouts := read[0]) is None:
            return None
        issue = hourly_state.Issue(repo=repo, number=number, title="", url="", closing_prs=closing_prs, assignees=())
        return [checkout.identity for checkout in checkouts if checkout.works_on(issue)]

    return workers


def moment(value: str | None) -> datetime | None:
    """An aware time from ISO 8601 (GitHub's trailing Z included); one without a zone is UTC."""
    try:
        parsed = datetime.fromisoformat(value or "")
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def pr_view(pr: PullRequest, states: Mapping[int, PrState] | None, handed_off_at: str,
            workers: IssueWorkers) -> dict[str, object]:
    found = (states or {}).get(pr.number)
    state, updated_at = (found.state, found.updated_at) if found else (None, None)
    updated, handed = moment(updated_at), moment(handed_off_at)
    view: dict[str, object] = {"repo": pr.repo, "number": pr.number, "type": found.type if found else None,
                               "state": state, "updatedAt": updated_at,
                               "updated_after_handoff": updated > handed if updated and handed else None}
    if found and found.type == "issue":
        view["worktrees"] = workers(pr.repo, pr.number, found.closing_prs)
    return view


def decision_reports(key: str, prs: list[PullRequest], handed_off_at: str | None,
                     entries: list[dict]) -> dict[str, list[dict]]:
    names = [key, *(f"{pr.repo}#{pr.number}" for pr in prs),
             *(f"https://github.com/{pr.repo}/pull/{pr.number}" for pr in prs)]
    pattern = re.compile(r"(?<![A-Za-z0-9_/.-])(?:" + "|".join(map(re.escape, names)) + r")(?![A-Za-z0-9_/#])")
    reports: dict[str, list[dict]] = {"before": [], "after": []}
    handed = moment(handed_off_at)
    for item in entries:
        text = str(item.get("text") or "")
        if not pattern.search(text):
            continue
        when = moment(item.get("ts"))
        side = "after" if when and handed and when >= handed else "before"
        reports[side].append({**{field: item.get(field) for field in ("id", "ts", "kind", "worktree")},
                              "text": " ".join(text.split())[:EXCERPT]})
    return reports


def ask_answers(path: Path) -> dict[str, dict]:
    """A handoff's current answer and the last delivery when its wording differs."""
    return handoff_answer_records(inbox_read.answer_entries(path))


def handoff_answer_records(rows: Iterable[dict]) -> dict[str, dict]:
    records = [row for row in rows if isinstance(row.get("id"), str)]
    current = inbox_read.current_answers(records)
    delivered = {}
    withdrawn = {}
    for record in records:
        key, how = record["id"], record.get("how")
        if how in inbox_read.DELIVERY_ANSWERS | inbox_read.LANE_ANSWERS:
            delivered[key] = record
        elif how == "triage-notify --withdraws":
            withdrawn[key] = record
    for key in withdrawn.keys() - delivered.keys():
        current[key] = withdrawn[key]
    return {key: {**answer, "delivery": delivered[key]} if key in delivered and answer != delivered[key] else answer
            for key, answer in current.items()}


def ask_answer(ask_id: str, answers: Mapping[str, dict], asks: Mapping[str, dict]) -> dict | None:
    """The answer covering an ask as open-asks reads it: a record for `<id>` (for `<id>:<n>`, also one for the whole
    ask), or one for every question of a structured ask."""
    whole_id, _, number = ask_id.partition(":")
    whole = answers.get(whole_id)
    lane_answer = (whole.get("delivery") or whole) if whole else None
    if lane_answer and lane_answer.get("how") not in inbox_read.LANE_ANSWERS:
        lane_answer = None

    def with_lane_evidence(part: dict) -> dict:
        if whole and whole.get("how") == "triage-notify --withdraws" and not genuine_answer(part):
            return whole
        if not lane_answer or genuine_answer(part):
            return part
        if part.get("how") == inbox_read.HOURLY_CORRECTION:
            return {**part, "delivery": lane_answer}
        return lane_answer

    def corrected_part(part: dict, part_key: str) -> dict:
        previous = answers.get(part_key)
        if part is whole and part.get("how") == inbox_read.HOURLY_CORRECTION and previous and genuine_answer(previous):
            return {**part, "delivery": previous.get("delivery") or previous}
        return part

    delivery = (whole.get("delivery") or whole) if whole else None
    if delivery and delivery.get("how") not in inbox_read.DELIVERY_ANSWERS:
        delivery = None
    if number:
        if not number.isdecimal():
            return None
        part = next(iter(inbox_read.answer_parts(whole_id, (int(number),), answers)), None)
        if part is not None:
            part = with_lane_evidence(corrected_part(part, ask_id))
        return {**part, "delivery": delivery} if part and delivery and not genuine_answer(part) else part
    numbers = range(1, len(inbox_read.questions_of(asks.get(whole_id) or {})) + 1)
    parts = inbox_read.answer_parts(whole_id, numbers, answers)
    if not parts or numbers and len(parts) != len(numbers):
        return None
    parts = [with_lane_evidence(corrected_part(part, f"{whole_id}:{index}"))
             for index, part in enumerate(parts, 1)]
    if not numbers or all(part is whole for part in parts):
        return whole
    return {"id": ask_id, "answers": parts, **({"delivery": delivery} if delivery else {})}


def ask_answer_for_handoff(ref: tuple[str, frozenset[int]], answers: Mapping[str, dict],
                           asks: Mapping[str, dict]) -> dict | None:
    ask, numbers = ref
    ids = [f"{ask}:{number}" for number in sorted(numbers)] if numbers else [ask]
    parts = [ask_answer(ask_id, answers, asks) for ask_id in ids]
    if any(part is None or not genuine_answer(part) for part in parts):
        return None
    return parts[0] if len(parts) == 1 else {"answers": parts}


def bound_handoff_answer(key: str, ask_id: str | None, answers: Mapping[str, dict], asks: Mapping[str, dict],
                         questions: Iterable[dict]) -> dict | None:
    if ref := ask_state.handoff_target(key, ask_id, list(asks.values()), questions):
        return ask_answer_for_handoff(ref, answers, asks)
    return ask_answer(ask_id, answers, asks) if ask_id else None


def answer_key_ref(key: str, asks: Mapping[str, dict]) -> tuple[str, frozenset[int]] | None:
    if not key.startswith("answer:"):
        return None
    source, _, _ = key.removeprefix("answer:").rpartition("::")
    ref = ask_state.reference(key, list(asks.values()))
    if not ref:
        return None
    ask = asks[ref[0]]
    lane = ask.get("worktree")
    if not lane or source not in (lane, inbox_read.source_of(ask)):
        return None
    return ref if all(0 < number <= len(inbox_read.questions_of(ask)) for number in ref[1]) else None


def handoff_resolution(key: str, decision: Decision | None, handed_off: bool, ask_id: str | None,
                       answers: Mapping[str, dict], asks: Mapping[str, dict],
                       questions: Iterable[dict]) -> dict | None:
    if found := decision_for_handoff(decision.view() if decision else None, handed_off):
        return found
    if (proof := bound_handoff_answer(key, ask_id, answers, asks, questions)) and genuine_answer(proof):
        return proof
    if ask_id or (ref := answer_key_ref(key, asks)) is None:
        return None
    original, numbers = ref
    ids = [f"{original}:{number}" for number in sorted(numbers)] if numbers else [original]
    parts = [ask_answer(key, answers, asks) for key in ids]
    opened = moment(asks[original].get("ts"))

    def confirmed(part: dict) -> bool:
        if "answers" in part:
            return bool(part["answers"]) and all(confirmed(row) for row in part["answers"])
        at = moment(part.get("ts"))
        return bool(at and (not opened or at >= opened)
                    and (genuine_answer(part) or part.get("how") == "inbox_read.py answered"))

    if all(part and confirmed(part) for part in parts):
        return parts[0] if len(parts) == 1 else {"answers": parts}
    return None


def open_handoffs(handed: Iterable[HandOff], answered: Mapping[str, Decision], read_prs: PrStates,
                  answers: Mapping[str, dict], entries: list[dict], asana: Mapping[str, object],
                  workers: IssueWorkers, decisions: list[str] | None = None,
                  state: dict | None = None) -> dict[str, list[dict]]:
    """Open keys with their hand-off history and PR facts, and settled keys with the answering record."""
    history: dict[str, list[HandOff]] = {}
    for item in handed:
        history.setdefault(item.decision, []).append(item)
    active = ask_state.active(state or {}, answered)
    keys = list(dict.fromkeys(decisions)) if decisions else list(dict.fromkeys([
        *history, *(key for item in active for key in item["keys"] if key)]))
    asks = {str(item["id"]): item for item in entries if item.get("kind") == "ask" and item.get("id")}
    ask_entries = list(asks.values())
    questions = (state or {}).get("questions", {}).values()
    settled = []
    last = {}
    bound_asks = ask_state.handoff_bindings((key, item.ask_id) for key, items in history.items()
                                           for item in items if item.ask_id)
    closed_backlog = inbox_read.superseded_backlog_asks(entries).keys() | {
        key.partition(":")[0] for key in inbox_read.withdrawal_times(entries)}
    for key in keys:
        item = history[key][-1] if key in history else None
        latest_id = binding.ask_id if (binding := bound_asks.get(key)) else None
        if ((ref := ask_state.handoff_target(key, latest_id, ask_entries, questions))
                and ref[0] in closed_backlog and inbox_read.backlog_confirmation(asks.get(ref[0], {}))):
            continue
        answer = handoff_resolution(key, answered.get(key), item is not None, latest_id, answers, asks, questions)
        if answer is not None:
            settled.append({"decision": key, "answer": answer})
        else:
            last[key] = item
    named = {key: pull_requests(key) for key in last}
    prs = list(dict.fromkeys(pr for found in named.values() for pr in found))
    wanted = {repo: [pr.number for pr in prs if pr.repo == repo] for repo in dict.fromkeys(pr.repo for pr in prs)}
    states = {repo: read_prs(repo, numbers) for repo, numbers in wanted.items()}
    unanswered = []
    for key, item in last.items():
        at = item.handed_off_at if item else None
        views = [pr_view(pr, states[pr.repo], at or "", workers) for pr in named[key]]
        for pr, view in zip(named[key], views):
            url = f"https://github.com/{pr.repo}/pull/{pr.number}"
            if url in asana:
                view["asana"] = asana[url]
        row = {"decision": key, "handed_off_at": at,
               "first_handed_off_at": history[key][0].handed_off_at if item else None,
               "handoff_count": len(history.get(key, [])), "prs": views}
        if state is not None and (asking := ask_state.for_key(state, key, entries, bound_asks)):
            row["asking"] = asking
        candidates = [found for entry in history.get(key, [])
                      if entry.ask_id and (found := ask_answer(entry.ask_id, answers, asks))
                      and not genuine_answer(found)]
        if candidates:
            row["candidates"] = candidates
        if named[key]:
            row["reports"] = decision_reports(key, named[key], at, entries)
        unanswered.append(row)
    return {"unanswered": unanswered, "settled": settled}


def decision_for_handoff(answer: dict | None, handed_off: bool) -> dict | None:
    return None if answer and answer.get("from_ask") and handed_off else answer


def genuine_answer(answer: dict) -> bool:
    """A delivery, direct answer or withdrawal settles the corresponding handoff."""
    if answer.get("how") in inbox_read.LANE_ANSWERS or answer.get("how") == "triage-notify --withdraws":
        return True
    if (answer.get("delivery") or answer).get("how") in inbox_read.DELIVERY_ANSWERS | inbox_read.LANE_ANSWERS:
        return True
    parts = answer.get("answers")
    return isinstance(parts, list) and bool(parts) and all(genuine_answer(part) for part in parts)


@dataclass(frozen=True)
class ShownAnswer:
    """A matching answer as `show --match` prints it: its record, its time, and the marks on its line."""
    item: Decision
    when: datetime | None
    marks: tuple[str, ...]
    ask_id: str | None = None

    def line(self) -> str:
        stamp = self.when.astimezone(JST).isoformat(timespec="seconds") if self.when else self.item.decided_at
        answer = " ".join(self.item.answer.split())
        cut = answer[:EXCERPT] + (CUT if len(answer) > EXCERPT else "")
        marks = "".join(f" {mark}" for mark in self.marks)
        return f"{stamp} {self.item.decision}{marks}" + (f" ask={self.ask_id}" if self.ask_id else "") + f"  {cut}"

    def view(self) -> dict[str, object]:
        return {**self.item.view(), "marks": list(self.marks),
                **({"ask_id": self.ask_id} if self.ask_id else {})}


def show_answers(items: Iterable[Decision], words: list[str], since: datetime | None,
                 replaced: frozenset[str] = frozenset()) -> list[ShownAnswer]:
    """Each matching answer, newest first, marking a `remove:` key whose path exists and the records `replaced` names."""
    selected = []
    for item in items:
        when = moment(item.decided_at)
        if words and not any(word.casefold() in item.decision.casefold() or word.casefold() in item.answer.casefold()
                             for word in words):
            continue
        if since is None or (when is not None and when >= since):
            selected.append((when, item))
    selected.sort(key=lambda pair: pair[0] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    shown = []
    for when, item in selected:
        path = item.decision.removeprefix("remove:").split("::", 1)[-1]
        pending = item.decision.startswith("remove:") and Path(path).expanduser().exists()
        marks = (("未実行",) if pending else ()) + (("置き換え済み",) if item.id in replaced else ())
        shown.append(ShownAnswer(item, when, marks))
    return shown


def matching_ask_answers(entries: list[dict], answers: Mapping[str, dict], decisions: Iterable[Decision],
                         words: list[str], since: datetime | None) -> list[ShownAnswer]:
    asks = {item["id"]: item for item in entries if item.get("kind") == "ask" and item.get("id")}
    known: dict[tuple[str, frozenset[int]], datetime] = {}
    for decision in decisions:
        if (ref := answer_key_ref(decision.decision, asks)) and (at := moment(decision.decided_at)):
            known[ref] = max(at, known.get(ref, at))
    shown = []
    for key, record in answers.items():
        full_id, _, part = key.partition(":")
        if not (ask := asks.get(full_id)) or record.get("how") == "triage-notify --withdraws":
            continue
        at = moment(record.get("ts"))
        newest = known.get((full_id, frozenset((int(part),)) if part.isdecimal() else frozenset()))
        if at is None or (since is not None and at < since) or (newest is not None and at <= newest):
            continue
        note = inbox_read.answer_note(record) if not record.get("note") else str(record["note"])
        decision_key = f"answer:{inbox_read.source_of(ask)}::{key}"
        searchable = " ".join((decision_key, inbox_read.full_text(ask), note)).casefold()
        if any(word.casefold() in searchable for word in words):
            shown.append(ShownAnswer(Decision(key, decision_key, note, record["ts"], from_ask=True),
                                     at, (), ask_id=key))
    return shown


def main(argv: list[str] | None = None, read_prs: PrStates = github_item_states) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--decisions-file", type=Path, default=DEFAULT_LOG, help="append-only JSONL log")
    commands = parser.add_subparsers(dest="action", required=True)
    record = commands.add_parser("record", help="append the lead's answer to one handed-off question")
    subject = record.add_mutually_exclusive_group(required=True)
    subject.add_argument("--decision", help="the key the hourly handoff gave the question, e.g. remove:ENVIRONMENT::PATH")
    subject.add_argument("--no-handoff", metavar="ROW", help="exclude a worktree's current unanswered questions")
    subject.add_argument("--handoff", metavar="ROW", help="cancel an earlier --no-handoff decision for a worktree")
    record.add_argument("--from", dest="scan_file", metavar="SCAN_JSON",
                        help="resolve worktree names using this scan (default: this pane's latest scan)")
    record.add_argument("--answer-file", type=Path, required=True,
                        help="UTF-8 file with the exact answer; {answered_at} in it becomes the recorded time "
                             "(JST HH:MM), and another {snake_case} placeholder is refused")
    record.add_argument("--decided-at", help="original ISO 8601 time when recording an earlier answer")
    record.add_argument("--value", help="for an asana:<item>: key, the value the answer puts in that item: "
                                        "true or false (complete), an Asana user gid (assignee), or an option name")
    record.add_argument("--after", metavar="pr-merged:PR_URL",
                        help="for a remove: key, what the removal waits for: the scan approves it once that PR "
                             "merged, whatever conditions the answer's words give")
    record.add_argument("--discard", action="append", default=[], metavar="PATH",
                        help="for a remove: key, a file inside the worktree (relative to it, such as .env) that "
                             "rm-check-batch --remove-ok deletes before checking again; repeat per file")
    record.add_argument("--compose-down", action="store_true",
                        help="for a remove: key: rm-check-batch --remove-ok runs docker compose -p <project> down -v "
                             "for each compose project the check lists before checking again")
    record.add_argument("--archive-path", action="append", default=[], metavar="PATH",
                        help="for a remove: key, a path relative to the worktree to archive and verify before removal. "
                             "Repeat for each path.")
    record.add_argument("--approve", action="store_true",
                        help="approve a remove: key explicitly, with or without cleanup, without --after")
    record.add_argument("--restore-nested", action="append", default=[], metavar="PATH",
                        help="for a remove: key, restore tracked changes in a nested repository at this relative path. "
                             "Repeat for each repository.")
    many = commands.add_parser(
        "record-many", help='append several answers from JSON Lines of {"decision": KEY, "answer": TEXT, '
                            '"decided_at": ISO time with offset (optional), "value": what an asana:<item>: answer '
                            'puts in that item (optional), and for a remove: key "after", "discard": [PATH, ...], '
                            '"compose_down": true, "archive_path": [PATH, ...], "restore_nested": [PATH, ...], '
                            'and "approve": true as the matching '
                            'record options (optional)}; '
                            '{answered_at} in an answer as with record; a wrong line writes nothing')
    many.add_argument("--file", type=Path, help="UTF-8 JSON Lines file (default: standard input)")
    show = commands.add_parser("show", help="print the latest answer for each decision")
    show.add_argument("--match", action="append", default=[], help="word in the key or answer, ignoring case; repeat per word")
    show.add_argument("--since-last-handoff", action="store_true",
                      help="answers since the newest saved handoff, newest first in JST")
    show.add_argument("--json", action="store_true",
                      help="with --match or --since-last-handoff, print the matching answers whole as a JSON list "
                           "of their records, each with the `marks` its line gives (未実行, 置き換え済み)")
    show.add_argument("--history", action="store_true",
                      help="also print the answers a later record of the same key replaced, with their times: "
                           "under `replaced` in the JSON, marked 置き換え済み in the lines")
    # Imported here so log readers need not load the handoff or scan modules.
    import handoff
    show.add_argument("--handoffs-dir", type=Path, default=handoff.HANDOFFS,
                      help="saved handoffs for --since-last-handoff (default: %(default)s)")
    unanswered = commands.add_parser(
        "unanswered", help="print unanswered keys with hand-off history and PR facts, and settled keys with answers; "
                           "without --decision, include every handed-off key")
    unanswered.add_argument("--decision", action="append", help="repeat once per question")
    unanswered.add_argument("--state-file", type=Path, default=Path(handoff.hourly_state.DEFAULT_STATE),
                            help="hourly questions being asked, with workspace and time")
    unanswered.add_argument("--handed-off-file", type=Path, default=HANDED_OFF_LOG,
                            help="the keys handoff.py handed off (default: %(default)s)")
    unanswered.add_argument("--asana-status", type=Path, help="OUT_JSON already written by asana99_status.py")
    unanswered.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"),
                            help="Orca CLI that lists the worktrees working on an issue a key names "
                                 "(default: $ORCA_CLI_COMMAND or orca)")
    unanswered.add_argument("--summary", action="store_true",
                            help="one line per unanswered key, followed by the settled count")
    args = parser.parse_args(argv)
    log = args.decisions_file.expanduser()
    warnings: list[str] = []
    try:
        if args.action == "record":
            target_arg = args.no_handoff if args.no_handoff is not None else args.handoff
            if target_arg is not None:
                scan = args.scan_file or handoff.hourly_state.saved_scan(handoff.hourly_state.DEFAULT_READS)
                target = handoff.hourly_state.selected_worktree(
                    target_arg, handoff.scan_sessions.saved_rows(scan) if scan else None,
                    "--no-handoff" if args.no_handoff is not None else "--handoff")
                decision = NO_HANDOFF_PREFIX + target
            else:
                if args.scan_file:
                    raise ValueError("--from は --no-handoff または --handoff と一緒に指定してください")
                decision = checked_key(args.decision, "--decision",
                                       "キーごとに record --decision を実行するか、record-many を使ってください")
            at = decided_at(args.decided_at)
            answer = stamped(non_empty(args.answer_file), at)
            if decision.startswith("remove:") and not args.discard:
                paths = list(dict.fromkeys(path for quoted, plain in DISCARD_IN_ANSWER.findall(answer)
                                          if inside(path := quoted or plain)))
                if paths:
                    options = " ".join(f"--discard {shlex.quote(path)}" for path in paths)
                    raise ValueError(f"破棄するファイルを確認し、同じ record コマンドに {options} を指定してください")
            value = answer_value(decision, args.value)
            entry = Decision(id=uuid.uuid4().hex, decision=decision, answer=answer,
                             decided_at=at, value=False if args.handoff is not None else value,
                             removal=RemovalTerms.checked(decision, args.after, args.discard, args.compose_down,
                                                          archive_path=args.archive_path, approve=args.approve,
                                                          restore_nested=args.restore_nested),
                             sender={**inbox_read.answer_sender(), "handle": os.environ.get("ORCA_TERMINAL_HANDLE")})
            warnings = hidden_answers(history(records(log)), [entry])
            append(log, entry)
            result: object = entry.view()
        elif args.action == "record-many":
            given, bad = answers(args.file.read_text(encoding="utf-8") if args.file else sys.stdin.read())
            if bad or not given:
                raise ValueError("nothing was recorded" + ("".join(f"\nline {item.number}: {item.reason}"
                                                                   for item in bad) or ": no answers were given"))
            warnings = hidden_answers(history(records(log)), given)
            append(log, *given)
            result = [entry.view() for entry in given]
        elif args.action == "show":
            keys = history(records(log))
            items = [item for found in keys.values() for item in (found if args.history else found[-1:])]
            if args.match or args.since_last_handoff:
                since = None
                if args.since_last_handoff:
                    _, saved = handoff.SavedHandoff.newest(args.handoffs_dir.expanduser())
                    since = moment(saved.sent_at)
                    if since is None:
                        raise ValueError(f"invalid handoff sent_at: {saved.sent_at}")
                replaced = frozenset(item.id for found in keys.values() for item in found[:-1])
                shown = show_answers(items, args.match, since, replaced)
                if args.match:
                    inbox = inbox_read.paths()[0].expanduser()
                    entries = inbox_read.inbox_entries(inbox) if inbox.exists() else []
                    shown.extend(matching_ask_answers(entries, ask_answers(inbox_read.answers_path()), items,
                                                      args.match, since))
                    shown.sort(key=lambda row: row.when or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
                if args.json:
                    print(json.dumps([answer.view() for answer in shown], ensure_ascii=False, indent=2))
                else:
                    print("\n".join(answer.line() for answer in shown))
                return 0
            result = [{**found[-1].view(), "replaced": [item.view() for item in found[:-1]]} if args.history
                      else found[-1].view() for found in keys.values()]
        else:
            inbox = inbox_read.paths()[0].expanduser()
            entries = inbox_read.inbox_entries(inbox) if inbox.exists() else []
            asana = ({item["url"]: item["asana"] for item in
                      json.loads(args.asana_status.expanduser().read_text(encoding="utf-8"))} if args.asana_status else {})
            result = open_handoffs(handed_off(args.handed_off_file.expanduser()), latest(records(log)), read_prs,
                                   ask_answers(inbox_read.answers_path().expanduser()), entries, asana,
                                   orca_issue_workers(args.orca), args.decision,
                                   state=handoff.hourly_state.read(args.state_file.expanduser()))
            if args.summary:
                for item in result["unanswered"]:
                    print(item["decision"] + "".join(
                        f" | 伺い中 {asking['by']}（{asking['at']}）" for asking in item.get("asking") or []))
                    for candidate in item.get("candidates") or []:
                        print(f"  candidates: {json.dumps(candidate, ensure_ascii=False)}")
                print(f"settled: {len(result['settled'])}")
                return 0
    except (OSError, ValueError, LookupError, CommitmentWriteError) as error:
        print(f"lead decisions: {error}", file=sys.stderr)
        return 1
    if warnings:
        print(*warnings, sep="\n", file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    use_harness_account()
    sys.exit(main())
