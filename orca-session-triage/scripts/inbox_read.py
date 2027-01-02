#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Read new triage inbox lines by append position, then acknowledge handled lines.

`read` does not advance the cursor. After handling its output, pass the printed
byte position to `ack`; only a read without --kind, --source, --id, --since, or --text
prints it, so an entry a filter hid is never acknowledged. `read --text WORD` searches every
entry's whole text, before or after the cursor, and prints each match's header with the lines
holding WORD. Every read marks an ask, or one of its questions, the answer records hold
「回答済み（MM/DD HH:MM・how）」. In a scheduled run's tab, `read` first prints a 「注意:」 line for each
scheduled run of the workspace due after this one that began, or that the precheck skipped because this run
was still working: the later run owns the cursor and the handoff. `initialize` starts a new cursor at the
current end only after the lead has handled all existing inbox entries.
`watch` is the lead's watch: it prints each new ask, board answer, hold release and done, and each info the lead's tab
($ORCA_TERMINAL_HANDLE) waits on: from a lane on hold until its release signal (send's hold
records), or a lane's first report since the tab sent to it (send's records in orca-board's
event log). It names each ask left unanswered for 15 minutes, once, gathers the lines of 30
seconds into one line, and advances its own cursor once that line is out. `--exit-on-event`
ends it there, for a background command started again each time it ends. `--hold-seconds`
keeps done, waited info, reminders and 伺い中 up to that long. A new ask, board answer or hold release
uses the short interval. It is 600 with `--exit-on-event`,
whose line wakes the tab, and 0 otherwise. One watch reads a cursor at a time.

Being read and being answered differ. `answered <id>` reports the current answer
status and exits 2. With `--note <reason>` it marks an ask (or one of its
questions, `<ask id>:<n>`) as answered in ~/.cache/orca-briefs/ask-answers.jsonl
($TRIAGE_ASK_ANSWERS), as `send --decision --ask` does; `open-asks` lists the asks
not answered yet, oldest first, after recording answered each board adoption notice
(「採用 triage の採用に担当を立ててください。」) whose proposals adoption-triage's ledger
already has a lane for, and `questions` prints their structured questions
(`triage-notify --kind ask --questions`) four at a time as AskUserQuestion input.
`answered --before` marks only the asks an answer proves answered, every open question
of them (answer_evidence.py: the lead's decisions, AskUserQuestion answers, delivered
answers), and names the rest with the related answers to check, without marking them.
`answered <id> --undo <reason>` records the reversal of a manual mark.
Each new answer record includes sender.worktree (the source path) and sender.session
(the conversation ID, or null when unknown), for both send and `answered`.

Being asked is a third state. `claim <id>[:<n>] --by <worktree>` records, before the
worktree asks the user, that it is asking those asks (or questions) now, in
~/.cache/orca-briefs/ask-claims.jsonl ($TRIAGE_ASK_CLAIMS), apart from the answers. `open-asks`
marks a claimed ask 伺い中 with who and since when, `watch` prints each claim once and
leaves its ask out of the reminders, and `questions` leaves claimed questions out of
the batch and lists them under `claimed`, unless `questions --by WORKTREE` names their claimant.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import closing, ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
import fcntl
from itertools import takewhile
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
from typing import TYPE_CHECKING, Literal, NamedTuple, cast

import answer_evidence
from commitment_store import CommitmentWriteError, hold_rows, read_lines, writing
import hourly_runtime
import triage_roles
import json_output

if TYPE_CHECKING:
    import lead_decisions


ReportKind = Literal["ask", "done", "info"]
REPORT_KINDS: frozenset[str] = frozenset(("ask", "done", "info"))
WATCHED_KINDS = frozenset(("ask", "done"))
ANSWERS = Path.home() / ".cache/orca-briefs/ask-answers.jsonl"
CLAIMS = Path.home() / ".cache/orca-briefs/ask-claims.jsonl"
REMIND_AFTER_MINUTES = 15
LEAD_WATCH_CURSOR = Path("~/.cache/orca-session-triage/lead-watch.offset")
WAKING_HOLD_SECONDS = 600
# send's hold records and its send records (orca-board's event log), for the info this tab waits on.
HOLDS = Path.home() / ".cache/orca-briefs/holds.sqlite"
EVENTS = Path.home() / ".local/share/orca-board/events.jsonl"
ID_PREFIX_MIN = 8
HARNESS_INBOX_ONLY = ("unanswered-handoffs", "record-decision", "record-sent-answer")
# AskUserQuestion takes one to four questions per call.
QUESTIONS_PER_BATCH = 4
RECOMMENDED_MARK = "（推奨）"
# A source no entry has names at most this many near ones, alike at least this much (difflib's ratio).
NEAR_SOURCES = 5
NEAR_LIKENESS = 0.6
# orca-board's adoption notice: its first line, and each proposal it asks a lane for.
NOTICE = "採用 triage の採用に担当を立ててください。"
NOTICE_ID = re.compile(r"^案の ID: ([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", re.MULTILINE)
LEDGER = "~/.agents/skills/adoption-triage/scripts/ledger.py"


@dataclass(frozen=True)
class OpenAsk:
    report: dict
    # Numbers of the questions still unanswered; empty for an ask without structured questions.
    open_questions: tuple[int, ...]
    at: datetime | None


@dataclass(frozen=True)
class WatchOptions:
    once: bool = False
    exit_on_event: bool = False
    interval: float = 10
    batch_seconds: float = 30
    hold_seconds: float = 0
    remind_after: int = REMIND_AFTER_MINUTES


@dataclass(frozen=True)
class Claim:
    """A worktree asking the user an ask (`<id>`) or one of its questions (`<id>:<n>`) now."""
    id: str
    by: str
    at: str
    inactive_minutes: int | None = None
    lead_takeover: str | None = None
    session: str | None = None
    call: str | None = None
    pane: str | None = None

    def view(self) -> dict:
        return {"by": self.by, "at": self.at,
                **({"inactive_minutes": self.inactive_minutes} if self.inactive_minutes is not None else {})}


@dataclass(frozen=True)
class PendingQuestion:
    id: str
    report: dict
    question: dict


@dataclass(frozen=True)
class Sender:
    """Where a report came from, as triage-notify records it: the worktree's name and the Mac."""
    worktree: str
    host: str

    @classmethod
    def of(cls, workspace: Path) -> Sender:
        """This Mac's sender for a workspace, named as triage-notify names it ($TRIAGE_HOST or the hostname)."""
        return cls(worktree=workspace.name, host=os.environ.get("TRIAGE_HOST") or socket.gethostname())

    def sent(self, item: dict) -> bool:
        """Whether this sender wrote the report; an entry that records no host matches on its worktree."""
        return item.get("worktree") == self.worktree and item.get("host") in (None, "", self.host)


class Placed(NamedTuple):
    """An inbox entry with the offset after it and whether the cursor has passed it."""
    end: int
    acknowledged: bool
    item: dict


@dataclass(frozen=True)
class SourceFilter:
    """`read --source`: the value given, and the sources it names."""
    given: str
    names: frozenset[str]

    @classmethod
    def of(cls, given: str, entries: list[dict]) -> SourceFilter:
        """A worktree name alone (as backlog-watch prints it) also names its repo/worktree when one repo has it."""
        repos = {source_of(item) for item in entries if item.get("repo") and item.get("worktree") == given}
        return cls(given, frozenset((given, *repos)) if len(repos) == 1 else frozenset((given,)))


@dataclass(frozen=True)
class ReadOptions:
    brief: bool = False
    kinds: frozenset[ReportKind] | None = None
    source: SourceFilter | None = None
    summary: bool = False
    ids: frozenset[str] | None = None
    since: datetime | None = None
    offset: int | None = None
    text: str | None = None
    # The answer records (answer_records), by id: the asks and questions shown marked 回答済み.
    answers: Mapping[str, dict] = field(default_factory=dict)

    @property
    def filtered(self) -> bool:
        return (self.kinds is not None or self.source is not None or self.ids is not None
                or self.since is not None or self.offset is not None or self.text is not None)


def report_kinds(value: str) -> frozenset[ReportKind]:
    kinds = frozenset(kind.strip() for kind in value.split(","))
    if "" in kinds or not kinds <= REPORT_KINDS:
        raise argparse.ArgumentTypeError("--kind must contain ask, done, or info")
    return cast(frozenset[ReportKind], kinds)


def entry_ids(value: str) -> frozenset[str]:
    ids = frozenset(part.strip() for part in value.split(","))
    if "" in ids:
        raise argparse.ArgumentTypeError("--id must be comma-separated entry ids")
    return ids


def since_time(value: str, *, now: datetime | None = None) -> datetime:
    """An ISO time or the most recent local HH:MM, as `inbox --since` accepts."""
    now = now if now is not None else datetime.now().astimezone()
    try:
        if len(value) == 5 and value[2] == ":":
            hour, minute = (int(part) for part in value.split(":"))
            when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            return when - timedelta(days=1) if when > now else when
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return when if when.tzinfo else when.astimezone()
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--since must be HH:MM or an ISO time") from exc


def since_position(value: str) -> datetime | int:
    return int(value) if value.isascii() and value.isdecimal() else since_time(value)


def paths() -> tuple[Path, Path]:
    inbox = Path(os.environ.get("TRIAGE_INBOX") or Path.home() / ".cache/orca-briefs/triage-inbox.jsonl")
    cursor = Path(os.environ.get("TRIAGE_READ_OFFSET") or Path.home() / ".cache/orca-session-triage/inbox-read.offset")
    return inbox, cursor


def answers_path() -> Path:
    return Path(os.environ.get("TRIAGE_ASK_ANSWERS") or ANSWERS)


def claims_path() -> Path:
    return Path(os.environ.get("TRIAGE_ASK_CLAIMS") or CLAIMS)


def read_claims(path: Path) -> dict[str, Claim]:
    """The latest claim on each ask or question id."""
    return parsed_claims("".join(read_lines(path)))


def parsed_claims(text: str) -> dict[str, Claim]:
    found: dict[str, Claim] = {}
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and all(isinstance(record.get(key), str) for key in ("id", "by", "ts")):
            lead = record.get("lead_takeover")
            found[record["id"]] = Claim(record["id"], record["by"], record["ts"],
                                        lead_takeover=lead if isinstance(lead, str) else None,
                                        session=record.get("session"), call=record.get("call"), pane=record.get("pane"))
    return found


def question_claim(claims: dict[str, Claim], ask_id: str, number: int) -> Claim | None:
    return claims.get(f"{ask_id}:{number}") or claims.get(ask_id)


def ask_claim(ask: OpenAsk, claims: dict[str, Claim]) -> Claim | None:
    """The claim on every one of the ask's open questions (a question's own claim before the ask's), or on the
    ask itself when none is open."""
    ask_id = ask.report["id"]
    if not ask.open_questions:
        return claims.get(ask_id)
    found = [question_claim(claims, ask_id, number) for number in ask.open_questions]
    return found[0] if all(found) else None


def complete_end(data: bytes) -> int:
    return data.rfind(b"\n") + 1


def bytes_after(inbox: Path, start: int) -> bytes:
    with inbox.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        if start > size:
            raise ValueError("inbox is shorter than the saved read position")
        if start:
            stream.seek(start - 1)
            if stream.read(1) != b"\n":
                raise ValueError("read position must be a complete line (NEXT_OFFSET)")
        stream.seek(start)
        return stream.read()


def pending_bytes(inbox: Path, cursor: Path) -> tuple[int, bytes, int]:
    start = int(cursor.read_text().strip()) if cursor.exists() else 0
    data = bytes_after(inbox, start)
    return start, data, complete_end(data)


def source_of(item: dict) -> str:
    worktree = str(item.get("worktree") or "-")
    return f"{item['repo']}/{worktree}" if item.get("repo") else worktree


def question_note(item: dict, number: int, answers: Mapping[str, dict]) -> str:
    return answer_note(answers.get(f"{item.get('id')}:{number}"))


def summary_line(item: dict, answers: Mapping[str, dict] | None = None) -> str:
    """`<ts> <kind> <host> <source> id=<id>  <first 160 characters>`, as `read --summary` prints an entry,
    then the headers of an ask's structured questions; an ask or question `answers` holds is marked 回答済み."""
    answers = answers or {}
    label = " ".join(str(item.get(key) or "-") for key in ("ts", "kind", "host"))
    location = entry_location(item, answers)
    compact = " ".join((item.get("text") or "").split())
    asked = [str(question.get("header")) + (f"（回答済み {note}）" if (note := question_note(item, number, answers)) else "")
             for number, question in enumerate(questions_of(item), 1) if isinstance(question, dict)]
    headers = f"  [質問 {len(asked)} 件: {'・'.join(asked)}]" if asked else ""
    return f"{label} {location}  {compact[:160]}" + ("…" if len(compact) > 160 else "") + headers


def entry_location(item: dict, answers: Mapping[str, dict]) -> str:
    """The entry's source and id, then 回答済み when `answers` holds the whole ask."""
    note = answer_note(answers.get(item["id"])) if item.get("id") else ""
    return source_of(item) + (f" id={item['id']}" if item.get("id") else "") + (f" 回答済み（{note}）" if note else "")


def full_text(item: dict, answers: Mapping[str, dict] | None = None) -> str:
    """An entry's text, then each structured question with the id that answers it (`send --ask <id>:<n>`), marked
    回答済み when `answers` holds it."""
    lines = [item.get("text") or ""]
    for number, question in enumerate(questions_of(item), 1):
        if not isinstance(question, dict):
            continue
        note = question_note(item, number, answers or {})
        label = f"Q{number} id={item.get('id')}:{number} [{question.get('header')}]" + (f" 回答済み（{note}）" if note else "")
        asked = f"{question.get('question')}（推奨: {question.get('recommended')}）"
        # The context (what the work is and what choosing does) and the impact (what users see after a
        # production write) come before the question they explain.
        before = [question[key] for key in ("context", "impact") if question.get(key)]
        lines.extend((f"{label} {before[0]}", *(f"  {text}" for text in before[1:]), f"  {asked}") if before
                     else (f"{label} {asked}",))
        lines.extend(f"  - {option.get('label')}: {option.get('description')}"
                     for option in question.get("options") or [] if isinstance(option, dict))
        if question.get("issue"):
            lines.append(f"  関わる issue: {question['issue']}")
    return "\n".join(lines)


def entry_header(item: dict, answers: Mapping[str, dict] | None = None) -> str:
    label = " ".join(str(item.get(key) or "-") for key in ("ts", "kind", "host"))
    return f"{label} {entry_location(item, answers or {})}"


def near_sources(entries: list[dict], wanted: str) -> list[str]:
    """The inbox's sources most like `wanted` by repo/worktree or by worktree alone, those holding it first."""
    worktrees = {source_of(item): str(item.get("worktree") or "") for item in entries}
    likeness = {source: max(SequenceMatcher(None, wanted, name).ratio() for name in (source, worktree))
                for source, worktree in worktrees.items()}
    near = [source for source, alike in likeness.items() if wanted in source or alike >= NEAR_LIKENESS]
    return sorted(near, key=lambda source: (wanted not in source, -likeness[source], source))[:NEAR_SOURCES]


def shown_by_filters(item: dict, options: ReadOptions) -> bool:
    return ((options.kinds is None or item.get("kind") in options.kinds)
            and (options.source is None or source_of(item) in options.source.names)
            and (options.since is None or (when := asked_at(item)) is not None and when >= options.since))


def read(inbox: Path, cursor: Path, options: ReadOptions) -> None:
    """Print entries after the cursor, or since a time regardless of the cursor."""
    if options.offset is not None:
        start, data = options.offset, bytes_after(inbox, options.offset)
        complete = complete_end(data)
    elif options.since is None:
        start, data, complete = pending_bytes(inbox, cursor)
    else:
        start, data = 0, inbox.read_bytes()
        complete = complete_end(data)
    end = start + complete
    shown = 0
    for raw in data[:end - start].splitlines():
        try:
            item = json.loads(raw)
            if not shown_by_filters(item, options):
                continue
            if options.summary:
                print(summary_line(item, options.answers))
                shown += 1
                continue
            body = full_text(item, options.answers)
            if options.brief and item.get("kind") == "info":
                compact = " ".join(body.split())
                body = compact[:160] + ("…" if len(compact) > 160 else "")
            print(f"{entry_header(item, options.answers)}\n{body}\n")
            shown += 1
        except (ValueError, TypeError, AttributeError):
            if not options.filtered:
                print(raw.decode("utf-8", "replace"))
    if not shown and (options.kinds is not None or options.source is not None):
        earlier = [item for raw in inbox.read_bytes()[:start].splitlines()
                   if (item := entry(raw)) is not None and shown_by_filters(item, options)]
        latest = max(reversed(earlier), key=lambda item: asked_at(item) or datetime.min.replace(tzinfo=timezone.utc),
                     default={})
        oldest = min(((at, item["ts"]) for item in earlier if (at := asked_at(item)) is not None), default=None)
        lanes = sorted({item["worktree"] for item in earlier if item.get("worktree")})
        kinds = sorted({item["kind"] for item in earlier if item.get("kind") in REPORT_KINDS})
        commands = [shlex.join(["inbox", "--since", oldest[1], *(["--wt", lane] if lane else []),
                               *(["--kind", ",".join(kinds)] if kinds else []), "--full"])
                    for lane in (lanes or [None])] if oldest else []
        print(f"inbox-read: no matching entries after the cursor; before the cursor: {len(earlier)} matching entries; "
              f"latest id={latest.get('id') or '-'} ts={latest.get('ts') or '-'}"
              + ("; " + "\n".join(commands) if commands else ""), file=sys.stderr)
        entries = inbox_entries(inbox) if options.source is not None else []
        if options.source is not None and not any(source_of(item) in options.source.names for item in entries):
            print(f"inbox-read: no entry has source {options.source.given}; near sources: "
                  f"{', '.join(near_sources(entries, options.source.given)) or 'none'}", file=sys.stderr)
    if options.filtered:
        print("inbox-read: a filtered read prints no NEXT_OFFSET; read without --kind, --source, --id, --since, "
              "or --text to acknowledge", file=sys.stderr)
    else:
        print(f"NEXT_OFFSET={end}")


def names(entry_id: str, wanted: str) -> bool:
    """An exact id, or a prefix of at least ID_PREFIX_MIN characters (a handoff's "id c8f79c0f")."""
    return entry_id == wanted or len(wanted) >= ID_PREFIX_MIN and entry_id.startswith(wanted)


def placed_entries(inbox: Path, cursor: Path, options: ReadOptions) -> list[Placed]:
    """Every complete entry the filters show, wherever the cursor stands, in inbox order."""
    acknowledged = int(cursor.read_text().strip()) if cursor.exists() else 0
    data = inbox.read_bytes()
    if acknowledged > len(data):
        raise ValueError("inbox is shorter than the saved read position")
    placed, end = [], 0
    for raw in data[:complete_end(data)].splitlines(keepends=True):
        end += len(raw)
        if ((options.offset is None or end - len(raw) >= options.offset)
                and (item := entry(raw)) is not None and shown_by_filters(item, options)):
            placed.append(Placed(end, end <= acknowledged, item))
    return placed


def read_text(inbox: Path, cursor: Path, options: ReadOptions) -> None:
    """Print each entry whose whole text (`full_text`) holds options.text, ignoring case, wherever the cursor
    stands: its header, acknowledged ones marked 既読, then every line holding it."""
    wanted, found = (options.text or "").casefold(), False
    for _, acknowledged, item in placed_entries(inbox, cursor, options):
        hits = [line for line in full_text(item, options.answers).splitlines() if wanted in line.casefold()]
        if hits:
            found = True
            print(f"{entry_header(item, options.answers)}{' 既読' if acknowledged else ''}\n" + "\n".join(hits) + "\n")
    if not found:
        print(f"inbox-read: no entry holds {options.text}", file=sys.stderr)


def read_ids(inbox: Path, cursor: Path, options: ReadOptions) -> None:
    """Print in full, in inbox order, the entries the ids name, those already acknowledged marked 既読.

    Nothing is printed when an id names no entry or several: the candidates are named instead.
    """
    entries = [placed for placed in placed_entries(inbox, cursor, options) if placed.item.get("id")]
    wanted = sorted(options.ids or ())
    hits = {value: [placed for placed in entries if names(str(placed.item["id"]), value)] for value in wanted}
    several = {value: found for value, found in hits.items() if len({str(item["id"]) for *_, item in found}) > 1}
    if several:
        raise ValueError("\n".join(
            f"id {value} names {len(found)} entries; pass more of one:"
            + "".join(f"\n  {item.get('ts') or '-'} {item.get('kind') or '-'} {source_of(item)} id={item['id']}"
                      for *_, item in found) for value, found in several.items()))
    missing = [value for value, found in hits.items() if not found]
    if missing:
        raise ValueError("no entry has id " + ",".join(missing))
    everything = inbox_entries(inbox)
    for _, acknowledged, item in sorted({placed.end: placed for found in hits.values() for placed in found}.values()):
        suffix = " 既読" if acknowledged else ""
        if options.summary:
            print(summary_line(item, options.answers) + suffix)
        else:
            print(f"{entry_header(item, options.answers)}{suffix}\n{full_text(item, options.answers)}")
        if item.get("kind") == "ask":
            print_answer_details(item, options.answers)
            for later in followups(item, everything):
                print(f"  {followup_line(later)}")
        if not options.summary:
            print()


def print_answer_details(item: dict, answers: Mapping[str, dict]) -> None:
    ask_id = item["id"]
    ids = [ask_id, *(f"{ask_id}:{n}" for n in range(1, len(questions_of(item)) + 1))]
    for key in ids:
        if not (record := answers.get(key)):
            continue
        sender = record.get("sender")
        sender = sender if isinstance(sender, dict) else {}
        print(f"{key} 回答記録 {record.get('ts') or '-'} {record.get('how') or '-'}")
        if sender.get("worktree"):
            print("  送信元 " + " / ".join(str(sender[k]) for k in ("worktree", "session") if sender.get(k)))
        for field, label in (("note", "回答"), ("sent_text", "送信内容"), ("hold_id", "待機 ID"), ("hold_due_at", "期限")):
            if value := record.get(field):
                print(f"  {label}: {value}")
        if not (record.get("note") or record.get("sent_text")) and record.get("ts") and item.get("worktree"):
            print("  " + shlex.join(["timeline.py", "--lane", source_of(item), "--since", record["ts"]]))


def inbox_entries(inbox: Path, *, through: int = -1) -> list[dict]:
    """Every complete JSON object line of the inbox, in append order."""
    with inbox.open("rb") as stream:
        data = stream.read(through)
    entries = []
    for raw in data[:complete_end(data)].splitlines():
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


DELIVERY_ANSWERS = frozenset(("send", "send --decision"))
MANUAL_ANSWER = "inbox_read.py answered"
ANSWER_UNDO = "inbox_read.py undo-answered"
HOURLY_ANSWER = "hourly_state.py answered"
HOURLY_CORRECTION = "hourly_state.py corrected"
LANE_ANSWER = "triage-notify --answered"
TRANSCRIPT_ANSWER = "lane transcript"
PROVIDER_ANSWER = "provider question"
LANE_ANSWERS = frozenset((LANE_ANSWER, TRANSCRIPT_ANSWER))
HOURLY_ANSWERS = frozenset((HOURLY_ANSWER, HOURLY_CORRECTION, PROVIDER_ANSWER)) | LANE_ANSWERS
SUBSTANTIVE_ANSWERS = DELIVERY_ANSWERS | HOURLY_ANSWERS


def answer_entries(path: Path) -> Iterator[dict]:
    for line in "".join(read_lines(path)).split("\n"):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if (isinstance(record, dict) and isinstance(record.get("id"), str)
                and (record.get("how") is None or isinstance(record["how"], str))):
            yield record


def delivered_records(path: Path) -> dict[str, dict]:
    return {record["id"]: record for record in answer_entries(path) if record.get("how") in DELIVERY_ANSWERS}


def answer_records(path: Path) -> dict[str, dict]:
    """Current answers in append order, independently of their delivery history."""
    return current_answers(answer_entries(path))


def reversible_mark(record: Mapping[str, object]) -> bool:
    return record.get("how") == MANUAL_ANSWER and not record.get("decision_ids")


def effective_answer_entries(records: Iterable[dict]) -> list[dict]:
    remaining = []
    undone: set[str] = set()
    for record in reversed(list(records)):
        key = record["id"]
        if record.get("how") == ANSWER_UNDO:
            undone.add(key)
        elif key not in undone or not reversible_mark(record):
            remaining.append(record)
    remaining.reverse()
    return remaining


def current_answers(records: Iterable[dict]) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for record in effective_answer_entries(records):
        previous = found.get(record["id"])
        how = record.get("how")
        if (previous is None or how == HOURLY_CORRECTION
                or previous.get("how") not in SUBSTANTIVE_ANSWERS and how in SUBSTANTIVE_ANSWERS):
            found.pop(record["id"], None)
            found[record["id"]] = record
    return found


def answer_parts(ask_id: str, numbers: Iterable[int], answers: Mapping[str, dict]) -> list[dict]:
    """Records for each requested part, falling back to the whole ask's answer."""
    whole = answers.get(ask_id)
    requested = sorted(numbers)
    if not requested:
        return [whole] if whole is not None else []
    parts = []
    for number in requested:
        part_key = f"{ask_id}:{number}"
        part = answers.get(part_key)
        if part is None:
            part = whole
        elif whole and whole.get("how") == HOURLY_CORRECTION:
            whole_at, part_at = datetime.fromisoformat(whole["ts"]), datetime.fromisoformat(part["ts"])
            if whole_at > part_at or (whole_at == part_at and next(
                    key for key in answers if key in (ask_id, part_key)) == part_key):
                part = whole
        if part is not None:
            parts.append(part)
    return parts


def answered_ids(path: Path) -> frozenset[str]:
    return frozenset(answer_records(path))


def answer_note(record: dict | None) -> str:
    """「MM/DD HH:MM・how」 in JST; empty without a record."""
    if record is None:
        return ""
    try:
        at = datetime.fromisoformat(str(record.get("ts")))
        when = (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(
            timezone(timedelta(hours=9))).strftime("%m/%d %H:%M")
    except ValueError:
        when = str(record.get("ts") or "-")
    return f"{when}・{record.get('how') or '-'}"


def asked_at(item: dict) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(item.get("ts")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.astimezone()


def questions_of(item: dict) -> list:
    questions = item.get("questions")
    return questions if isinstance(questions, list) else []


def backlog_confirmation(ask: dict) -> bool:
    report = ask.get("backlog_report")
    return isinstance(report, dict) and report.get("phase") == "review"


def backlog_confirmation_pair(ask: dict) -> bool:
    return backlog_confirmation(ask) and len(questions_of(ask)) == 2


def recorded_backlog_pairs(records: Iterable[dict], ask_ids: set[str]) -> set[str]:
    calls: dict[tuple[str, str, str, str], set[str]] = {}
    for record in records:
        ask_id, _, part = record["id"].partition(":")
        if ask_id not in ask_ids or part not in ("1", "2") or record.get("how") != HOURLY_ANSWER:
            continue
        sender = record.get("sender")
        if isinstance(sender, dict) and sender.get("worktree") and sender.get("session") and sender.get("call") \
                and record.get("note"):
            receipt = (ask_id, sender["worktree"], sender["session"], sender["call"])
            calls.setdefault(receipt, set()).add(part)
    return {receipt[0] for receipt, parts in calls.items() if parts == {"1", "2"}}


def claimed_backlog_review(ask: dict, later: Iterable[dict], owner: dict) -> bool:
    attempt = owner.get("attempt_id")
    scope = ask.get("backlog_report") or {}
    fields = ("space", "key", "report")
    return bool(attempt and scope.get("report") and any(
        row.get("attempt_id") == attempt
        and all(row.get(key) == owner.get(key) for key in ("host", "repo", "worktree"))
        and (item := row.get("backlog_report") or {}).get("phase") == "claimed"
        and all(item.get(key) == scope.get(key) for key in fields) for row in later))


def is_handoff(item: dict) -> bool:
    """The facts separator handoff.py adds to every handoff, even without a session signature."""
    return "—— 送る直前に道具が足した事実 ——" in str(item.get("text") or "").splitlines()


def superseded_backlog_asks(entries: list[dict]) -> dict[str, str]:
    current = {}
    superseded = {}
    for entry in reversed(entries):
        if not backlog_confirmation(entry) or not entry.get("id"):
            continue
        review = entry["backlog_report"]
        report_id = review.get("report")
        if not report_id:
            continue
        scope = review.get("space"), review.get("key"), report_id
        latest = current.setdefault(scope, entry["id"])
        if latest != entry["id"]:
            superseded[entry["id"]] = latest
    return superseded


class UndeliveredAnswer(NamedTuple):
    asks: list[str]
    lane: str
    answer: str
    received_at: str
    saved_asks: list[str]

    def resend(self) -> str | None:
        if self.asks != self.saved_asks:
            return None
        return shlex.join(["send", self.lane, "--ask", ",".join(self.asks), "--decision-from-board"])

    def resend_guidance(self) -> str:
        return (f"保存時の対象は {'、'.join(self.saved_asks)} です。一括回答の一部だけが未配信です。"
                "未配信の質問を指定してボードで回答を保存してください。")


def undelivered_claims(ids: Iterable[str], failed: Iterable[UndeliveredAnswer]) -> dict[str, str]:
    cases = [(ref.partition(":"), answer) for answer in failed for ref in answer.asks]
    blocked = {}
    for ident in ids:
        ask, _, part = ident.partition(":")
        guidance = {}
        for (base, _, number), answer in cases:
            if ask == base and (not part or not number or part == number):
                command = answer.resend()
                guidance[("指揮に再送を依頼してください。\n" + command) if command else answer.resend_guidance()] = None
        if guidance:
            blocked[ident] = "回答済み・未配信。\n" + "\n".join(guidance)
    return blocked


def undelivered_answers(entries: list[dict], closed: Collection[str]) -> list[UndeliveredAnswer]:
    notices = {item.get("text") for item in entries if item.get("kind") == "info"
               and item.get("step") == "board-answer" and isinstance(item.get("text"), str)}
    if not notices:
        return []
    path = Path(os.environ.get("ORCA_BOARD_DB") or "~/.local/share/orca-board/board.sqlite3").expanduser()
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT lane, ask_ids, message, received_at, status, json_extract(result, '$.notify_text') "
                "FROM ask_answer_delivery WHERE review IS NULL ORDER BY julianday(received_at) DESC, rowid DESC"
            ).fetchall()
    except sqlite3.OperationalError as error:
        if str(error) == "no such table: ask_answer_delivery":
            return []
        raise
    asks = {ask.report["id"]: ask for ask in open_asks(entries, frozenset(closed))}
    seen: set[str] = set()
    failed = []
    for lane, refs, answer, received_at, status, notice in rows:
        pending = []
        for ref in refs.split(","):
            ask_id, _, part = ref.partition(":")
            if (ask := asks.get(ask_id)) is None:
                continue
            questions = [f"{ask_id}:{number}" for number in ask.open_questions]
            scope = [ref] if part and ref in questions else (questions or [ask_id]) if not part else []
            remaining = [key for key in scope if key not in seen]
            seen.update(scope)
            if remaining:
                if remaining == scope and (part or len(questions) == len(questions_of(ask.report))):
                    pending.append(ref)
                else:
                    pending.extend(remaining)
        if (pending and status == "failed" and isinstance(notice, str) and notice in notices
                and notice.split("\n", 1)[0].endswith("の伺いへの回答を送信できませんでした。")):
            failed.append(UndeliveredAnswer(pending, lane, answer, received_at, refs.split(",")))
    return failed


def unanswered_asks(entries: list[dict], closed: frozenset[str], failed: list[UndeliveredAnswer]) -> list[OpenAsk]:
    return open_asks(entries, closed | {ref for item in failed for ref in item.asks})


def open_asks(entries: list[dict], answered: frozenset[str], *, include_superseded: bool = False) -> list[OpenAsk]:
    """Asks with an id that no answer covers, oldest first, leaving handoffs to lead_decisions.
    An answer to `<id>` covers the ask; answers
    to every `<id>:<n>` cover an ask with structured questions."""
    closed = answered if include_superseded else answered | superseded_backlog_asks(entries).keys() | queued_backlog_reviews(entries)
    found = []
    for item in entries:
        if item.get("kind") != "ask" or not item.get("id") or item["id"] in closed or is_handoff(item):
            continue
        questions = questions_of(item)
        left = tuple(number for number in range(1, len(questions) + 1) if f"{item['id']}:{number}" not in answered)
        if not questions or left:
            found.append(OpenAsk(item, left, asked_at(item)))
    # Python's sort is stable: asks without a readable time keep their append order, after the rest.
    return sorted(found, key=lambda ask: (ask.at is None, ask.at or datetime.min.replace(tzinfo=timezone.utc)))


def withdrawal_times(entries: list[dict]) -> dict[str, datetime]:
    asks = {item["id"]: item for item in entries if item.get("kind") == "ask" and item.get("id")}
    withdrawn: dict[str, datetime] = {}
    for index, report in enumerate(entries):
        item = report.get("backlog_report")
        if isinstance(item, dict) and item.get("phase") in ("withdrawn", "posted") and (ask := asks.get(item.get("ask"))):
            scope = ask.get("backlog_report") or {}
            if ((at := asked_at(report)) and (opened := asked_at(ask)) and opened <= at
                    and scope.get("mode") == "approval"
                    and all(scope.get(key) == item.get(key) for key in ("space", "key", "report"))
                    and (item["phase"] == "posted" and report.get("host") == ask.get("host")
                         and type(item.get("comment_id")) is int and item["comment_id"] > 0
                         or all(ask.get(key) == report.get(key) for key in ("host", "repo", "worktree"))
                         or claimed_backlog_review(ask, entries[entries.index(ask) + 1:index], report))):
                withdrawn[ask["id"]] = min(at, withdrawn.get(ask["id"], at))
        if not report.get("withdraws") or not (at := asked_at(report)):
            continue
        for ref in report["withdraws"]:
            if (not isinstance(ref, str) or not (ask := asks.get(ref.partition(":")[0]))
                    or not (opened := asked_at(ask)) or opened > at
                    or any(ask.get(key) != report.get(key) for key in ("host", "repo", "worktree"))):
                continue
            identifier = ask["id"] if backlog_confirmation_pair(ask) else ref
            withdrawn[identifier] = min(at, withdrawn.get(identifier, at))
    return withdrawn


def queued_backlog_reviews(entries: list[dict]) -> set[str]:
    retired = withdrawal_times(entries)
    active: dict[tuple[str, str], dict[str, dict]] = {}
    receipts: dict[tuple[str, str], int] = {}
    for row in entries:
        item = row.get("backlog_report") or {}
        space, key, report = (item.get(field) for field in ("space", "key", "report"))
        if (item.get("mode") == "approval" and backlog_confirmation(row)
                and isinstance(space, str) and isinstance(key, str) and isinstance(report, str)):
            active.setdefault((space, key), {})[report] = row
    for item in backlog_post_receipts(entries, retired).values():
        scope = item["space"], item["key"]
        receipts[scope] = max(receipts.get(scope, 0), item["comment_id"])
    queued = set()
    for scope, reports in active.items():
        available = [row for row in reports.values() if row["id"] not in retired]
        queued.update(row["id"] for row in available[1:])
        if available:
            first = available[0]
            after = (first["backlog_report"].get("snapshot") or {}).get("after", 0)
            if receipts.get(scope, 0) > after:
                queued.add(first["id"])
    return queued


def backlog_post_receipts(entries: list[dict], retired: Mapping[str, datetime]) -> dict[str, dict]:
    reviews = {row["id"]: row["backlog_report"] for row in entries if row.get("id") and backlog_confirmation(row)}
    return {ask: item for row in entries if (item := row.get("backlog_report") or {}).get("phase") == "posted"
            and isinstance(ask := item.get("ask"), str) and ask in retired and ask in reviews
            and type(comment := item.get("comment_id")) is int and comment > 0
            and all(item.get(field) == reviews[ask].get(field) for field in ("space", "key", "report"))}


def posted_backlog_approvals(entries: list[dict], retired: Mapping[str, datetime]) -> dict[str, dict]:
    return backlog_approval_references(entries, backlog_post_receipts(entries, retired).values())


def backlog_sends_in_progress(entries: list[dict]) -> dict[str, dict]:
    closed = withdrawal_times(entries)
    return backlog_approval_references(entries, (item for row in entries
                                       if (item := row.get("backlog_report") or {}).get("phase") == "sending"
                                       and isinstance(ask := item.get("ask"), str) and ask not in closed))


def backlog_approval_references(entries: list[dict], items: Iterable[dict]) -> dict[str, dict]:
    paired = {row["id"] for row in entries if row.get("id") and backlog_confirmation_pair(row)}
    references = {}
    for item in items:
        references[item["ask"]] = item
        if isinstance(source := item.get("approved_ask"), str):
            ask, _, number = source.partition(":")
            if ask in paired:
                references[ask] = item
            elif number.isdecimal():
                references[f"{ask}:{int(number)}"] = item
    return references


def backlog_approval_for(references: Mapping[str, dict], ref: str, *, scope: tuple[str, str] | None = None,
                         approval_only: bool = False) -> dict | None:
    ask, _, number = ref.partition(":")
    if number:
        part = int(number) if number.isdecimal() else None
        choices = [references.get(f"{ask}:{part}")] if part is not None else []
        if not approval_only or part == 1:
            choices.append(references.get(ask))
    else:
        choices = [references.get(ask), *(item for part, item in references.items() if part.startswith(f"{ask}:"))]
    return next((item for item in choices if item and (scope is None or (item.get("space"), item.get("key")) == scope)), None)


def ledger_owners(proposal_ids: list[str]) -> dict[str, str]:
    """The lane holding each proposal that has one, by adoption-triage's `ledger.py owner`; ADOPTION_TRIAGE_SCRIPT,
    ADOPTION_TRIAGE_EVENTS, and ADOPTION_TRIAGE_IMPORTS select another ledger, as adoption_handoff.py does."""
    script = Path(os.environ.get("ADOPTION_TRIAGE_SCRIPT") or LEDGER).expanduser()
    paths = [part for key, flag in (("ADOPTION_TRIAGE_EVENTS", "--events"), ("ADOPTION_TRIAGE_IMPORTS", "--imports"))
             if os.environ.get(key) for part in (flag, os.environ[key])]
    result = subprocess.run([sys.executable, str(script), *paths, "owner", "--json", *proposal_ids],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError((result.stderr or result.stdout).strip()[:300])
    return {view["proposal_id"]: view["owner"] for view in json.loads(result.stdout)["items"] if view["owner"]}


def close_held_notices(asks: list[OpenAsk], answers: Path) -> list[OpenAsk]:
    """Record answered each adoption notice whose proposals all have a lane in the ledger, naming the lanes;
    return the asks left open."""
    named = {ask.report["id"]: NOTICE_ID.findall(text) for ask in asks
             if (text := str(ask.report.get("text") or "")).startswith(NOTICE)}
    if not any(named.values()):
        return asks
    try:
        owners = ledger_owners(sorted({proposal for proposals in named.values() for proposal in proposals}))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"inbox-read: 台帳から担当を引けず、採用の通知を閉じなかった: {exc}", file=sys.stderr)
        return asks
    closed = set()
    for ask_id, proposals in named.items():
        if proposals and all(proposal in owners for proposal in proposals):
            note = "・".join(f"案 {proposal[:8]} の担当 {owners[proposal]}" for proposal in proposals)
            record_answers(answers, [ask_id], "inbox_read.py open-asks", note)
            print(f"inbox-read: 採用の通知 {ask_id} を閉じた（{note}）", file=sys.stderr)
            closed.add(ask_id)
    return [ask for ask in asks if ask.report["id"] not in closed]


def minutes_since(when: datetime | None, now: datetime) -> int | None:
    return None if when is None else int((now - when).total_seconds() // 60)


def checked_answer_ids(value: str, entries: list[dict]) -> list[str]:
    """Comma-separated `<ask id>` or `<ask id>:<question number>`, each naming one ask of the inbox, with
    the full ask id; an ask id may be its first ID_PREFIX_MIN or more characters, as handoffs print it."""
    asks = {str(item["id"]): item for item in entries if item.get("kind") == "ask" and item.get("id")}
    ids = []
    for answer in (part.strip() for part in value.split(",")):
        given, colon, number = answer.partition(":")
        found = [ask_id for ask_id in asks if names(ask_id, given)]
        if len(found) > 1:
            raise ValueError(f"ask id {given} names {len(found)} asks; pass more of one: " + ", ".join(found))
        if not found or colon and not (number.isdigit() and 1 <= int(number) <= len(questions_of(asks[found[0]]))):
            near = [] if found or len(given) < ID_PREFIX_MIN else [
                ask_id for ask_id in asks if ask_id.startswith(given[:ID_PREFIX_MIN])]
            raise ValueError(f"no ask in the inbox has id {answer}"
                             + (f"; asks starting with {given[:ID_PREFIX_MIN]}: {', '.join(near)}" if near else ""))
        ids.append(found[0] + (f":{number}" if colon else ""))
    return ids


def record_inbox_answers(args: argparse.Namespace, ids: list[str], entries: list[dict]) -> None:
    import answer_sync
    import lead_decisions

    handoff = answer_sync.handoff_keys(ids, entries, args.handed_off_file.expanduser(), args.handoffs_dir.expanduser())
    required = handoff.since
    decisions: dict[str, str | lead_decisions.Decision] = {}
    for value in args.decision:
        key, sep, text = value.partition("=")
        if not sep or not key.strip() or not text.strip() or key.strip() in decisions:
            raise ValueError("--decision requires one nonempty KEY=ANSWER per key")
        decisions[key.strip()] = text.strip()
    for path in args.decision_file:
        rows, bad = lead_decisions.answers(path.read_text(encoding="utf-8"))
        if bad or not rows:
            raise ValueError("invalid --decision-file" + ("".join(f"\nline {item.number}: {item.reason}"
                                                               for item in bad) or ": no answers"))
        for row in rows:
            if row.decision in decisions or row.decision not in required:
                raise ValueError(f"duplicate or unrelated decision: {row.decision}")
            if (since := required[row.decision]) and datetime.fromisoformat(row.decided_at) <= since:
                raise ValueError(f"{row.decision}: decided_at must be after the handoff")
            decisions[row.decision] = row
    if not required and not decisions:
        if ids:
            record_answers(answers_path(), ids, MANUAL_ANSWER, args.note)
        return
    try:
        answer_sync.record(ids, args.note, MANUAL_ANSWER, decisions=decisions, handoff=handoff,
                           state_file=args.state_file, decisions_file=args.decisions_file,
                           handed_off_file=args.handed_off_file)
    except answer_sync.MissingHandoffAnswers as error:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="decisions-", suffix=".jsonl",
                                         delete=False) as template:
            for key in error.keys:
                print(json.dumps({"decision": key, "answer": ""}, ensure_ascii=False), file=template)
        retry = [sys.executable, __file__, "answered", ",".join(ids), "--state-file", str(args.state_file.expanduser()),
                 "--decisions-file", str(args.decisions_file.expanduser()), "--handed-off-file", str(args.handed_off_file.expanduser()),
                 "--handoffs-dir", str(args.handoffs_dir.expanduser())]
        for value in args.decision:
            retry.extend(["--decision", value])
        for path in args.decision_file:
            retry.extend(["--decision-file", str(path)])
        if args.note:
            retry.extend(["--note", args.note])
        retry.extend(["--decision-file", template.name])
        raise ValueError(f"{error}\n{template.name} の answer を記入してください。\n{shlex.join(retry)}") from error


def print_answer_status(ids: list[str], entries: list[dict], answers: Mapping[str, dict]) -> None:
    asks = {item["id"]: item for item in entries if item.get("kind") == "ask" and item.get("id")}
    for key in ids:
        ask_id, _, part = key.partition(":")
        numbers = [int(part)] if part else list(range(1, len(questions_of(asks[ask_id])) + 1))
        records = answer_parts(ask_id, numbers, answers)
        if len(records) < (len(numbers) or 1):
            print(f"{key} 未回答")
        for record in {row["id"]: row for row in records}.values():
            body = record.get("note") or record.get("sent_text") or "本文なし"
            print(f"{key} 回答記録 {record.get('ts') or '-'} {record.get('how') or '-'}\n{body}")
    print("記録する場合は " + shlex.join(["inbox_read.py", "answered", ",".join(ids), "--note", "理由"]))


@dataclass(frozen=True)
class Reissue:
    """A later ask of the same lane that withdrew an ask (or some of its questions) or names its id and asks the same:
    the lane may have asked the question again, so an answer to the old ask may no longer fit."""
    id: str
    ts: str
    withdrawn: tuple[str, ...]  # what it withdrew of the ask with triage-notify --withdraws: "<id>" or "<id>:<n>"

    def covers(self, number: int | None) -> bool:
        """Whether it withdrew the whole ask, or its question `number`."""
        return any(":" not in value or number is not None and value.endswith(f":{number}") for value in self.withdrawn)

    def view(self) -> dict:
        return {"id": self.id, "ts": self.ts, "withdrew": list(self.withdrawn)}


def asks_again(ask: dict, later: dict, numbers: Collection[int] = ()) -> bool:
    """Whether a later ask that names this one repeats a question or header (of its questions `numbers`, else any). An ask
    without questions counts as repeated: its text cannot tell a new question from a mention. On 2026-12-24 an ask on
    another subject said "別の質問 c5213872 で伺っています", and the answer to c5213872 was held."""
    def titles(entry: dict, parts: Collection[int] = ()) -> set[tuple[str, str]]:
        return {(key, " ".join(str(question[key]).split()))
                for index, question in enumerate(questions_of(entry), 1)
                if isinstance(question, dict) and (not parts or index in parts)
                for key in ("question", "header") if question.get(key)}
    asked, asked_later = titles(ask, numbers), titles(later)
    return not asked or not asked_later or bool(asked & asked_later)


def reissues(ask_id: str, entries: list[dict], numbers: Collection[int] = ()) -> list[Reissue]:
    """Asks of the same worktree and repository sent after the ask with this full id that withdraw it or one of its
    questions (`triage-notify --withdraws`), or name its id in their text or questions and ask it again (asks_again),
    oldest first. `numbers` limits both to those questions of the ask; an ask without questions that names it
    replaces them all, since its text may change what the others ask. A handoff, which names every ask it carries, is not one."""
    asked = next((item for item in entries if item.get("kind") == "ask" and item.get("id") == ask_id), None)
    since = asked_at(asked) if asked else None
    if asked is None or since is None:
        return []
    found: list[tuple[datetime, Reissue]] = []
    for item in entries:
        at = asked_at(item) if item.get("kind") == "ask" and item.get("id") not in (None, ask_id) else None
        if (at is None or at <= since or is_handoff(item) or item.get("worktree") != asked.get("worktree")
                or (item.get("repo") or "") != (asked.get("repo") or "")):
            continue
        withdrawn = tuple(value for value in item.get("withdraws") or [] if isinstance(value, str)
                          and names(ask_id, value.partition(":")[0]))
        named = answer_evidence.names_id(json.dumps([item.get("text"), item.get("questions")], ensure_ascii=False),
                                         ask_id)
        reissue = Reissue(str(item["id"]), str(item.get("ts") or ""), withdrawn)
        replaced = any(reissue.covers(number) for number in numbers) if numbers else withdrawn
        if replaced or named and asks_again(asked, item, numbers):
            found.append((at, reissue))
    return [reissue for _, reissue in sorted(found, key=itemgetter(0))]


FOLLOWUP_KINDS = ("ask", "done", "info")


def followups(ask: dict, entries: list[dict]) -> list[dict]:
    """The asks, dones, and infos that the ask's host, repository, and worktree sent after it, in inbox order,
    leaving out handoffs."""
    later = False
    found = []
    for item in entries:
        if item is ask or item.get("id") == ask.get("id"):
            later = True
            continue
        if (later and item.get("kind") in FOLLOWUP_KINDS and not is_handoff(item)
                and item.get("worktree") == ask.get("worktree") and (item.get("repo") or "") == (ask.get("repo") or "")
                and (not item.get("host") or not ask.get("host") or item["host"] == ask["host"])):
            found.append(item)
    return found


def followup_line(item: dict) -> str:
    first = next((line.strip() for line in str(item.get("text") or "").splitlines() if line.strip()), "")
    return f"後続: {str(item.get('id'))[:8]} {item.get('ts') or '-'} {item.get('kind')}: {first[:100]}"


def answer_sender() -> dict[str, str | None]:
    """The answering worktree and conversation; unknown sessions never identify this run's own records."""
    worktree = os.environ.get("ORCA_WORKTREE_ID") or os.environ.get("ORCA_WORKTREE_PATH")
    path = Path(worktree.split("::", 1)[-1]).expanduser().absolute() if worktree else Path.cwd()
    session = (os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
               or os.environ.get("CLAUDE_SESSION_ID"))
    if not session and (pid := os.environ.get("CLAUDE_PID")):
        config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
        try:
            recorded = json.loads((config / "sessions" / f"{pid}.json").read_text(encoding="utf-8"))
            session = recorded.get("sessionId") if isinstance(recorded, dict) else None
        except (OSError, ValueError):
            pass
    return {"worktree": str(path), "session": session if isinstance(session, str) and session else None}


def same_answer_session(sender: Mapping[str, str | None] | None, source: Mapping[str, str | None]) -> bool:
    return bool(isinstance(sender, Mapping) and source.get("session") and sender.get("session") == source["session"]
                and sender.get("worktree") == source.get("worktree"))


def record_answers(path: Path, ids: list[str], how: str, note: str = "", *, at: str | None = None,
                   sender: Mapping[str, str | None] | None = None, sent_text: str | None = None,
                   answer_at: str | None = None, transcript_input: str | None = None,
                   decision_ids: Mapping[str, str] | None = None,
                   hold_id: str | None = None, hold_due_at: str | None = None,
                   notes: Mapping[str, str] | None = None, require_unanswered: Iterable[str] = ()) -> None:
    """Append one line per answered id with its source worktree/session; lock concurrent writers' lines whole.

    Both send and `answered` use this writer, so handoff can identify this run's own delivered answers.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = at or datetime.now().astimezone().isoformat(timespec="seconds")
    source = {**answer_sender(), "handle": os.environ.get("ORCA_TERMINAL_HANDLE")} if sender is None else sender
    note_by_id = dict.fromkeys(ids, note)
    note_by_id.update(notes or {})
    with path.resolve().with_suffix(".append.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if how == ANSWER_UNDO:
            answers = answer_records(path)
            for key in ids:
                whole = answers.get(key.partition(":")[0])
                if not reversible_mark(answers.get(key, {})) or (whole and not reversible_mark(whole)):
                    raise ValueError(f"{key}: 取り消せるのは inbox_read.py answered の手動記録だけです")
        required = set(require_unanswered)
        if required:
            closed = answered_ids(path)
            if any(key in closed or key.partition(":")[0] in closed for key in required):
                raise ValueError("すでに承認または補足が記録されています。--withdraws で確認全体を取り下げてから作り直してください。")
            ids = [key for key in ids if key not in closed and key.partition(":")[0] not in closed]
        lines = [json.dumps({"id": answer, "ts": stamp, "how": how, "sender": source,
                               **({"decision_ids": decision_ids} if decision_ids else {}),
                               **({"note": note_by_id[answer]} if note_by_id[answer] else {}),
                               **({"sent_text": sent_text} if sent_text is not None else {}),
                               **({"input": transcript_input} if transcript_input is not None else {}),
                               **({"hold_id": hold_id} if hold_id else {}),
                               **({"hold_due_at": hold_due_at} if hold_due_at else {}),
                               **({"answer_at": answer_at} if answer_at is not None else {})},
                            ensure_ascii=False) + "\n" for answer in ids]
        with writing(path, lines=lines) as write_file:
            if write_file:
                with path.open("a", encoding="utf-8") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX)
                    stream.write("".join(lines))
                    stream.flush()
                    os.fsync(stream.fileno())


def covering_claims(claims: dict[str, Claim], claimed: str, open_keys: frozenset[str]) -> list[Claim | None]:
    ask_id = claimed.split(":", 1)[0]
    covered = ([key for key in open_keys if key.startswith(f"{ask_id}:")] or [ask_id]) if claimed == ask_id \
        else [claimed]
    keys = dict.fromkeys(key if key in claims else ask_id for key in covered)
    return [claims.get(key) if key in open_keys else None for key in keys]


def overlapping_claims(claims: dict[str, Claim], claimed: str, open_keys: frozenset[str]) -> list[Claim]:
    return [claim for claim in covering_claims(claims, claimed, open_keys) if claim is not None]


def open_claim_keys(asks: Iterable[OpenAsk]) -> frozenset[str]:
    return frozenset(key for ask in asks for key in (
        ask.report["id"], *(f"{ask.report['id']}:{number}" for number in ask.open_questions)))


def claimant_pane() -> str | None:
    return os.environ.get("ORCA_PANE_KEY") or os.environ.get("ORCA_TERMINAL_HANDLE")


def claim_conflicts(claims: dict[str, Claim], ids: Iterable[str], by: str, open_keys: frozenset[str],
                    *, pane: str | None = None) -> list[Claim]:
    import ask_state

    return list({claim.id: claim for claimed in ids for claim in overlapping_claims(claims, claimed, open_keys)
                 if not ask_state.same_workspace(claim.by, by)
                 or (pane and claim.pane and pane != claim.pane)}.values())


@dataclass(frozen=True)
class ClaimPermission:
    allowed: bool
    reason: str
    previous: tuple[Claim, ...] | None = None


def claim_permissions(ids: Iterable[str], entries: list[dict], by: str, since: str | None = None, *,
                      state_file: Path | None = None, orca: str | None = None,
                      claims: dict[str, Claim] | None = None, open_keys: frozenset[str] = frozenset(),
                      take_over: bool = False, mixed_call: bool = False,
                      now: datetime | None = None) -> dict[str, ClaimPermission]:
    import ask_state
    import handoff
    import scan_sessions

    keys = list(ids)
    reports = {report.get("id"): report for report in entries if report.get("kind") == "ask"}
    superseded = superseded_backlog_asks(entries)
    gate = None
    hourly = triage_roles.load_roles().get("hourly")
    hourly_workspace = hourly.workspace if hourly else Path.home() / "orca/workspaces/orca/triage-hourly"
    hourly_reviews = not mixed_call and ask_state.same_workspace(by, str(hourly_workspace)) and all(
        backlog_confirmation(reports.get(key.partition(":")[0], {})) for key in keys)
    permissions = {}
    for key in keys:
        ask_id = key.partition(":")[0]
        if replacement := superseded.get(ask_id):
            permissions[key] = ClaimPermission(False, f"新しい確認 {replacement} を参照してください")
            continue
        report = reports.get(ask_id, {})
        if backlog_confirmation_pair(report) and not {f"{ask_id}:1", f"{ask_id}:2"} <= open_keys:
            permissions[key] = ClaimPermission(False, "この確認は受付を終了したか、片方の回答が記録されています")
            continue
        if backlog_confirmation(report) and key not in open_keys:
            permissions[key] = ClaimPermission(False, "この確認は受付を終了しています")
            continue
        sources = {str(report[field]) for field in ("handle", "worktree") if report.get(field)}
        if not sources:
            permissions[key] = ClaimPermission(True, "送り元の作業場・端末の記録なし")
            continue
        if gate is None:
            gate = handoff.lead_gate(since, allow_lead=by, state_file=state_file, orca=orca, sends_only=hourly_reviews)
        asked = asked_at(report)
        if reason := gate.recent_send(sources, after=asked):
            prefix = f"質問の受信（{asked.astimezone(scan_sessions.JST):%H:%M:%S}）以降に " if asked else ""
            permissions[key] = ClaimPermission(False, prefix + reason)
        elif backlog_confirmation(report) and ask_state.same_workspace(by, str(hourly_workspace)):
            permissions[key] = ClaimPermission(True, "Backlog の投稿承認は定時タブで確認")
        elif gate.stopped_watch and ask_id in gate.unseen:
            permissions[key] = ClaimPermission(True, gate.stopped_watch)
        elif not gate.refusal:
            permissions[key] = ClaimPermission(True, gate.stopped_reason)
        else:
            covered = covering_claims(claims or {}, key, open_keys)
            held = [claim for claim in covered if claim is not None]
            full_claim = len(covered) == len(held)
            if (gate.lead and full_claim and all(ask_state.same_workspace(claim.by, by)
                                           and claim.lead_takeover
                                           and ask_state.same_workspace(claim.lead_takeover, str(gate.lead))
                                           for claim in held)):
                permissions[key] = ClaimPermission(True, "同じ作業場が指揮の claim を引き取り済み")
                continue
            taken = [claim for claim in held if not ask_state.same_workspace(claim.by, by)]
            ages = [minutes_since(scan_sessions.parse_time(claim.at), now) for claim in taken] if take_over and now else []
            if (gate.lead and full_claim and ask_id in gate.unseen and ages
                    and all(ask_state.same_workspace(claim.by, str(gate.lead)) for claim in taken)
                    and all(age is not None and age >= REMIND_AFTER_MINUTES for age in ages)):
                minutes = min(age for age in ages if age is not None)
                permissions[key] = ClaimPermission(True, f"指揮が未読、指揮の claim から {minutes} 分経過", tuple(taken))
            else:
                permissions[key] = ClaimPermission(False, gate.refusal)
    return permissions


def check_claim_lead(ids: Iterable[str], entries: list[dict], by: str, since: str | None = None, *,
                    state_file: Path | None = None, orca: str | None = None,
                    claims: dict[str, Claim] | None = None, open_keys: frozenset[str] = frozenset(),
                    mixed_call: bool = False) -> None:
    refused = [f"{key}: {item.reason}" for key, item in claim_permissions(
        sorted(ids), entries, by, since, state_file=state_file, orca=orca,
        claims=claims, open_keys=open_keys, mixed_call=mixed_call).items() if not item.allowed]
    if refused:
        raise ValueError("\n".join([*refused, "指揮が伺うため、この回では重ねて伺わないでください"]))



def record_claims(path: Path, ids: list[str], by: str, open_keys: frozenset[str],
                  take_over: bool = False, *, expected: tuple[Claim, ...] | None = None,
                  live_inbox: Path | None = None, session: str | None = None, call: str | None = None,
                  checked_at: datetime | None = None, pane: str | None = None) -> list[Claim]:
    """Append one claim line per id under a lock, unless another worktree already claims an open ask or
    question they cover: then return those claims and write nothing, so two tabs never both go on to ask."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = (checked_at or datetime.now().astimezone()).isoformat(timespec="seconds")
    with ExitStack() as locks:
        if live_inbox is not None:
            inbox = locks.enter_context(live_inbox.open("rb"))
            fcntl.flock(inbox, fcntl.LOCK_SH)
        lock = locks.enter_context(path.with_name(path.name + ".lock").open("a+"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        if live_inbox is not None:
            answers = answers_path().resolve()
            answers.parent.mkdir(parents=True, exist_ok=True)
            log_lock = locks.enter_context(answers.with_suffix(".append.lock").open("a"))
            fcntl.flock(log_lock, fcntl.LOCK_EX)
            entries = inbox_entries(live_inbox)
            open_keys = open_claim_keys(open_asks(entries, answered_ids(answers) | set(withdrawal_times(entries))))
            paired = {entry["id"] for entry in entries if entry.get("id") and backlog_confirmation_pair(entry)}
            for ident in ids:
                ask_id = ident.partition(":")[0]
                if ident not in open_keys or (ask_id in paired and not {f"{ask_id}:1", f"{ask_id}:2"} <= open_keys):
                    raise ValueError(f"確認 {ident} は受付を終了したか、片方の回答が記録されています")
        stream = locks.enter_context(path.open("a+", encoding="utf-8")) if path.exists() else None
        if stream is not None:
            fcntl.flock(stream, fcntl.LOCK_EX)
        held = read_claims(path)
        taken = claim_conflicts(held, ids, by, open_keys, pane=pane)
        if session is not None:
            taken = list(dict.fromkeys([*taken, *(claim for ident in ids for claim in overlapping_claims(held, ident, open_keys)
                                                   if claim.session is not None
                                                   and (claim.session, claim.call) != (session, call))]))
        if expected is not None and set(taken) != set(expected):
            raise ValueError(f"{', '.join(ids)}: claim が更新されています。再確認してください")
        if taken and not take_over:
            return taken
        # Taking over an ask also takes its questions another worktree claimed one by one.
        replaced_parts = (claim.id for claimed in ids for claim in overlapping_claims(held, claimed, open_keys)
                          if take_over and claim.id.startswith(f"{claimed}:"))
        written = dict.fromkeys([*ids, *replaced_parts])
        lines = []
        for claimed in written:
            previous = held.get(claimed) or held.get(claimed.partition(":")[0])
            lead = expected[0].by if expected else previous.lead_takeover if previous and previous.by == by else None
            record: dict[str, str | None] = {"id": claimed, "by": by, "ts": stamp}
            if claimant_pane := pane or (previous.pane if previous and previous.by == by and not take_over else None):
                record["pane"] = claimant_pane
            if lead:
                record["lead_takeover"] = lead
            if session is not None:
                record.update(session=session, call=call)
            elif not take_over and previous and previous.by == by and previous.session is not None:
                record.update(session=previous.session, call=previous.call)
            lines.append(json.dumps(record, ensure_ascii=False) + "\n")
        with writing(path, lines=lines) as write_file:
            if write_file:
                if stream is None:
                    stream = locks.enter_context(path.open("a+", encoding="utf-8"))
                    fcntl.flock(stream, fcntl.LOCK_EX)
                stream.seek(0, os.SEEK_END)
                stream.writelines(lines)
                stream.flush()
                os.fsync(stream.fileno())
    return []


def claim_label(claim: Claim) -> str:
    """`伺い中 <worktree> <HH:MM>〜`, as open-asks prefixes a claimed ask."""
    if claim.inactive_minutes is not None:
        return f"伺っていない（claim のみ、{claim.inactive_minutes} 分）{claim.by}"
    try:
        since = f" {datetime.fromisoformat(claim.at):%H:%M}〜"
    except ValueError:
        since = ""
    return f"伺い中 {claim.by}{since}"


def checked_claims(claims: dict[str, Claim], now: datetime, orca: str, projects: Path) -> dict[str, Claim]:
    """A claim is no proof of a live question after its owner's turn ended fifteen minutes ago."""
    if not claims:
        return claims
    import handoff
    import scan_sessions
    try:
        rows = hourly_runtime.worktree_page(orca, timeout=scan_sessions.ORCA_TIMEOUT)["worktrees"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return claims
    inactive: dict[str, int] = {}
    for by in dict.fromkeys(claim.by for claim in claims.values()):
        matches = [row for row in rows if by in (row["path"], Path(row["path"]).name,
                                                f"{row.get('repo')}/{Path(row['path']).name}")]
        if len(matches) != 1:
            continue
        try:
            details = handoff.lead_details(projects.expanduser(), matches[0]["path"], orca, handoff.HANDOFFS)
        except (OSError, ValueError, KeyError, LookupError, subprocess.SubprocessError):
            continue
        agents = cast(list[dict], details["agents"])
        if details["pending_questions"] or not agents or any(agent["state"] != "done" for agent in agents):
            continue
        stopped = [scan_sessions.parse_time(agent.get("stopped_at")) for agent in agents]
        if any(at is None for at in stopped):
            continue
        last = max(at for at in stopped if at is not None)
        inactive[by] = int((now - last).total_seconds() // 60)
    return {key: replace(claim, inactive_minutes=min(inactive[claim.by], age))
            if claim.by in inactive and inactive[claim.by] > 15
            and (age := minutes_since(scan_sessions.parse_time(claim.at), now)) is not None and age > 15 else claim
            for key, claim in claims.items()}


def open_ask_view(ask: OpenAsk, now: datetime, claims: dict[str, Claim] | None = None,
                  answered: frozenset[str] = frozenset()) -> dict:
    report, claims = ask.report, claims or {}
    claimed = ask_claim(ask, claims)
    return {"id": report["id"], "ts": report.get("ts") or "", "host": report.get("host") or "",
            "waits_on": report.get("waits_on") or "",
            "source": source_of(report), "handle": report.get("handle") or "", "text": report.get("text") or "",
            "open_questions": [{**questions_of(report)[number - 1], "number": number,
                                "claimed": (found.view() if (found := question_claim(claims, report["id"], number))
                                            else None)} for number in ask.open_questions],
            "claimed": claimed.view() if claimed else None,
            "answered_questions": [number for number in range(1, len(questions_of(report)) + 1)
                                   if f"{report['id']}:{number}" in answered],
            "age_minutes": minutes_since(ask.at, now)}


def open_ask_status(row: dict) -> str:
    def label(claim: dict) -> str:
        return claim_label(Claim(row["id"], claim["by"], claim["at"], claim.get("inactive_minutes")))

    parts = [f"Q{number} 回答済み" for number in row.get("answered_questions", [])]
    if claim := row.get("claimed"):
        parts.append(label(claim))
    else:
        parts.extend(f"Q{part['number']} {label(part['claimed'])}" for part in row.get("open_questions", [])
                     if part.get("claimed"))
    return " | ".join(parts)


def pending_questions(asks: list[OpenAsk]) -> list[PendingQuestion]:
    """The unanswered structured questions of the open asks, oldest ask first."""
    return [PendingQuestion(f"{ask.report['id']}:{number}", ask.report, questions_of(ask.report)[number - 1])
            for ask in asks for number in ask.open_questions]


def ask_user_question(question: dict) -> dict:
    """AskUserQuestion's question: its context and impact before it, the issue named after it, and the
    recommended option first and marked."""
    recommended = question.get("recommended")
    options = sorted(question["options"], key=lambda option: option["label"] != recommended)
    return {"question": answer_evidence.shown_question(question), "header": question["header"],
            "multiSelect": bool(question.get("multiSelect")),
            "options": [{"label": option["label"] + (RECOMMENDED_MARK if option["label"] == recommended else ""),
                         "description": option["description"]} for option in options]}


def question_batch(questions: list[PendingQuestion], after: str | None = None,
                   order: list[str] | None = None, claims: dict[str, Claim] | None = None,
                   provider: str = "claude", *, by: str | None = None, ask_id: str | None = None,
                   pane: str | None = None) -> dict:
    """The next questions after the id `after` in `order` (every structured question, answered or not, so
    a batch answered since it was printed still pages on), with where each came from and what is left.
    A question another worktree claimed is left out and listed under `claimed`."""
    import ask_state

    if ask_id is not None:
        questions = [question for question in questions if question.report["id"] == ask_id]
    claims = claims or {}
    taken = {question.id: claim for question in questions
             if (claim := question_claim(claims, question.report["id"], int(question.id.rsplit(":", 1)[1])))}
    own = {key for key, claim in taken.items() if by and (not pane or not claim.pane or pane == claim.pane) and (
        ask_state.same_workspace(claim.by, by) or ask_state.same_workspace(by, claim.by))}
    taken = {key: claim for key, claim in taken.items() if key not in own}
    claimed = [{"id": question_id, **claim.view()} for question_id, claim in taken.items()]
    pairs = {question.report["id"] for question in questions if backlog_confirmation_pair(question.report)}
    pending = {question.id for question in questions}
    incomplete = {ask_id for ask_id in pairs if not {f"{ask_id}:1", f"{ask_id}:2"} <= pending}
    claimed_pairs = {question_id.partition(":")[0] for question_id in taken} & pairs
    claude_only = pairs if provider == "codex" else set()
    blocked_pairs = incomplete | claimed_pairs | claude_only
    questions = [question for question in questions
                 if question.id not in taken and question.report["id"] not in blocked_pairs]
    if after is not None:
        order = order if order is not None else [question.id for question in questions]
        if after not in order:
            raise ValueError(f"no structured question has id {after}")
        place = {question_id: index for index, question_id in enumerate(order)}
        cursor = place[after]
        previous_ask, _, number = after.partition(":")
        if number == "1" and previous_ask in pairs - blocked_pairs:
            cursor -= 1
        questions = [question for question in questions if place.get(question.id, -1) > cursor]
    batch = questions if ask_id is not None else questions[:QUESTIONS_PER_BATCH]
    if batch and batch[-1].report["id"] in pairs and batch[-1].id.endswith(":1"):
        batch.pop()
    left = len(questions) - len(batch)
    shown = [ask_user_question(question.question) for question in batch]
    from triage_providers import adapter
    if format_question := adapter(provider).format_question:
        shown = [format_question(question.id, prompt) for question, prompt in zip(batch, shown)]
    return {
        "questions": shown,
        "items": [{"id": question.id, "source": source_of(question.report), "host": question.report.get("host") or "",
                   "handle": question.report.get("handle") or "", "ts": question.report.get("ts") or "",
                   "issue": question.question.get("issue") or "",
                   **({"claimed_by_self": True} if question.id in own else {})} for question in batch],
        "remaining": left, "next_after": batch[-1].id if left else None, "claimed": claimed,
        **({"incomplete_backlog_reviews": sorted(incomplete)} if incomplete else {}),
        **({"claude_only_backlog_reviews": sorted(claude_only)} if claude_only else {}),
    }


def entry(raw: bytes) -> dict | None:
    try:
        item = json.loads(raw)
    except ValueError:
        return None
    return item if isinstance(item, dict) else None


def end_past(inbox: Path, start: int, skip: Callable[[dict], bool]) -> int:
    """The offset after the complete entries from `start` that `skip` accepts, up to the first it does not
    (or a damaged line), so no other entry is passed over."""
    data = inbox.read_bytes()
    lines = data[start:complete_end(data)].splitlines(keepends=True)
    return start + sum(map(len, takewhile(lambda raw: (item := entry(raw)) is not None and skip(item), lines)))


def unread_asks(inbox: Path, cursor: Path, mine: Sender | None = None) -> list[str]:
    """Return lane names for complete ask records after the acknowledged position, leaving out those
    `mine` sent: a tab's own ask is not one it has to read."""
    _, data, complete = pending_bytes(inbox, cursor)
    return [str(item.get("worktree") or item.get("handle") or "unknown")
            for item in map(entry, data[:complete].splitlines())
            if item and item.get("kind") == "ask" and not (mine and mine.sent(item))]


def save(cursor: Path, position: int, exclusive: bool = False) -> None:
    cursor.parent.mkdir(parents=True, exist_ok=True)
    if exclusive:
        with cursor.open("x") as stream:
            stream.write(str(position))
    else:
        temporary = cursor.with_name(cursor.name + ".tmp")
        temporary.write_text(str(position))
        temporary.replace(cursor)


def holds_path() -> Path:
    return Path(os.environ.get("TRIAGE_HOLDS") or HOLDS)


def events_path() -> Path:
    return Path(os.environ.get("ORCA_BOARD_EVENTS") or EVENTS).expanduser()


def held_until_signal(me: str, holds: Path) -> dict[str, str]:
    """The lanes on hold until this tab signals their release (`send --hold-until signal:<this tab>`):
    hold id by the held lane's handle."""
    return {str(row["handle"]): str(row["id"]) for row in hold_rows(holds)
            if row["condition_kind"] == "signal" and row["condition_value"] == me
            and row["status"] in ("staged", "active")}


def sends_to(me: str, handles: set[str], events: Path) -> dict[str, list[datetime]]:
    found: dict[str, list[datetime]] = {handle: [] for handle in handles}
    if not events.exists():
        return found
    mine = json.dumps(me).encode()
    with events.open("rb") as stream:
        for raw in stream:
            if mine not in raw:
                continue
            item = entry(raw)
            if (item and item.get("type") == "send" and item.get("from") == me and item.get("to") in found
                    and (sent := asked_at(item))):
                found[item["to"]].append(sent)
    return found


BOARD_SENDER = "三浦さん（ボード）"
BOARD_SENDER_MARKERS = tuple(json.dumps(BOARD_SENDER, ensure_ascii=ascii_only).encode()
                             for ascii_only in (False, True))


def board_sends(events: Path, offset: int) -> tuple[int, list[tuple[str, str]]]:
    sends = []
    try:
        with events.open("rb") as stream:
            if offset > stream.seek(0, os.SEEK_END):
                offset = 0
            stream.seek(offset)
            for raw in stream:
                if not raw.endswith(b"\n"):
                    break
                offset += len(raw)
                if (any(marker in raw for marker in BOARD_SENDER_MARKERS) and (item := entry(raw))
                        and item.get("type") == "send" and item.get("from") == BOARD_SENDER
                        and item.get("to") and not str(item.get("text") or "").startswith(f"{BOARD_SENDER}からの指示 [")):
                    sends.append(item)
    except FileNotFoundError:
        return offset, []
    ids = {item["intent_id"] for item in sends if item.get("intent_id")}
    intents = {}
    if ids:
        journal = events.with_name(events.name + ".delivery")
        try:
            with journal.open("rb") as stream:
                for raw in stream:
                    if (item := entry(raw)) and item.get("type") == "send-intent" and item.get("id") in ids:
                        intents[item["id"]] = item
        except FileNotFoundError:
            pass
    waits = []
    for send in sends:
        at = asked_at(intents.get(send.get("intent_id"), send)) or asked_at(send)
        if at:
            waits.append((str(send["to"]), at.isoformat()))
    return offset, waits


def board_replies(events: Path, state: dict, reports: list[dict], new_data: bytes) -> dict[str, tuple[dict, str]]:
    initial = "offset" not in state
    offset, new_waits = board_sends(events, state.get("offset", 0))
    pending: dict[str, list[datetime]] = {}
    for handle, ts in [*state.get("pending", []), *new_waits]:
        pending.setdefault(handle, []).append(datetime.fromisoformat(ts))
    notified = set(state.get("notified", []))
    replies = {}
    if pending:
        fresh = {item.get("id") for raw in new_data.splitlines() if (item := entry(raw))} if initial else set()
        for report in reports:
            handle = str(report.get("handle") or "")
            if (handle not in pending or report.get("kind") != "info" or not (identifier := report.get("id"))
                    or report.get("step") in ("board-answer", "board-answer-recorded")
                    or not (reported := asked_at(report))):
                continue
            sent = max((at for at in pending[handle] if at <= reported), default=None)
            if sent is None:
                continue
            remaining = [at for at in pending.pop(handle) if at > reported]
            if remaining:
                pending[handle] = remaining
            if identifier not in notified and (not initial or identifier in fresh):
                replies[identifier] = (report, f"{sent.astimezone():%H:%M} のボードの回答への返事")
            notified.add(identifier)
    state.update(offset=offset, pending=[[handle, at.isoformat()] for handle, times in pending.items() for at in times],
                 notified=sorted(notified))
    return replies


def last_reports(inbox: Path, end: int) -> dict[str, dict]:
    """Each lane's last report before byte `end`, by handle."""
    with inbox.open("rb") as stream:
        data = stream.read(end)
    return {str(item["handle"]): item for item in map(entry, data.splitlines()) if item and item.get("handle")}


def waited_reasons(items: list[dict], previous: dict[str, dict], me: str) -> list[str | None]:
    """Why this tab waits on each info of `items` (None for the rest): the lane is on hold until this tab's release
    signal, or the info is the lane's first report since this tab last sent to it. `previous` holds each lane's
    report before `items`."""
    held = held_until_signal(me, holds_path())
    sends = sends_to(me, {str(item["handle"]) for item in items if item.get("handle")}, events_path())
    reasons: list[str | None] = []
    for item in items:
        handle, reason = str(item.get("handle") or ""), None
        if handle and item.get("kind") == "info":
            reported, since = asked_at(item), previous.get(handle)
            since_at = asked_at(since) if since else None
            replied = [sent for sent in sends.get(handle, [])
                       if (reported is None or sent <= reported) and (since_at is None or sent > since_at)]
            if handle in held:
                reason = f"待機 {held[handle]} の解除待ち"
            elif replied:
                reason = f"{max(replied).astimezone():%H:%M} の send への返事"
        if handle:
            previous[handle] = item
        reasons.append(reason)
    return reasons


def new_lines(inbox: Path, start: int, data: bytes, me: str | None, *,
              confirmed_through: int = 0,
              replies: dict[str, tuple[dict, str]] | None = None) -> list[tuple[str, bool]]:
    """A summary line per new ask, board answer and done, and per info this tab waits on (`waited_reasons`) with its reason,
    each with whether it needs the short batching interval."""
    items, ends = [], []
    end = start
    for raw in data.splitlines(keepends=True):
        end += len(raw)
        if item := entry(raw):
            items.append(item)
            ends.append(end)
    waits_on = me and any(item.get("kind") == "info" for item in items)
    reasons = waited_reasons(items, last_reports(inbox, start), me) if waits_on else [None] * len(items)
    replies = dict(replies or {})
    lines = []
    for item, reason, end in zip(items, reasons, ends):
        if reply := replies.pop(item.get("id"), None):
            reason = reply[1]
        immediate_info = item.get("kind") == "info" and item.get("step") in {"board-answer", "hold-release"}
        shared = item.get("kind") in WATCHED_KINDS or immediate_info
        if (shared and end > confirmed_through) or (reason and not shared):
            line = summary_line(item) + (f"  [{reason}]" if reason else "")
            lines.append((line, item.get("kind") == "ask" or immediate_info))
    lines.extend((f"{summary_line(report)}  [{reason}]", False) for report, reason in replies.values())
    return lines


def batch_line(lines: list[str]) -> str:
    """One notice: the line itself, or 「<n> 件:」 and the lines joined by ' ｜ '."""
    return lines[0] if len(lines) == 1 else f"{len(lines)} 件: " + " ｜ ".join(lines)


def watch_state(cursor: Path) -> Path:
    return cursor.with_name(cursor.name + ".watch.json")


def confirmed_watch_state(cursor: Path) -> Path:
    return cursor.with_name(cursor.name + ".confirmed.json")


def watch_cursors(cursor: Path) -> list[Path]:
    cursor = cursor.expanduser()
    return [cursor, *(lock.with_name(lock.stem) for lock in cursor.parent.glob(f"{cursor.name}.term_*.lock"))]


def watch_status(cursor: Path) -> dict[str, bool | str | None]:
    active = False
    exits = []
    for scoped in watch_cursors(cursor):
        path = scoped.with_name(scoped.name + ".lock")
        try:
            with path.open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except FileNotFoundError:
            pass
        except BlockingIOError:
            active = True
        _, _, last_exit = load_watch_state(scoped)
        if last_exit:
            exits.append(last_exit)
    return {"active": active, "last_exit_at": max(exits, key=datetime.fromisoformat, default=None)}


def load_watch_state(cursor: Path) -> tuple[set[str], set[tuple[str, str, str]], str | None]:
    """The asks already reminded of and the claims already shown, so a restarted watch does not repeat them."""
    try:
        state = json.loads(watch_state(cursor).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set(), set(), None
    return set(state["reminded"]), {tuple(key) for key in state["announced"]}, state.get("last_exit_at")


def save_watch_state(cursor: Path, reminded: set[str], announced: set[tuple[str, str, str]],
                     open_ids: set[str], last_exit_at: str | None, *, position: int | None = None) -> None:
    save_watch_checkpoint(watch_state(cursor), {
        "reminded": sorted(reminded & open_ids),
        "announced": sorted(key for key in announced if key[0] in open_ids),
        "last_exit_at": last_exit_at, "position": position,
    })


def save_watch_checkpoint(path: Path, state: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def inherit_lead_watch(cursor: Path, seed: Path, reminded: set[str], announced: set[tuple[str, str, str]]) -> int:
    initialized = cursor.exists()
    try:
        confirmed_through = int(seed.read_text().strip())
    except FileNotFoundError:
        if not initialized:
            raise
        confirmed_through = 0
    if not initialized:
        save(cursor, confirmed_through)
    for prior in watch_cursors(seed):
        try:
            state = json.loads(confirmed_watch_state(prior).read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        confirmed_through = max(confirmed_through, state["position"])
        reminded.update(state["reminded"])
        announced.update(tuple(key) for key in state["announced"])
    return confirmed_through


def process_parent(pid: int) -> tuple[int, str] | None:
    try:
        out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=2).stdout.strip()
        if not out:
            return None
        ppid_str, _, comm = out.partition(" ")
        return (int(ppid_str), Path(comm.strip()).name) if ppid_str.isdigit() else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def effective_parent_pid(ppid: int) -> int:
    pid = ppid
    visited: set[int] = set()
    while pid > 1 and pid not in visited:
        visited.add(pid)
        parent = process_parent(pid)
        if parent is None:
            return pid
        grandparent, comm = parent
        if comm not in ("uv", "env"):
            return pid
        pid = grandparent
    return pid


def watch_process_info(pid: int) -> tuple[int, str] | None:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    try:
        out = subprocess.run(["ps", "-o", "ppid=,args=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=2).stdout.strip()
        if not out:
            return None
        ppid_str, _, cmd = out.partition(" ")
        return (int(ppid_str), cmd.strip()) if ppid_str.isdigit() else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def format_watch_lock_error(cursor: Path, raw: str) -> str:
    fallback = f"another watch reads {cursor}: stop it before starting this one"
    if not raw:
        return fallback
    try:
        info = json.loads(raw)
    except ValueError:
        return fallback
    if not isinstance(info, dict) or not isinstance(pid := info.get("pid"), int) or isinstance(pid, bool):
        return fallback
    proc = watch_process_info(pid)
    if proc is None:
        return fallback
    live_parent, cmd = proc
    if "inbox_read.py" not in cmd or "watch" not in cmd.split():
        return fallback
    ppid = effective_parent_pid(live_parent)
    details: list[str] = []
    if ppid == 1:
        details.append("親 PID 1＝起動元の shell が終了した孤立プロセス")
    else:
        details.append(f"親 PID {ppid}")
    if started := info.get("started_at"):
        try:
            started_label = datetime.fromisoformat(str(started)).astimezone().strftime("%H:%M:%S")
        except ValueError:
            started_label = str(started)
        details.append(f"{started_label} 開始")
    if handle := info.get("handle"):
        details.append(f"端末 {handle}")
    meta = f"（{'、'.join(details)}）" if details else ""
    return (f"another watch reads {cursor}: PID {pid}{meta}。"
            f"kill {pid} で止めてから起動してください"
            "（命令行は inbox_read.py watch なので pkill -f 'inbox watch' は一致しません）")


def watch(inbox: Path, cursor: Path, answers: Path, options: WatchOptions, *, seed: Path | None = None,
          acknowledge: bool = False) -> None:
    """Print each new ask, board answer and done, and each info this tab waits on, whatever its source, then each ask unanswered
    `remind_after` minutes, once per ask; the lines that come within `batch_seconds` go out as one line, or within
    `hold_seconds` while none of them is a new ask or board answer.
    The cursor and the reminded asks are saved only once that line is out, so a watch stopped earlier misses
    nothing; with `exit_on_event` the watch then ends."""
    if not (cursor.exists() or seed and seed.exists()):
        raise ValueError(f"watch reads only after an initialized cursor: run initialize with "
                         f"TRIAGE_READ_OFFSET={seed or cursor} first")
    if acknowledge and seed is None:
        raise ValueError("--acknowledge requires the lead watch cursor and an Orca terminal")
    # The tab starts the watch again each time it ends; a second one would print every line twice.
    with cursor.with_name(cursor.name + ".lock").open("a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.seek(0)
            raise ValueError(format_watch_lock_error(cursor, lock.read().strip())) from None
        lock_info = {
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "handle": os.environ.get("ORCA_TERMINAL_HANDLE") or "",
        }
        lock.seek(0)
        lock.truncate()
        lock.write(json.dumps(lock_info, ensure_ascii=False))
        lock.flush()
        try:
            if acknowledge:
                state_file = watch_state(cursor)
                state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
                if (position := state.get("position")) is None:
                    raise ValueError("this terminal has no watch notification to acknowledge")
                save_watch_checkpoint(confirmed_watch_state(cursor), state)
                print(f"acknowledged watch notifications through {position}")
                return
            reminded, announced, last_exit = load_watch_state(cursor)
            confirmed_through = inherit_lead_watch(cursor, seed, reminded, announced) if seed is not None else 0
            me = os.environ.get("ORCA_TERMINAL_HANDLE")
            if not me:
                print("watch: ORCA_TERMINAL_HANDLE が無いため、待っている info を選べない（ask・ボード回答・done のみ通知）",
                      file=sys.stderr)
            position = saved = int(cursor.read_text().strip())
            board_checkpoint = cursor.with_name(cursor.name + ".board-replies.json")
            try:
                board = json.loads(board_checkpoint.read_text(encoding="utf-8")) if me else {}
            except FileNotFoundError:
                board = {}
            saved_board = board.copy()
            batch: list[str] = []
            urgent = False
            batch_started = 0.0
            while True:
                if options.exit_on_event and effective_parent_pid(os.getppid()) == 1:
                    return
                data = bytes_after(inbox, position)
                complete = complete_end(data)
                entries = inbox_entries(inbox, through=position + complete)
                replies = board_replies(events_path(), board, entries, data[:complete]) if me else {}
                tagged = new_lines(inbox, position, data[:complete], me, confirmed_through=confirmed_through,
                                   replies=replies)
                lines = [line for line, _ in tagged]
                urgent = urgent or any(immediate for _, immediate in tagged)
                position += complete
                now = datetime.now().astimezone()
                claims = read_claims(claims_path())
                closed = answered_ids(answers) | withdrawal_times(entries).keys()
                failed = undelivered_answers(entries, closed)
                asks = unanswered_asks(entries, frozenset(closed), failed)
                reminder_ids = {ask.report["id"] for ask in asks}
                for item in failed:
                    refs = ",".join(item.asks)
                    key = f"board-answer {refs} {item.received_at}"
                    reminder_ids.add(key)
                    age = minutes_since(asked_at({"ts": item.received_at}), now)
                    if age is not None and age >= options.remind_after and key not in reminded:
                        reminded.add(key)
                        lines.append(f"回答済み・未配信 {age} min: ask {refs} | {item.lane} | open-asks --undelivered")
                for ask in asks:
                    claim = ask_claim(ask, claims)
                    if claim:
                        if (key := (ask.report["id"], claim.by, claim.at)) not in announced:
                            announced.add(key)
                            lines.append(f"伺い中 {claim.by}: {summary_line(ask.report)}")
                        continue
                    age = minutes_since(ask.at, now)
                    if age is not None and age >= options.remind_after and ask.report["id"] not in reminded:
                        reminded.add(ask.report["id"])
                        lines.append(f"unanswered {age} min: {summary_line(ask.report)}")
                if lines and not batch:
                    batch_started = time.monotonic()
                batch.extend(lines)
                gather = options.batch_seconds if urgent else max(options.batch_seconds, options.hold_seconds)
                if options.once or not batch or time.monotonic() - batch_started >= gather:
                    if batch:
                        print(batch_line(batch), flush=True)
                        if options.exit_on_event:
                            last_exit = now.isoformat(timespec="seconds")
                        save_watch_state(cursor, reminded, announced, reminder_ids, last_exit,
                                         position=position)
                    if batch or position != saved:
                        save(cursor, position)
                        saved = position
                    if board != saved_board:
                        save_watch_checkpoint(board_checkpoint, board)
                        saved_board = board.copy()
                    if options.once or batch and options.exit_on_event:
                        return
                    batch = []
                    urgent = False
                time.sleep(options.interval)
        finally:
            lock.seek(0)
            lock.truncate()
            lock.flush()


def owner_line(run: dict) -> str:
    """The run as `hourly_runs.py` lists it: scheduled time, status, start, pane, and transcript (its session)."""
    import hourly_runs  # here: it imports scan_sessions, which imports this module

    try:
        return hourly_runs.run_of(run, Path.home()).line()
    except (OSError, ValueError) as error:
        return f"pane {run.get('terminalPaneKey') or '-'}, {run.get('status') or '-'}; transcript unread: {error}"


def later_runs(orca: str, tool: str) -> list[dict]:
    try:
        return hourly_runtime.later_runs(orca)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        print(f"{tool}: 後の定時の回を Orca から読めなかった: {error}", file=sys.stderr)
        return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest="action", required=True)
    read_command = actions.add_parser("read", help="show complete new lines without changing the cursor; "
                                                   "NEXT_OFFSET only without --kind, --source, --id, --since, "
                                                   "and --text")
    read_command.add_argument("--brief", action="store_true", help="show only the first 160 characters of info")
    read_command.add_argument("--kind", type=report_kinds, help="filter by comma-separated ask,done,info")
    read_command.add_argument("--source", help="filter by exact repo/worktree (or worktree for older entries); a "
                                               "worktree name alone also reads its repo/worktree when one repo has "
                                               "it, and a source no entry has names the near ones on stderr")
    read_command.add_argument("--since", type=since_position, metavar="HH:MM|ISO|OFFSET",
                              help="read from a time or a NEXT_OFFSET, including acknowledged entries; "
                                   "HH:MM means its most recent local occurrence; prints no NEXT_OFFSET")
    read_command.add_argument("--summary", action="store_true",
                              help="show one line per entry with its id and a 160-character excerpt")
    picked = read_command.add_mutually_exclusive_group()
    picked.add_argument("--id", type=entry_ids, dest="ids",
                        help="show only these comma-separated entry ids, in full, wherever the cursor stands "
                             "(acknowledged ones marked 既読); an id may be its first 8 or more characters, "
                             "and one naming several entries lists them and prints nothing")
    picked.add_argument("--text", metavar="WORD",
                        help="search every entry's whole text and structured questions, ignoring case, wherever "
                             "the cursor stands: print each match's header (id, time, source; acknowledged ones "
                             "marked 既読) and the lines holding WORD")
    watch_command = actions.add_parser(
        "watch", help="the lead's watch: print a summary line per new ask, board answer and done, and per info this tab "
                      "($ORCA_TERMINAL_HANDLE) waits on: from a lane on hold until its release signal "
                      "(send --hold-until signal:<this tab>), or a lane's first report since this tab sent to it; "
                      "print `unanswered <n> min: <line>` once per ask left unanswered --remind-after minutes; "
                      "the lines within --batch-seconds go out as one line, and the cursor moves only then")
    watch_command.add_argument("--interval", type=float, default=10, help="seconds between reads (default: 10)")
    watch_command.add_argument("--batch-seconds", type=float, default=30,
                               help="seconds to gather lines into one line (default: %(default)s)")
    watch_command.add_argument("--hold-seconds", type=float,
                               help="seconds to keep lines other than a new ask or board answer; either "
                                    f"uses --batch-seconds (default hold: {WAKING_HOLD_SECONDS} with --exit-on-event, "
                                    "whose line wakes the tab; otherwise 0, the --batch-seconds behavior)")
    watch_command.add_argument("--remind-after", type=int, default=REMIND_AFTER_MINUTES,
                               help="minutes before an unanswered ask is named (default: %(default)s)")
    ending = watch_command.add_mutually_exclusive_group()
    ending.add_argument("--once", action="store_true", help="read once and exit")
    ending.add_argument("--acknowledge", action="store_true",
                        help="confirm this lead terminal's last watch notification after reading its output")
    ending.add_argument("--exit-on-event", action="store_true",
                        help="exit after the first line: run it as a background command, which has no deadline "
                             "in a local session and wakes the tab when it exits, and start it again then")
    open_command = actions.add_parser("open-asks", help="list asks not answered yet, oldest first, one summary "
                                                        "line each after `unanswered <n> min:`; first record "
                                                        "answered each adoption notice whose proposals have a lane "
                                                        "in the ledger (`ledger.py owner`), naming the lane on stderr")
    open_command.add_argument("--json", action="store_true",
                              help="print a JSON list of {id, ts, host, source, handle, text, open_questions, "
                                   "age_minutes} instead; open_questions holds each unanswered question's "
                                   "number, header, question, options, and recommended")
    open_command.add_argument("--undelivered", action="store_true",
                              help="list the lead's confirmed board delivery failures with exact answers and resend commands")
    open_command.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"))
    open_command.add_argument("--out", type=Path, metavar="FILE",
                              help="atomically write JSON to FILE instead of stdout (implies --json)")
    open_command.add_argument("--claude-projects", type=Path, default=Path("~/.claude/projects"),
                              help="transcripts used to check whether a claimed question is still being asked")
    lane_answers = actions.add_parser("lane-answers", help="report transcript evidence for the specified local asks")
    lane_answers.add_argument("ids", nargs="+", metavar="ASK_ID")
    lane_answers.add_argument("--candidates", action="store_true", help="return all inputs for controller delivery matching")
    answered = actions.add_parser("answered", help="check answer status, mark with --note, or undo a manual mark")
    answered.add_argument("ids", nargs="?", help="comma-separated ask ids, or <ask id>:<question number>")
    answered.add_argument("--before", help="instead, every open ask asked before this ISO time")
    answered.add_argument("--note", default="", help="why, kept with the record")
    answered.add_argument("--undo", metavar="REASON", help="undo a manual mark and append the reason to its history")
    answered.add_argument("--decision", action="append", default=[], metavar="KEY=ANSWER",
                          help="answer each decision of a keyed handoff explicitly; repeat per key")
    answered.add_argument("--decision-file", type=Path, action="append", default=[], metavar="FILE",
                          help="answers to this handoff's keys as lead_decisions.py record-many JSON Lines; repeat per file")
    answered.add_argument("--state-file", type=Path, default=Path("~/.cache/orca-session-triage/hourly-state.json"))
    answered.add_argument("--handed-off-file", type=Path, default=Path("~/.cache/orca-session-triage/handed-off.jsonl"))
    answered.add_argument("--handoffs-dir", type=Path, default=Path("~/.cache/orca-session-triage/handoffs"))
    answer_evidence.add_arguments(answered)
    claim = actions.add_parser("claim", help="record that a worktree is asking the user these asks now, before "
                                             "it asks: open-asks marks them 伺い中, watch stops reminding of "
                                             "them, and questions omits them unless --by matches. Each claimed "
                                             "Backlog review pair also prints one AskUserQuestion JSON line")
    claim.add_argument("ids", nargs="+", help="ask IDs separated by spaces or commas; use <ask id>:<question number> for one question")
    claim.add_argument("--by", required=True, help="the worktree asking them")
    claim.add_argument("--take-over", action="store_true",
                       help="claim them even though another worktree claims one; only when it is not asking")
    claim.add_argument("--since", metavar="HH:MM|ISO",
                       help="refuse lead sends at or after both this time and the ask")
    questions = actions.add_parser(
        "questions", help="print, as JSON, the next 4 unanswered structured questions: `questions` to pass to "
                          "AskUserQuestion, `items` naming each one's id and source, `remaining`, and "
                          "`next_after` for the following batch")
    page = questions.add_mutually_exclusive_group()
    page.add_argument("--after", metavar="ID", help="start after this question id (a batch's next_after)")
    page.add_argument("--id", action="append", metavar="ASK_ID[,ASK_ID]",
                      help="only the named asks' unanswered questions, without pagination; repeat or separate IDs with commas")
    questions.add_argument("--by", metavar="WORKTREE", help="include this worktree's own claims")
    from triage_providers import PROVIDERS
    questions.add_argument("--provider", choices=PROVIDERS, default="claude",
                           help="format the batch for the provider's native input tool")
    ack = actions.add_parser("ack", help="acknowledge the byte position printed by an unfiltered read")
    ack.add_argument("position", type=int)
    actions.add_parser("initialize", help="set a new cursor at the current complete end")
    given = sys.argv[1:] if argv is None else argv
    if given[:1] and given[0] in HARNESS_INBOX_ONLY:
        print(f"inbox_read.py: {given[0]} is not an inbox_read.py action; run the harness command: "
              f"{shlex.join(['inbox', *given])}", file=sys.stderr)
        return 2
    args = parser.parse_args(argv)
    if args.action == "answered" and (args.ids is None) == (args.before is None):
        parser.error("answered takes ids or --before, not both")
    if args.action == "read" and args.text is not None and not args.text.strip():
        parser.error("--text needs a word to search for")
    inbox, cursor = paths()
    try:
        # watch skips info as it advances: on the scheduled run's cursor it would hide them from that run.
        if args.action == "watch" and not os.environ.get("TRIAGE_READ_OFFSET"):
            raise ValueError("watch needs a cursor of its own: set TRIAGE_READ_OFFSET")
        if args.action == "ack" and not os.environ.get("TRIAGE_READ_OFFSET"):
            mine, owner = hourly_runtime.cursor_owner(os.environ.get("ORCA_CLI_COMMAND", "orca"))
            if not mine:
                # After the Mac sleeps, several scheduled tabs run at once: name the one that owns the cursor.
                named = (f" ({owner_line(owner)}), not this tab (pane {os.environ.get('ORCA_PANE_KEY') or '-'})"
                         if owner else "")
                raise ValueError(f"the default inbox cursor belongs to the latest scheduled triage tab{named}; "
                                 "read without it: ~/.local/share/eotel-harness/current/bin/inbox --since HH:MM --wt NAME "
                                 "(HH:MM: when this run began; NAME: the worktree whose reports to read), "
                                 "or read --since HH:MM")
        if args.action == "read":
            source = SourceFilter.of(args.source, inbox_entries(inbox)) if args.source is not None else None
            options = ReadOptions(brief=args.brief, kinds=args.kind, source=source, summary=args.summary,
                                  ids=args.ids, since=args.since if isinstance(args.since, datetime) else None,
                                  offset=args.since if isinstance(args.since, int) else None, text=args.text,
                                  answers=answer_records(answers_path()))
            for run in later_runs(os.environ.get("ORCA_CLI_COMMAND", "orca"), "inbox-read"):
                print(hourly_runtime.later_run_note(run))
            (read_ids if args.ids else read_text if args.text is not None else read)(inbox, cursor, options)
            return 0
        if args.action == "watch":
            lead_cursor = None
            handle = os.environ.get("ORCA_TERMINAL_HANDLE", "")
            if cursor.expanduser() == LEAD_WATCH_CURSOR.expanduser() and re.fullmatch(r"term_[\w-]+", handle):
                lead_cursor = cursor.expanduser()
                cursor = lead_cursor.with_name(f"{lead_cursor.name}.{handle}")
            watch(inbox, cursor, answers_path(), WatchOptions(
                once=args.once, exit_on_event=args.exit_on_event, interval=args.interval,
                batch_seconds=args.batch_seconds, remind_after=args.remind_after,
                hold_seconds=args.hold_seconds if args.hold_seconds is not None
                else WAKING_HOLD_SECONDS if args.exit_on_event else 0), seed=lead_cursor,
                  acknowledge=args.acknowledge)
            return 0
        if args.action == "lane-answers":
            import lane_input
            candidates = lane_input.export_candidates(inbox, answers_path(),
                                                       os.environ.get("ORCA_CLI_COMMAND", "orca"), set(args.ids))
            records = candidates if args.candidates else lane_input.unambiguous_answers(candidates)
            print(json.dumps(records, ensure_ascii=False))
            return 0
        if args.action == "answered" and args.undo is not None:
            if not args.ids or not args.undo.strip() or args.note or args.decision or args.decision_file:
                print("inbox-read: --undo には ID と理由を指定してください。回答の記録とは同時に実行できません",
                      file=sys.stderr)
                return 2
            ids = checked_answer_ids(args.ids, inbox_entries(inbox))
            record_answers(answers_path(), list(dict.fromkeys(ids)), ANSWER_UNDO, args.undo.strip())
            print(f"undone: {', '.join(dict.fromkeys(ids))}")
            return 0
        if (args.action == "answered" and args.ids is not None
                and not (args.note.strip() or args.decision or args.decision_file)):
            entries = inbox_entries(inbox)
            ids = checked_answer_ids(args.ids, entries)
            print_answer_status(ids, entries, answer_records(answers_path()))
            return 2
        if args.action in ("open-asks", "questions", "answered", "claim"):
            orca = getattr(args, "orca", None) or os.environ.get("ORCA_CLI_COMMAND", "orca")
            if args.action != "claim":
                answer_evidence.reconcile_provider_answers(inbox, answers_path(), orca)
            if args.action in ("open-asks", "questions"):
                import lane_input
                lane_input.reconcile_answers(inbox, answers_path(), orca)
            entries = inbox_entries(inbox)
            history = list(answer_entries(answers_path())) if args.action == "answered" else []
            answers = current_answers(history) if args.action == "answered" else answer_records(answers_path())
            withdrawn = set(withdrawal_times(entries))
            answered = frozenset(key for key, record in answers.items()
                                 if record.get("how") != "triage-notify --withdraws" and key not in withdrawn)
            closed = frozenset(answers) | withdrawn
            failed = undelivered_answers(entries, closed) if args.action != "answered" else []
            if args.action == "open-asks" and args.undelivered:
                if args.json or args.out:
                    pending = []
                    for item in failed:
                        command = item.resend()
                        report = {"asks": item.asks, "answer": item.answer, "command": command}
                        if command is None:
                            report["resend_guidance"] = item.resend_guidance()
                        pending.append(report)
                    json_output.emit(pending, args.out)
                else:
                    for item in failed:
                        guidance = item.resend() or item.resend_guidance()
                        print(f"回答済み・未配信 {'、'.join(item.asks)}\n{item.answer}\n{guidance}\n")
                return 0
            asks = unanswered_asks(entries, closed, failed)
            open_keys = open_claim_keys(asks)
            claims = {key: claim for key, claim in read_claims(claims_path()).items() if key in open_keys}
            now = datetime.now().astimezone()
            if args.action == "claim":
                if not args.by.strip():
                    raise ValueError("--by names the worktree asking")
                ids = checked_answer_ids(",".join(args.ids), entries)
                paired = {item["id"]: item for item in entries if item.get("id") and backlog_confirmation_pair(item)}
                ids = list(dict.fromkeys(key.partition(":")[0] if key.partition(":")[0] in paired else key
                                         for key in ids))
                by = args.by.strip()
                pane = claimant_pane()
                blocked = undelivered_claims(ids, failed)
                for ident, reason in blocked.items():
                    print(f"inbox-read: claim 拒否 {ident} | {reason}", file=sys.stderr)
                permissions = claim_permissions((ident for ident in ids if ident not in blocked), entries, by, args.since,
                                                now=now, claims=claims,
                                                open_keys=open_keys, take_over=args.take_over)
                claimed = 0
                reviews = []
                for ident, permission in permissions.items():
                    if not permission.allowed:
                        print(f"inbox-read: claim 拒否 {ident} | {permission.reason}。重ねて伺わないでください",
                              file=sys.stderr)
                        continue
                    try:
                        taken = record_claims(claims_path(), [ident], by, open_keys, args.take_over,
                                              checked_at=now, expected=permission.previous, pane=pane, live_inbox=inbox if any(
                                                  entry.get("id") == ident.partition(":")[0]
                                                  and backlog_confirmation(entry) for entry in entries) else None)
                    except ValueError as error:
                        print(f"inbox-read: claim 拒否 {ident} | {error}", file=sys.stderr)
                        continue
                    if taken:
                        holds = "、".join(f"{claim.id} は {claim_label(claim)}" for claim in taken)
                        print(f"inbox-read: claim 拒否 {ident} | {holds}。重ねて伺わない"
                              "（伺っていないと分かったときだけ --take-over）", file=sys.stderr)
                        continue
                    print(f"claim 記録 {ident} | {permission.reason}")
                    if ident in paired:
                        reviews.append({"questions": [ask_user_question(q) for q in questions_of(paired[ident])]})
                    claimed += 1
                print(f"claimed: {claimed} by {by}")
                for review in reviews:
                    print(json.dumps(review, ensure_ascii=False))
                return 0 if claimed == len(ids) else 2 if claimed else 1
            elif args.action == "answered":
                already_answered = 0
                if args.ids is not None:
                    ids = checked_answer_ids(args.ids, entries)
                    paired = {entry["id"] for entry in entries if entry.get("id") and backlog_confirmation_pair(entry)}
                    requested = {key.partition(":")[0] for key in ids} & paired
                    if recorded_backlog_pairs(history, requested) != requested:
                        raise ValueError("Backlog の承認と補足は Claude Code の専用画面で回答してください")
                    already_answered = len(requested)
                    ids = [key for key in ids if key.partition(":")[0] not in requested]
                    refused = []
                else:
                    before = datetime.fromisoformat(args.before)
                    before = before if before.tzinfo else before.astimezone()
                    earlier = [ask for ask in asks if ask.at is not None and ask.at < before
                               and not backlog_confirmation_pair(ask.report)]
                    found = answer_evidence.from_arguments(args, answers_path())
                    shared = answer_evidence.shared_questions(entries)
                    ids = [ask.report["id"] for ask in earlier
                           if answer_evidence.answers_to(ask.report, found, ask.open_questions, shared)]
                    refused = [ask for ask in earlier if ask.report["id"] not in ids]
                record_inbox_answers(args, ids, entries)
                print(f"answered: {len(ids) + already_answered}")
                for ask in refused:
                    print(f"not marked, no answer after it names this ask or each open question: "
                          f"{summary_line(ask.report)}", file=sys.stderr)
                    for answer in answer_evidence.related_to(ask.report, found)[-3:]:
                        print(f"  to check: {answer.at.astimezone():%m/%d %H:%M} {answer.source}  "
                              f"{' '.join(answer.text.split())[:100]}", file=sys.stderr)
                if refused:
                    print("inbox-read: confirm each one was answered, then mark it with `answered <id> --note <where>`",
                          file=sys.stderr)
                    return 1
            elif args.action == "questions":
                selected: list[str | None] = [None]
                if args.id:
                    if any(":" in value for value in args.id):
                        raise ValueError("--id requires ask IDs without question numbers")
                    selected = list(checked_answer_ids(",".join(args.id), entries))
                order = [question.id for question in pending_questions(
                    open_asks(entries, frozenset(), include_superseded=True))] if args.after else None
                pending, pane = pending_questions(asks), claimant_pane()
                for ask_id in selected:
                    print(json.dumps(question_batch(pending, args.after, order, claims, args.provider,
                                                    by=args.by, ask_id=ask_id, pane=pane),
                                     ensure_ascii=False, indent=2 if len(selected) == 1 else None))
            elif args.json or args.out:
                claims = checked_claims(claims, now, args.orca, args.claude_projects)
                asks = close_held_notices(asks, answers_path())
                json_output.emit([{**open_ask_view(ask, now, claims, answered),
                                   "followups": [{key: item.get(key) for key in ("id", "ts", "kind", "text")}
                                                 for item in followups(ask.report, entries)]}
                                  for ask in asks], args.out)
            else:
                claims = checked_claims(claims, now, args.orca, args.claude_projects)
                for ask in close_held_notices(asks, answers_path()):
                    age = minutes_since(ask.at, now)
                    status = open_ask_status(open_ask_view(ask, now, claims, answered))
                    print(f"{status + ' | ' if status else ''}"
                          f"unanswered {'?' if age is None else age} min: {summary_line(ask.report)}")
                    for later in followups(ask.report, entries):
                        print(f"  {followup_line(later)}")
            return 0
        data = inbox.read_bytes()
        end = complete_end(data)
        if args.action == "initialize":
            save(cursor, end, exclusive=True)
            print(f"initialized at {end}")
            return 0
        current = int(cursor.read_text().strip()) if cursor.exists() else 0
        if not current <= args.position <= end or (args.position and data[args.position - 1] != 10):
            raise ValueError("position must be a complete line between the saved cursor and inbox end")
        save(cursor, args.position)
        print(f"acknowledged through {args.position}")
        return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError, sqlite3.Error,
            CommitmentWriteError) as exc:
        print(f"inbox-read: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
