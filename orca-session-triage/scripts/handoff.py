#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Send an hourly run's handoff to the appointed lead with what changed after the scan.

`send` appends, at the moment it sends, every inbox report that arrived after the
byte offset the run read at its start (`--since`, its first NEXT_OFFSET), and the
lead's latest message, unanswered question count, undelivered queued input, and unseen asks (as lead-state names
them, under 「指揮が未読の ask」) read again from its transcripts. It
refuses to send while a handed-off decision key already has the lead's answer in
lead_decisions.py: follow that answer and drop the question instead. Just before sending it
records each --decision key as handed off (lead_decisions.handed_off reads them), so tools can
hold a write until the key's answer is recorded. After sending,
ack the NEXT_OFFSET it prints: every inbox entry before it is in the handoff, and it is past
this run's own handoff entry unless another report reached the inbox first.
Each sent handoff is kept in --handoffs-dir, one file per send named by its UTC time, with
the exact text, kind, keys, time, and NEXT_OFFSET; `last` prints the newest.
`send` does not send, and prints why, while a report another tab of this workspace sent (another
scheduled run: after the Mac sleeps, several run at once) or an answer to an ask the body names
(by its first 8 characters or more) reached the inbox or the answer records after --since; read them
and fix the body, then pass --seen ID for each one the body now reflects (a report's id, an answer's ask id, or
their first 8 characters or more). It does not send either while a scheduled run of this workspace due after this
tab's run began, or the precheck skipped one because this run was still working, and prints that run's time and
pane: the later run owns the read position and the handoff. --force skips those freshness checks.
It refuses a body naming a worktree with a no-handoff decision until the worktree has a newer final message.
It also stops once when the lead spoke after a scan that found it stopped by an API error or an unanswered question;
the `--seen lead-resumed:TIME` it prints covers the lead's later messages until what stops the lead changes.
An answer delivered by this same source worktree and session is labelled 「（この回の送信）」 and needs no --seen.
The shared answer writer records that source for send and inbox_read.py answered; older records or an unknown
session still need --seen, and an administrative answered mark is not a delivery.
An ask or info received after --since from a worktree named by --decision remove:PATH (also
remove:ENVIRONMENT::PATH) likewise needs --seen before recommending its removal. So does each send and
spawn-lane by which the lead handed work after --since (the board's event log, --board-events) to a worktree
the body names by its name, or a remove: key names: a verdict written before that work, such as a close
candidate, is stale. Each prints with its time, target, and opening text.
`search WORD...` prints each kept handoff whose text or decision keys hold any of the words (case ignored): its
time, kind, and file, then the matching lines and keys.
`--decision-ask KEY=ID` binds a key to an inbox ask in the handed-off log.
`lead-state` reads the lead's agents and rendered screens through Orca and prints JSON with its
latest message of its own (also while a turn runs or after an API error such as a usage limit ended it),
unanswered questions and ask times, the questions answered (`answered`) and closed unanswered (`rejected`,
with ask and close times) since the newest kept handoff, undelivered queued input, and `unseen_asks`: open asks
whose id's first 8 characters none of its transcripts holds outside undelivered queued input. A running watch
limits the list to asks received before its latest message. A stopped watch also includes later arrivals. It includes the
current transcript path and timestamped user_messages since that handoff (excluding task notifications).
`lead-state --grep WORD [--since HH:MM|ISO]` adds matching timestamped transcript events in `matches`:
lead and user speech, AskUserQuestion calls, and tool results (literal WORD, case ignored).
Pending questions answered in hourly state or ask-answers carry answered_elsewhere (the answer's time).
Queued task notifications carry handled_at when every report they name, including its questions and choices,
was read in full in a later successful tool result or answered through ask-answers. Exclude those items when
judging whether the lead is stalled; send leaves them out of its undelivered instructions.
A fully answered selector visible on a tab gets a heading-checked close-selector command; this read sends nothing.
Like the scan, lead-state clears a past connection error when the rendered Claude screen shows a later
reply/tool call and running status line; a usage limit also accepts a completed later turn.
Both commands
default to the lead appointed in the shared hourly state when --lead-worktree is omitted.
`send` ends the text with the run's signature, <session name>（HH:MM の定時）: the name ListAgents
prints first and the local time the session started, from $CLAUDE_CONFIG_DIR/sessions/$CLAUDE_PID.json
(~/.claude by default). A signature the body ends with is replaced. When the record cannot be read, it
sends the body as written and says so on stderr.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple, Protocol, cast

import answer_evidence
import ask_state
import backlog_turn
import codex_inputs
from commitment_store import CommitmentWriteError
import inbox_read
import hourly_delivery
import hourly_runtime
import hourly_state
import json_output
import lead_decisions
import handoff_pr_answers
import scan_sessions
import triage_providers
import triage_roles
import timeline

NOTIFY = "~/.local/share/eotel-harness/current/bin/triage-notify"
INBOX = "~/.cache/orca-briefs/triage-inbox.jsonl"
HANDOFFS = Path("~/.cache/orca-session-triage/handoffs")
EXCERPT = 160
SIGNATURE_LINE = re.compile(r"\n[^\n]+（\d{1,2}:\d{2} の定時）$")
BACKLOG_SPACE = "spindd.backlog.com"
BACKLOG_UNDELIVERED = "担当へ未送達"
BACKLOG_REPLY_LINE = re.compile(r"^\s*(?:[-*]\s+)?`?返信\s+([A-Z][A-Z0-9_]*-\d+)\b")
BACKLOG_COMMENT_ID = re.compile(r"(?:#|\b)comment-(\d+)\b")
BACKLOG_URL_RE = re.compile(r"https?://[^\s<>()（）「」、。`]+/view/[A-Z][A-Z0-9_]*-\d+(?:#comment-\d+)?")
BACKLOG_TIME_RE = re.compile(r"\b(\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2})\b")
BACKLOG_ELAPSED_PART = re.compile(r"^(?:\d+時間)?\d+分$")
BACKLOG_METADATA_RE = re.compile(
    r" \| (\d{4}/\d{2}/\d{2} \d{2}:\d{2}) [^|]*?\bcomment-(\d+)「.*」 \| (?:\d+時間)?\d+分 \| (.+)$"
)
BACKLOG_NON_OWNER = ("報告 ", "PR ", "issue ", "答え ", "担当へ未送達", "担当へ送達", "話題を取れなかった", "担当なし")
BACKLOG_DELIVERIES_LOG = "backlog-deliveries.jsonl"


@dataclass(frozen=True)
class BacklogReplyTarget:
    key: str
    comment_id: str | None
    comment_time: str
    url: str
    owner: str


@dataclass(frozen=True)
class LanePresence:
    target: str
    environment: str | None
    has_agent_tab: bool | None
    terminal_handles: frozenset[str] = frozenset()
    worktree_id: str | None = None
    worktree_ids: frozenset[str] = frozenset()
    ambiguous_candidates: tuple[tuple[str | None, str], ...] = ()


@dataclass(frozen=True)
class BacklogEscalation:
    key: str
    url: str
    body: str


class Deliver(Protocol):
    """Delivers a handoff of one kind to the lead's inbox with the facts the tool adds as an appendix, which the
    ask checks skip; with check_only, runs only the ask checks. Raises when it was refused or not delivered."""

    def __call__(self, kind: str, text: str, appendix: str, /, *, check_only: bool = False) -> None: ...


@dataclass(frozen=True)
class SavedHandoff:
    """A handoff as it was sent."""
    text: str
    kind: str
    decisions: list[str]
    sent_at: str
    next_offset: int

    def save(self, directory: Path, sent: datetime) -> Path:
        """Write it atomically to a file named by the UTC send time, so names sort by time."""
        path = directory / sent.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ.json")
        scan_sessions.write_json_atomically(path, asdict(self))
        return path

    @classmethod
    def newest(cls, directory: Path) -> tuple[Path, SavedHandoff]:
        path = max(directory.glob("*.json"), key=lambda found: found.name, default=None)
        if path is None:
            raise LookupError(f"no handoff has been saved in {directory}")
        try:
            return path, cls(**json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, TypeError) as error:
            raise ValueError(f"damaged saved handoff {path}: {error}") from error

    def shown(self, path: Path) -> str:
        keys = "".join(f"\n  {key}" for key in self.decisions) or " (none)"
        return (f"sent_at: {self.sent_at}\nkind: {self.kind}\nnext_offset: {self.next_offset}\nfile: {path}\n"
                f"decisions:{keys}\n\n{self.text}")


def last_sent_at(directory: Path) -> datetime | None:
    """When the newest kept handoff was sent; None before the first."""
    try:
        _, saved = SavedHandoff.newest(directory)
    except LookupError:
        return None
    sent = scan_sessions.parse_time(saved.sent_at)
    if sent is None:
        raise ValueError(f"invalid handoff sent_at: {saved.sent_at}")
    return sent


def triage_notify(executable: Path) -> Deliver:
    def deliver(kind: str, text: str, appendix: str, /, *, check_only: bool = False) -> None:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt") as file:
            file.write(appendix)
            file.flush()
            subprocess.run([str(executable), "--kind", kind, *(["--waits-on", "指揮"] if kind == "ask" else []),
                            "--appendix-file", file.name,
                            *(["--check-only"] if check_only else []), text],
                           check=True, capture_output=True, text=True, timeout=60)
    return deliver


def workspace() -> Path:
    """This run's worktree as triage-notify names it: Orca's for this tab, else the current directory."""
    return Path(os.environ.get("ORCA_WORKTREE_ID", "").partition("::")[2] or Path.cwd())


def inbox_around(inbox: Path, since: int) -> tuple[list[dict], list[dict], int]:
    """The reports before and after `since`, and the complete end offset."""
    data = inbox.read_bytes()
    end = data.rfind(b"\n") + 1
    if not 0 <= since <= end or (since and data[since - 1] != 10):
        raise ValueError("--since must be a NEXT_OFFSET that inbox_read.py printed for this inbox")
    return [item for item in map(inbox_read.entry, data[:since].splitlines()) if item], \
        [item for item in map(inbox_read.entry, data[since:end].splitlines()) if item], end


def report_head(item: dict) -> str:
    worktree = str(item.get("worktree") or "-")
    where = f"{item['repo']}/{worktree}" if item.get("repo") else worktree
    return f"- {scan_sessions.jst_timestamp(item.get('ts')) or '-'} {item.get('kind') or '-'} {where} id={item.get('id') or '-'}"


def excerpt(text: object) -> str:
    compact = " ".join(str(text or "").split())
    return compact[:EXCERPT] + ("…" if len(compact) > EXCERPT else "")


def late_reports(reports: list[dict]) -> list[str]:
    """One entry per report after `since` (asks in full, others shortened)."""
    return [f"{report_head(item)}\n{item.get('text') or ''}" if item.get("kind") == "ask" else
            f"{report_head(item)}  {excerpt(item.get('text'))}" for item in reports]


class Reason(NamedTuple):
    """Something `send` will not send past: the id `--seen` names it by, and the line it prints."""
    id: str
    line: str
    own: bool = False
    report_id: str | None = None


def read_time(before: list[dict]) -> datetime | None:
    """When the inbox the run read at `since` was last written: the newest report before it."""
    return max(filter(None, (scan_sessions.parse_time(item.get("ts")) for item in before)), default=None)


def overtaken(body: str, before: list[dict], after: list[dict], sender: inbox_read.Sender, handle: str,
              answers: Path) -> list[Reason]:
    """What reached the inbox or the answer records after `since` that the handoff may repeat or contradict:
    each report another tab of this workspace sent (`handle` is this tab's), and each answer recorded since then
    to an ask the body names by its first 8 characters or more."""
    found = [Reason(str(item.get("id") or ""), f"{report_head(item)} (another tab of this workspace: "
                    f"{item.get('handle') or '-'})  {excerpt(item.get('text'))}")
             for item in after if sender.sent(item) and item.get("handle", "") != handle]
    named = {item["id"] for item in [*before, *after] if item.get("kind") == "ask" and isinstance(item.get("id"), str)
             and len(item["id"]) >= 8 and re.search(rf"(?<![0-9a-f]){re.escape(item['id'][:8])}", body)}
    read_at = read_time(before)
    source = inbox_read.answer_sender()
    records = inbox_read.effective_answer_entries(inbox_read.answer_entries(answers))
    own_deliveries = {record["id"] for record in records
                      if inbox_read.same_answer_session(record.get("sender"), source)
                      and record.get("how") in answer_evidence.DELIVERED}
    for record in records:
        ask, at = str(record.get("id") or "").partition(":")[0], scan_sessions.parse_time(record.get("ts"))
        if ask in named and (read_at is None or at is None or at > read_at):
            lane_answer = record.get("how") == inbox_read.LANE_ANSWER
            report = re.search(r"報告 ([0-9a-f-]{36})", str(record.get("note") or "")) if lane_answer else None
            own_hourly = (record.get("how") in (inbox_read.HOURLY_ANSWER, inbox_read.HOURLY_CORRECTION)
                          and inbox_read.same_answer_session(record.get("sender"), source))
            own_delivery = ((record["id"] in own_deliveries or ask in own_deliveries) if lane_answer else
                            (record.get("how") in answer_evidence.DELIVERED
                             and inbox_read.same_answer_session(record.get("sender"), source)))
            label = "（この回の記録）" if own_hourly else "（この回の送信）" if own_delivery else ""
            found.append(Reason(str(record["id"]), f"- answered {record['id']} at {scan_sessions.jst_timestamp(record.get('ts')) or '-'} "
                                f"({record.get('how') or '-'}){label}  {excerpt(record.get('note'))}",
                                own_hourly or own_delivery, report[1] if report else None))
    return found


def unseen(reasons: list[Reason], seen: list[str]) -> list[Reason]:
    return [reason for reason in reasons if not reason.own
            and not any(inbox_read.names(reason.id, wanted)
                        or reason.report_id and inbox_read.names(reason.report_id, wanted) for wanted in seen)]


def removal_targets(keys: list[str]) -> set[str]:
    """The leaf of each worktree a remove: key names, as inbox reports name a worktree."""
    return {Path(key.removeprefix("remove:").split("::", 1)[-1]).name for key in keys if key.startswith("remove:")}


def removal_reports(keys: list[str], reports: list[dict]) -> list[Reason]:
    """A target's new report can change the recommendation even when its id is absent from the body.

    Inbox reports name the worktree by its leaf, so same-name worktrees on other hosts also require review.
    """
    targets = removal_targets(keys)
    return [Reason(str(item.get("id") or ""),
                   f"{report_head(item)} (removal target reported)  {excerpt(item.get('text'))}")
            for item in reports if item.get("kind") in ("ask", "info") and item.get("worktree") in targets]


def handed_work(board: list[dict], reports: list[dict], lead: str, since: datetime | None, body: str,
                keys: list[str]) -> list[Reason]:
    """Each send and spawn-lane of the lead at or after `since` to a worktree the body names, or a remove: key names:
    a verdict on it written before that work, such as a close candidate, is stale.

    The lead is each tab that sent from the lead's worktree; a target is named by its leaf, as inbox reports name it.
    """
    name = Path(lead).name
    handles = {str(item["from"]) for item in board
               if item.get("type") == "send" and item.get("from") and item.get("worktree") == name}
    lanes = timeline.Names({**timeline.recorded_names(reports, board), **dict.fromkeys(handles, name)})
    window = timeline.Window(since or datetime.min.replace(tzinfo=timezone.utc), None)
    targets = removal_targets(keys)
    return [Reason(event.ref, f"- {event.at.astimezone(scan_sessions.JST):%m/%d %H:%M:%S} {event.kind} {event.lane} → {event.to} id={event.ref}  "
                              f"{excerpt(event.text)}")
            for event in timeline.board_events(board, window, lanes)
            if event.kind in (timeline.SENT, timeline.STARTED) and event.lane == name and event.to
            and (event.to in targets or re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(event.to)}(?![A-Za-z0-9_-])", body))]


@dataclass(frozen=True)
class LeadGate:
    lead: Path | None
    refusal: str | None = None
    unseen: frozenset[str] = frozenset()
    stopped_reason: str = ""
    sends: tuple[tuple[datetime, dict, frozenset[str]], ...] = ()
    stopped_watch: str | None = None
    unseen_sources: frozenset[str] = frozenset()

    def recent_send(self, targets: set[str], *, after: datetime | None = None) -> str | None:
        wanted = targets | {Path(target).name for target in targets}
        for at, event, names in self.sends:
            if names & wanted and (after is None or at >= after):
                return f"{at.astimezone(scan_sessions.JST).isoformat()} 指揮 → {event['to']}: {excerpt(event.get('text'))}"
        return None


def lead_gate(since: str | None = None, *, allow_lead: str | None = None,
              state_file: Path | None = None, projects: Path | None = None,
              orca: str | None = None, sends_only: bool = False) -> LeadGate:
    state = hourly_state.read(state_file or Path(os.environ.get("TRIAGE_HOURLY_STATE") or hourly_state.DEFAULT_STATE).expanduser())
    lead = hourly_state.appointed_lead(state)
    if lead is None:
        reason = "共有の定時状態に指揮の作業場が登録されていません"
        return LeadGate(None, stopped_reason=reason) if allow_lead else LeadGate(None, refusal=reason)
    if allow_lead and ask_state.same_workspace(allow_lead, str(lead)):
        return LeadGate(lead, stopped_reason="指揮本人の claim")
    folder = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser() / "projects"
    try:
        cutoff = inbox_read.since_time(since) if since else last_sent_at(HANDOFFS.expanduser())
        details = lead_details(projects or folder, str(lead), orca or os.environ.get("ORCA_CLI_COMMAND", "orca"),
                               HANDOFFS.expanduser(), state=state, terminals_only=sends_only)
    except (argparse.ArgumentTypeError, LookupError, subprocess.SubprocessError) as error:
        raise ValueError(str(error)) from error
    unread = frozenset(str(item["id"]) for item in cast(list[dict], details.get("unseen_asks", [])))
    stopped_watch = (f"指揮 {lead.name} の inbox watch が停止し、未読の ask が {len(unread)} 件あります"
                     if unread and cast(dict, details.get("watch", {})).get("active") is False else None)
    inbox, _ = inbox_read.paths()
    reports = inbox_read.inbox_entries(inbox) if (cutoff is not None or stopped_watch) and inbox.is_file() else []
    unseen_sources = frozenset(str(source) for report in reports if report.get("id") in unread
                               for source in (report.get("handle"), report.get("worktree"), inbox_read.source_of(report))
                               if source) if stopped_watch else frozenset()
    sends = []
    if cutoff is not None:
        board = timeline.entries(Path(os.environ.get("ORCA_BOARD_EVENTS") or timeline.BOARD_EVENTS).expanduser())
        sources = {tab["handle"] for tab in cast(list[dict], details["terminals"])}
        names = timeline.recorded_names(reports, board)
        sends = [(at, event, frozenset((to, names.get(to, to)))) for event in board
                 if event.get("type") == "send" and event.get("source") == "send"
                 and (event.get("from") in sources or event.get("worktree") == lead.name)
                 and (to := event.get("to"))
                 and (at := scan_sessions.parse_time(event.get("ts"))) is not None and at >= cutoff]
        sends.sort(key=lambda item: item[0], reverse=True)
    if sends_only:
        return LeadGate(lead, sends=tuple(sends))
    if (details.get("api_error")
            or any(not question.get("answered_elsewhere") for call in cast(list[dict], details["pending_questions"])
                   for question in call.get("questions") or [])
            or any(not item.get("handled_at") for item in cast(list[dict], details["queued_input"]))):
        return LeadGate(lead, unseen=unread, sends=tuple(sends), stopped_watch=stopped_watch, unseen_sources=unseen_sources,
                        stopped_reason=f"指揮 {lead.name} に未回答の質問・未配信の入力・API エラーがあります")
    return LeadGate(lead, f"指揮 {lead.name} に未回答の質問・未配信の入力・API エラーがありません",
                    unread, sends=tuple(sends), stopped_watch=stopped_watch, unseen_sources=unseen_sources)


def require_lead_stopped(targets: set[str], since: str | None = None, *, allow_lead: str | None = None,
                         state_file: Path | None = None, projects: Path | None = None,
                         orca: str | None = None) -> str | None:
    gate = lead_gate(since, allow_lead=allow_lead, state_file=state_file, projects=projects, orca=orca)
    if reason := gate.recent_send(targets):
        return reason
    if gate.stopped_watch and gate.unseen_sources & (targets | {Path(target).name for target in targets}):
        return None
    return gate.refusal


def search(directory: Path, words: list[str], since: datetime | None) -> int:
    """Print each kept handoff sent at or after `since` whose text or decision keys hold a word, oldest first."""
    folded = [word.casefold() for word in words]
    found = 0
    for path in sorted(directory.glob("*.json")):
        try:
            saved = SavedHandoff(**json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError) as error:
            print(f"handoff: skipped a damaged saved handoff {path}: {error}", file=sys.stderr)
            continue
        sent = scan_sessions.parse_time(saved.sent_at)
        if since is not None and (sent is None or sent < since):
            continue
        hits = [*(f"  {line}" for line in saved.text.splitlines() if any(word in line.casefold() for word in folded)),
                *(f"  決定キー: {key}" for key in saved.decisions if any(word in key.casefold() for word in folded))]
        if hits:
            found += 1
            print(f"{saved.sent_at} {saved.kind} {path}", *hits, sep="\n")
    if not found:
        print(f"handoff: no kept handoff in {directory} holds {' or '.join(words)}", file=sys.stderr)
    return 0


def lead_claude(projects: Path, worktree: str) -> dict | None:
    """The lead's newest Claude transcript, including one a session running under it writes after moving its cwd."""
    live = scan_sessions.running_claude_transcripts([worktree], scan_sessions.claude_session_dirs(), projects,
                                                    scan_sessions.process_table(), scan_sessions.process_cwds)
    return scan_sessions.read_claude(projects, worktree, live.get(worktree, []))


def seen_in(transcript: Path, prefixes: set[str]) -> set[str]:
    """The prefixes the transcript holds outside its queued input (queue-operation), which the lead may never get."""
    data = transcript.read_bytes()
    found = set()
    for prefix in prefixes:
        needle, at = prefix.encode(), 0
        while (at := data.find(needle, at)) >= 0:
            end = data.find(b"\n", at)
            line = data[data.rfind(b"\n", 0, at) + 1:end if end >= 0 else len(data)]
            if (inbox_read.entry(line) or {}).get("type") != "queue-operation":
                found.add(prefix)
                break
            at += len(needle)
    return found


def unseen_asks(transcripts: list[Path], said_at: datetime | None, *, watch_stopped: bool | None = None) -> list[dict]:
    if said_at is None:
        return []
    if watch_stopped is None:
        watch_stopped = inbox_read.watch_status(inbox_read.LEAD_WATCH_CURSOR)["active"] is False
    asks = [ask for ask in inbox_read.open_asks(hourly_state.inbox_entries(),
                                                inbox_read.answered_ids(inbox_read.answers_path()))
            if ask.at is not None and (watch_stopped or ask.at < said_at)]
    left = {str(ask.report["id"])[:8] for ask in asks}
    for transcript in transcripts:
        left -= seen_in(transcript, left)
    return [{"id": ask.report["id"], "ts": ask.report.get("ts") or "", "source": inbox_read.source_of(ask.report),
             "text": excerpt(ask.report.get("text"))} for ask in asks if str(ask.report["id"])[:8] in left]


def lead_transcripts(projects: Path, worktree: str, claude: dict | None) -> list[Path]:
    """Every transcript of the lead's worktree, the current one first: a session the lead started after closing a
    question is the newest one."""
    return list(dict.fromkeys([*([Path(claude["transcript"])] if claude else []),
                               *answer_evidence.transcripts_of(projects, [Path(worktree)])]))


def lead_unseen_asks(projects: Path, worktree: str, orca: str | None = None) -> list[dict]:
    """unseen_asks against the lead's own newest message."""
    if (role := triage_roles.role_for("lead", worktree)) and role.agent_id != "claude":
        provider, row = triage_providers.lead_source(orca or os.environ.get("ORCA_CLI_COMMAND", "orca"),
                                                    worktree, role.agent_id)
        if provider.input_history:
            details, _ = input_lead(provider, row, worktree, None)
            return details["unseen_asks"]
    claude = lead_claude(projects, worktree)
    if claude is None:
        return []
    said = last_said(scan_sessions.load_jsonl(Path(claude["transcript"])))
    return unseen_asks(lead_transcripts(projects, worktree, claude), scan_sessions.parse_time(said["at"]))


def unseen_lines(asks: list[dict]) -> str:
    return (f"\n指揮が未読の ask {len(asks)} 件（会話記録に ID が無い）:" if asks else "") + "".join(
        f"\n- {item['id'][:8]} {scan_sessions.jst_timestamp(item['ts']) or '-'} {item['source']} {hourly_state.headline(item['text'])}"
        for item in asks)


def lead_state(projects: Path, worktree: str, orca: str | None = None) -> str:
    if (role := triage_roles.role_for("lead", worktree)) and role.agent_id != "claude":
        provider, row = triage_providers.lead_source(orca or os.environ.get("ORCA_CLI_COMMAND", "orca"),
                                                    worktree, role.agent_id)
        if provider.input_history:
            details, _ = input_lead(provider, row, worktree, last_sent_at(HANDOFFS))
            final = cast(dict, details["final"])
            pending = cast(list[dict], details["pending_questions"])
            said = " ".join((final.get("text") or "").split())
            return (f"指揮の今（{Path(worktree).name}）: 未回答の質問 {sum(len(call['questions']) for call in pending)} 件。"
                    + (f"最後の発言 {scan_sessions.jst_timestamp(final['at']) or '-'}: {said[:200]}" if said else "最後の発言なし")
                    + unseen_lines(cast(list[dict], details["unseen_asks"])))
    claude = lead_claude(projects, worktree)
    name = Path(worktree).name
    if claude is None:
        return f"指揮（{name}）の会話記録が見つかりません。"
    said = " ".join((claude.get("final_text") or "").split())
    transcript = Path(claude["transcript"])
    queued = queued_instructions(transcript)
    if said:
        latest = f"最後の発言 {scan_sessions.jst_timestamp(claude.get('final_at')) or '-'}: {said[:200]}" + ("…" if len(said) > 200 else "")
    else:
        now = datetime.now(timezone.utc)
        questions = transcript_questions(scan_sessions.load_jsonl(transcript))
        latest = "最後の発言なし" + "".join(
            f"\n未回答の質問（{scan_sessions.jst_timestamp(call.get('asked_at')) or '-'}"
            + (f"、{max(0, int((now - at).total_seconds() // 60))} 分経過"
               if (at := scan_sessions.parse_time(call.get("asked_at"))) else "")
            + "）: " + "・".join(str(question.get("header") or question.get("question") or "-")
                               for question in call["questions"])
            for call in questions)
    return (f"指揮の今（{name}）: 未回答の質問 {len(claude['pending_questions'])} 件。"
            + latest
            + "".join(f"\n未配信の指示（{scan_sessions.jst_timestamp(item['enqueued_at']) or '-'}、{item['minutes']} 分経過）: {item['text']}"
                      for item in queued if not item.get("handled_at"))
            + unseen_lines(unseen_asks(lead_transcripts(projects, worktree, claude), scan_sessions.parse_time(
                last_said(scan_sessions.load_jsonl(transcript))["at"]))))


def last_said(entries: list[dict]) -> dict[str, str | None]:
    """The newest text the lead itself wrote, also while a turn runs or after an API error (a usage limit) ended
    it: Claude Code's error and placeholder messages (model <synthetic>) are not the lead's words."""
    for entry in reversed(entries):
        message = scan_sessions.message_of(entry)
        if entry.get("type") != "assistant" or entry.get("isApiErrorMessage") or message.get("model") == "<synthetic>":
            continue
        content = message.get("content")
        said = [block["text"] for block in content if isinstance(block, dict) and block.get("type") == "text"
                and str(block.get("text") or "").strip()] if isinstance(content, list) else []
        if said:
            return {"at": entry.get("timestamp"), "text": said[-1]}
    return {"at": None, "text": None}


def transcript_events(entries: list[dict]) -> list[dict]:
    """Readable, timestamped speech, questions, and tool results from the current transcript."""
    events = []
    for entry in entries:
        at = entry.get("timestamp")
        if scan_sessions.is_real_user_message(entry):
            events.append({"at": at, "kind": "user", "text": scan_sessions.user_text(entry)})
        message = scan_sessions.message_of(entry)
        if entry.get("isApiErrorMessage") or message.get("model") == "<synthetic>":
            continue
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if entry.get("type") == "assistant" and block.get("type") == "text":
                events.append({"at": at, "kind": "assistant", "text": block.get("text") or ""})
            elif (entry.get("type") == "assistant" and block.get("type") == "tool_use"
                  and block.get("name") == "AskUserQuestion"):
                events.append({"at": at, "kind": "AskUserQuestion", "id": block.get("id"),
                               "text": json.dumps(block.get("input") or {}, ensure_ascii=False)})
            elif block.get("type") == "tool_result":
                result = block.get("content")
                text = result if isinstance(result, str) else "\n".join(
                    part["text"] for part in result or []
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str))
                events.append({"at": at, "kind": "tool_result", "id": block.get("tool_use_id"), "text": text,
                               **({"is_error": True} if block.get("is_error") else {})})
    return events


def full_report_in(result: str, report: dict) -> bool:
    """An id alone appears in summaries and commands; require the substantive report, questions and choices."""
    parts = [str(report.get("text") or "")]
    for question in inbox_read.questions_of(report):
        if not isinstance(question, dict):
            continue
        parts.extend(str(question.get(key) or "") for key in ("question", "context", "recommended", "issue"))
        parts.extend(str(option.get(key) or "") for option in question.get("options") or []
                     if isinstance(option, dict) for key in ("label", "description"))
    content = " ".join(result.split())
    return (answer_evidence.names_id(result, str(report["id"])) and any(part.strip() for part in parts)
            and all(" ".join(part.split()) in content for part in parts))


def queued_instructions(transcript: Path) -> list[dict]:
    """Keep the queue history visible, annotating notifications whose inbox reports the lead handled."""
    queued: list[dict] = [dict(item) for item in scan_sessions.queued_input(transcript)]
    notifications = [item for item in queued if item["text"].lstrip().startswith("<task-notification>")]
    if not notifications:
        return queued
    reports = {str(item["id"]): item for item in hourly_state.inbox_entries() if item.get("id")}
    answers = list(answer_evidence.delivered(inbox_read.answers_path()))
    shared = answer_evidence.shared_questions(reports.values())
    results = [event for event in transcript_events(scan_sessions.load_jsonl(transcript))
               if event["kind"] == "tool_result" and not event.get("is_error")
               and scan_sessions.parse_time(event["at"]) is not None]
    for item in notifications:
        ids = set(re.findall(r"(?<![\w-])id=([\w-]+)", item["text"]))
        enqueued = scan_sessions.parse_time(item["enqueued_at"])
        if not ids or not ids <= reports.keys() or enqueued is None:
            continue
        handled = []
        for ident in ids:
            answered = answer_evidence.answers_to(reports[ident], answers, shared=shared)
            evidence = [(answered[-1].at, answered[-1].at.isoformat())] if answered else []
            evidence.extend((at, event["at"]) for event in results
                            if (at := scan_sessions.parse_time(event["at"])) is not None and at > enqueued
                            and full_report_in(event["text"], reports[ident]))
            if not evidence:
                break
            handled.append(min(evidence))
        else:
            item["handled_at"] = max(handled)[1]
    return queued


def question_text(value: str) -> str:
    """Compare a recorded question without its trailing choice list."""
    return " ".join(re.split(r"選択肢[:：]|\n\s*- ", value, maxsplit=1)[0].split())


def annotate_elsewhere(pending: list[dict], state: dict, tabs: list[dict]) -> None:
    """Attach timestamped shared answers, and commands only for completely answered selectors on screen."""
    entries = hourly_state.inbox_entries()
    delivered = list(answer_evidence.delivered(inbox_read.answers_path()))
    for call in pending:
        asked_at = scan_sessions.parse_time(call.get("asked_at"))
        for question in call["questions"]:
            wanted = question_text(str(question.get("question") or ""))
            if not wanted or asked_at is None:
                continue
            recorded = [(key, item) for key, item in state["questions"].items()
                        if wanted == question_text(str(item.get("question") or ""))
                        and (not question.get("header") or not item.get("header")
                             or question["header"] == item["header"])]
            identities = {(item.get("row"), item.get("decision"), item.get("ask_id"))
                          if item.get("row") or item.get("decision") or item.get("ask_id") else (key,)
                          for key, item in recorded}
            # Repeated wording for different lanes or decisions is not an identity.
            candidates = [(item.get("answered_at"), f"hourly_state {key}") for key, item in recorded
                          if len(identities) == 1 and item.get("answer") is not None and not item.get("withdrawn_at")]
            matching = [(ask, number) for ask in entries if ask.get("kind") == "ask"
                        for number, original in enumerate(inbox_read.questions_of(ask), 1)
                        if isinstance(original, dict)
                        and wanted in {question_text(str(original.get("question") or "")),
                                       question_text(answer_evidence.shown_question(original))}
                        and (not question.get("header") or not original.get("header")
                             or question["header"] == original["header"])]
            # A repeated question alone cannot identify which inbox ask this selector puts.
            if len(matching) == 1:
                ask, number = matching[0]
                candidates.extend((answer.at.isoformat(), f"ask-answers {answer.ask_id}") for answer in delivered
                                  if answer.ask_id in (str(ask["id"]), f"{ask['id']}:{number}"))
            later = [(at, str(stamp), source) for stamp, source in candidates
                     if (at := scan_sessions.parse_time(stamp)) is not None and at >= asked_at]
            if later:
                _, stamp, source = min(later)
                question.update(answered_elsewhere=stamp, answer_source=source)
        if not call["questions"] or not all(question.get("answered_elsewhere") for question in call["questions"]):
            continue
        call["answered_elsewhere"] = max((at, question["answered_elsewhere"]) for question in call["questions"]
                                         if (at := scan_sessions.parse_time(question["answered_elsewhere"])) is not None)[1]
        headings = [str(question.get("header") or question.get("question") or "") for question in call["questions"]]
        call["close_selector"] = [shlex.join([str(Path(NOTIFY).with_name("close-selector").expanduser()),
                                              tab["handle"], *headings]) for tab in tabs
                                  if all(heading in "\n".join(tab["screen_tail"]) for heading in headings)
                                  and any(hint in "\n".join(tab["screen_tail"])
                                          for hint in ("Enter to select", "enter select"))]


def transcript_questions(entries: list[dict]) -> list[dict]:
    questions = {}
    last = max((i for i, entry in enumerate(entries) if scan_sessions.is_real_user_message(entry)), default=-1)
    for entry in entries[last + 1:]:
        content = scan_sessions.message_of(entry).get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if (entry.get("type") == "assistant" and block.get("type") == "tool_use"
                    and block.get("name") == "AskUserQuestion"):
                questions[block.get("id")] = {"id": block.get("id"), "asked_at": entry.get("timestamp"),
                                               "questions": [dict(question) for question in
                                                             (block.get("input") or {}).get("questions", [])]}
            elif block.get("type") == "tool_result":
                questions.pop(block.get("tool_use_id"), None)
    return list(questions.values())


def codex_final(events: list[dict]) -> dict[str, str | None]:
    return next(({"at": event["at"], "text": event["text"]} for event in reversed(events)
                 if event["kind"] == "assistant"), {"at": None, "text": None})


def input_lead(provider: triage_providers.Provider, row: dict, worktree: str,
               since: datetime | None, *, watch_stopped: bool | None = None) -> tuple[dict, list[dict]]:
    workspace = Path(worktree).resolve()
    sessions = triage_providers.agent_sessions(workspace)
    live = [agent for agent in row.get("agents") or [] if agent.get("agentType") == provider.agent_id
            and not agent.get("restoredUnconfirmed") and agent.get("state") in ("working", "waiting")]
    paths = triage_providers.transcript_paths(provider, workspace, Path.home())
    current = None
    pane_bound = False
    if len(live) == 1 and (session := sessions.get(live[0].get("paneKey"))) and session.provider == provider:
        current = session.path
        pane_bound = True
    elif len(live) <= 1 and paths and (not live or len(paths) == 1):
        current = max(paths, key=lambda path: path.stat().st_mtime_ns)
    events: list[dict] = []
    final: dict[str, str | None] = {"at": None, "text": None}
    pending = []
    answered = []
    if read := provider.input_history:
        for path in paths:
            history = read(path)
            is_current = current is not None and path.resolve() == current.resolve()
            if is_current:
                events, final = history.events, codex_final(history.events)
            for call in history.calls.values():
                missing = [question.view() for question in call.questions if not question.answered_at]
                if (missing and is_current and pane_bound and call.id in history.active_calls
                        and (call.tool == codex_inputs.ASYNC_TOOL or live[0].get("toolName") == call.tool)):
                    pending.append({"id": call.id, "asked_at": call.at, "questions": missing})
                for question in call.questions:
                    if ((at := scan_sessions.parse_time(question.answered_at)) is not None
                            and (since is None or at >= since)):
                        answered.append((at, {"id": call.id, "question_id": question.id, "asked_at": call.at,
                                              "answered_at": question.answered_at,
                                              "answers": {question.wording: question.answer}, "notes": {}}))
    return {"final": final, "transcript": str(current) if current else None,
            "pending_questions": pending, "answered": [item for _, item in sorted(answered, key=lambda value: value[0])],
            "rejected": [], "queued_input": [],
            "unseen_asks": unseen_asks(paths, scan_sessions.parse_time(final["at"]), watch_stopped=watch_stopped),
            "api_error": scan_sessions.summarize_rollout(current)[1].get("api_error") if current else None}, events


def lead_times_in_jst(details: dict[str, object]) -> dict[str, object]:
    rows = [cast(dict, details[key]) for key in ("final", "watch")]
    for key in ("agents", "user_messages", "pending_questions", "answered", "rejected",
                "unseen_asks", "queued_input", "matches"):
        rows.extend(cast(list[dict], details.get(key, [])))
    for call in cast(list[dict], details["pending_questions"]):
        rows.extend(call["questions"])
    for row in rows:
        for field in ("at", "ts", "state_started_at", "stopped_at", "last_exit_at", "asked_at",
                      "answered_at", "closed_at", "enqueued_at", "handled_at", "answered_elsewhere"):
            if stamp := row.get(field):
                row[field] = scan_sessions.jst_timestamp(stamp)
    return details


def lead_details(projects: Path, worktree: str, orca: str, handoffs: Path, *,
                 state: dict | None = None, grep: str | None = None, since: datetime | None = None,
                 terminals_only: bool = False) -> dict[str, object]:
    """The lead's Orca state, newest transcript, unanswered questions, questions closed unanswered since the
    newest handoff kept in `handoffs`, and rendered tab tails."""
    role = triage_roles.role_for("lead", worktree)
    provider, row = triage_providers.lead_source(orca, worktree, role.agent_id if role else None)
    terminals = hourly_runtime.terminal_list(orca, timeout=scan_sessions.ORCA_TIMEOUT)
    tabs = []
    screens: scan_sessions.Screens = {}
    for term in terminals:
        if term.get("worktreeId") != row["worktreeId"] or not term.get("handle"):
            continue
        if terminals_only:
            tabs.append({"handle": term["handle"]})
            continue
        result = scan_sessions.orca_payload(orca, ["terminal", "read", "--terminal", term["handle"], "--screen"])
        screen = result.get("terminal") or result
        screens[(None, term["handle"])] = screen
        tabs.append({"handle": term["handle"], "screen_tail": scan_sessions.screen_tail(screen)})
    if terminals_only:
        return {"terminals": tabs}
    handoff_since = last_sent_at(handoffs)
    agents = [{"type": agent.get("agentType"), "state": agent.get("state"),
               "state_started_at": scan_sessions.iso_time(agent.get("stateStartedAt")),
               "stopped_at": scan_sessions.iso_time(agent.get("stateStartedAt"))
               if agent.get("state") in ("done", "waiting") else None,
               "main_agent": agent.get("mainAgent")} for agent in row.get("agents") or []
              if not role or not role.agent_id or agent.get("agentType") == provider.agent_id]
    watch = inbox_read.watch_status(inbox_read.LEAD_WATCH_CURSOR)
    watch_stopped = watch["active"] is False
    if provider.input_history:
        result, events = input_lead(provider, row, worktree, handoff_since, watch_stopped=watch_stopped)
        result.update(worktree=worktree, agents=agents, terminals=tabs, watch=watch,
                      user_messages=[{"at": event["at"], "text": event["text"]} for event in events
                                     if event["kind"] == "user" and (handoff_since is None
                                         or (at := scan_sessions.parse_time(event["at"])) is not None and at >= handoff_since)])
        if grep is not None:
            result["matches"] = [event for event in events if grep.casefold() in event["text"].casefold()
                                 and (since is None or (at := scan_sessions.parse_time(event["at"])) is not None and at >= since)]
        return lead_times_in_jst(result)
    claude = lead_claude(projects, worktree)
    resumed = scan_sessions.resumed_after_error({"claude": claude, "codex": []},
                                               scan_sessions.agent_screens(terminals, screens, None, "claude"))
    if resumed and claude:
        claude.update(api_error=None, api_error_kind=None)
    final: dict[str, str | None] = {"at": None, "text": None}
    said_at = None
    questions = []
    queued = []
    transcript = None
    events = []
    if claude:
        transcript = Path(claude["transcript"])
        entries = scan_sessions.load_jsonl(transcript)
        events = transcript_events(entries)
        final = last_said(entries)
        said_at = scan_sessions.parse_time(final["at"])
        if resumed and resumed.text:
            final = {"at": None, "text": resumed.text}
        questions = transcript_questions(entries)
        queued = queued_instructions(transcript)
    transcripts = lead_transcripts(projects, worktree, claude)
    rejected = answer_evidence.rejected_questions(transcripts, handoff_since)
    if questions:
        annotate_elsewhere(questions,
                           state if state is not None else hourly_state.read(Path(hourly_state.DEFAULT_STATE).expanduser()), tabs)
    result: dict[str, object] = {"worktree": worktree, "agents": agents, "final": final, "watch": watch,
            "transcript": str(transcript) if transcript else None,
            "user_messages": [{"at": event["at"], "text": event["text"]} for event in events
                              if event["kind"] == "user" and (handoff_since is None
                                  or (at := scan_sessions.parse_time(event["at"])) is not None and at >= handoff_since)],
            "api_error": claude.get("api_error") if claude else None,
            "pending_questions": questions,
            "answered": answer_evidence.answered_questions(transcripts, handoff_since), "rejected": rejected,
            "unseen_asks": unseen_asks(transcripts, said_at, watch_stopped=watch_stopped),
            "terminals": tabs, "queued_input": queued}
    if grep is not None:
        result["matches"] = [event for event in events if grep.casefold() in event["text"].casefold()
                             and (since is None or (at := scan_sessions.parse_time(event["at"])) is not None
                                  and at >= since)]
    return lead_times_in_jst(result)


WATCH_ALERT_AFTER = timedelta(minutes=30)


def watch_alert(watch: dict, asks: str, now: datetime) -> str | None:
    """The line that leads the lead's summary and the handoff once the lead's inbox watch has been stopped too long."""
    if watch.get("active") is not False:
        return None
    exited = scan_sessions.parse_time(watch.get("last_exit_at"))
    if exited is None or now - exited < WATCH_ALERT_AFTER:
        return None
    stopped = (f"{(now - exited).total_seconds() / 3600:.1f} 時間停止（最後の終了通知 "
               f"{scan_sessions.jst_timestamp(watch.get('last_exit_at'))}）")
    restart = (f'TRIAGE_READ_OFFSET="$HOME/{inbox_read.LEAD_WATCH_CURSOR.relative_to("~")}" '
               f"{Path(__file__).with_name('inbox_read.py')} watch --exit-on-event")
    return f"要対応: 指揮の inbox watch が {stopped}。{asks}。再起動（Bash の run_in_background）: {restart}"


def lead_summary(details: dict[str, object]) -> str:
    watch = cast(dict, details["watch"])
    lines = [f"inbox watch: {'稼働中' if watch['active'] else '停止中'} | 最後の終了通知 "
             f"{scan_sessions.jst_timestamp(watch['last_exit_at']) or '-'}"]
    if alert := watch_alert(watch, f"未読の ask {len(cast(list, details['unseen_asks']))} 件",
                            datetime.now(timezone.utc)):
        lines.insert(0, alert)
    for call in cast(list[dict], details["pending_questions"]):
        for question in call["questions"]:
            if question.get("answered_elsewhere"):
                continue
            identity = f"{call['id']}:{question['id']}" if question.get("id") else call["id"]
            lines.append(f"未回答 {scan_sessions.jst_timestamp(call.get('asked_at')) or '-'} "
                         f"id={identity} | {hourly_state.headline(question.get('question') or '-')}")
    for call in cast(list[dict], details["answered"]):
        identity = f"{call['id']}:{call['question_id']}" if call.get("question_id") else call["id"]
        for question, choice in call["answers"].items():
            lines.append(f"回答済み {scan_sessions.jst_timestamp(call.get('answered_at')) or '-'} "
                         f"id={identity} | {hourly_state.headline(question)} | {' '.join(str(choice).split())}")
    for ask in cast(list[dict], details["unseen_asks"]):
        lines.append(f"指揮が未読 {scan_sessions.jst_timestamp(ask.get('ts')) or '-'} "
                     f"id={ask['id']} | {ask['source']} | {hourly_state.headline(ask['text'])}")
    for event in cast(list[dict], details.get("matches", [])):
        lines.append(f"{event['at'] or '-'} {event['kind']} | {' '.join(event['text'].split())}")
    return "\n".join(lines)


def decision_asks(values: list[str], keys: list[str]) -> dict[str, str]:
    """Bindings to handed-off keys; reject a malformed or conflicting binding before sending."""
    bound = {}
    for value in values:
        key, separator, ask_id = value.rpartition("=")
        if not separator or not ask_id.strip() or key not in keys:
            raise ValueError("--decision-ask needs KEY=ID with a key also given as --decision")
        if key in bound and bound[key] != ask_id:
            raise ValueError(f"conflicting --decision-ask ids for {key}")
        bound[key] = ask_id
    return bound


def session_signature() -> str | None:
    """<session name>（HH:MM の定時） from this Claude Code session's record; None, said on stderr, when it
    cannot be read: the name is never guessed."""
    if run := hourly_state.role_run():
        name, started = run.get("title"), run.get("startedAt")
        if isinstance(name, str) and name.strip() and isinstance(started, (int, float)):
            return f"{name.strip()}（{datetime.fromtimestamp(started / 1000):%H:%M} の定時）"
        return None
    record = hourly_state.session_record()
    try:
        session = json.loads(record.read_text(encoding="utf-8"))
        name, started = session["name"].strip(), datetime.fromtimestamp(session["startedAt"] / 1000)
        if not name:
            raise ValueError("the session has no name")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
        print(f"handoff: sending without the run's signature: {record}: {error!r}", file=sys.stderr)
        return None
    return f"{name}（{started:%H:%M} の定時）"


def format_lead_changes(state: dict[str, object], since: datetime | None) -> list[str]:
    if since is None:
        return []
    changes = []
    for answer in cast(list[dict], state["answered"]):
        if (at := scan_sessions.parse_time(answer["answered_at"])) and at >= since:
            choices = "・".join(f"{question} → {choice}" for question, choice in answer["answers"].items())
            changes.append((at, f"{answer['answered_at']} 指揮の質問 {answer['id']} への回答: {excerpt(choices)}"))
    for call in cast(list[dict], state["pending_questions"]):
        for question in call["questions"]:
            if (at := scan_sessions.parse_time(question.get("answered_elsewhere"))) and at >= since:
                changes.append((at, f"{question['answered_elsewhere']} 指揮の質問 {call['id']} への回答を記録: "
                                    f"{question.get('header') or question.get('question') or '-'}"))
    for agent in cast(list[dict], state["agents"]):
        if (at := scan_sessions.parse_time(agent["state_started_at"])) and at >= since:
            changes.append((at, f"{agent['state_started_at']} 指揮の {agent['type']} が {agent['state']} に移行"))
    return [line for _, line in sorted(set(changes))]


def lead_changes(args: argparse.Namespace, since: datetime | None,
                 *, state: dict[str, object] | None = None) -> list[str]:
    if not args.lead_worktree or since is None:
        return []
    if state is None:
        try:
            state = lead_details(args.claude_projects.expanduser(), args.lead_worktree, args.orca,
                                 args.handoffs_dir.expanduser(), state=hourly_state.read(args.state_file.expanduser()))
        except (OSError, ValueError, LookupError, subprocess.SubprocessError) as error:
            return [f"指揮の今を再確認できません: {(getattr(error, 'stderr', None) or str(error)).strip()}"]
    return format_lead_changes(state, since)


def lead_unanswered(state: dict[str, object]) -> list[tuple[str, int, str]]:
    """Each question the lead still waits on: its call's id, its place in the call, and its text."""
    return [(str(call.get("id")), number, str(question.get("question") or question.get("header") or "-"))
            for call in cast(list[dict], state.get("pending_questions") or []) if isinstance(call, dict)
            for number, question in enumerate(call.get("questions") or [call], 1)
            if isinstance(question, dict) and not question.get("answered_elsewhere")]


def lead_stopped_reasons(state: dict[str, object]) -> list[str]:
    reasons: list[str] = []
    if api_error := state.get("api_error"):
        reasons.append(f"api_error={excerpt(api_error)}")
    if unanswered := [excerpt(text) for _, _, text in lead_unanswered(state)]:
        reasons.append(f"未回答の質問={len(unanswered)}件（{'・'.join(unanswered)}）")
    return reasons


def lead_resumed_token(at: str, state: dict[str, object]) -> str:
    """The lead's last message time, with a digest of what stops it now, if anything."""
    stopped = [state.get("api_error"), lead_unanswered(state)]
    digest = hashlib.sha256(json.dumps(stopped, ensure_ascii=False, default=str).encode()).hexdigest()[:12]
    return f"lead-resumed:{at}" + (f"@stopped-{digest}" if any(stopped) else "")


def lead_resumed_seen(seen: list[str], token: str, now_at: datetime | None, scan_at: datetime | None) -> bool:
    """Whether the sender saw this message, or an earlier one since the scan with the lead in the same state."""
    if token in seen:
        return True
    if now_at is None:
        return False
    prefix = "lead-resumed:"
    state = token.removeprefix(prefix).partition("@")[2]
    hm = f"{now_at.astimezone(scan_sessions.JST):%H:%M}"
    for wanted in seen:
        if not wanted.startswith(prefix):
            continue
        value, _, seen_state = wanted.removeprefix(prefix).partition("@")
        if seen_state != state:
            continue
        if value == hm:
            return True
        if ((parsed := scan_sessions.parse_time(value)) is not None and parsed <= now_at
                and (scan_at is None or parsed > scan_at)):
            return True
    return False


def lead_resumed_blocker(args: argparse.Namespace, read_dir: Path | None,
                         cutoff: datetime | None) -> tuple[list[str], dict[str, object] | None, bool]:
    if read_dir is None or not args.lead_worktree:
        return [], None, False
    path = read_dir / "lead-state.json"
    if not path.is_file():
        return [], None, False
    try:
        scan_lead = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], None, False
    if not isinstance(scan_lead, dict):
        return [], None, False
    reasons = lead_stopped_reasons(scan_lead)
    if not reasons:
        return [], None, False
    try:
        current = lead_details(args.claude_projects.expanduser(), args.lead_worktree, args.orca,
                               args.handoffs_dir.expanduser(), state=hourly_state.read(args.state_file.expanduser()))
    except (OSError, ValueError, LookupError, subprocess.SubprocessError) as error:
        print(f"handoff: 指揮の今を再確認できません: {(getattr(error, 'stderr', None) or str(error)).strip()}",
              file=sys.stderr)
        return [], None, False
    now_final = cast(dict, current.get("final") or {})
    scan_final = cast(dict, scan_lead.get("final") or {})
    now_at = scan_sessions.parse_time(now_final.get("at"))
    scan_at = scan_sessions.parse_time(scan_final.get("at"))
    now_text = str(now_final.get("text") or "").strip()
    scan_text = str(scan_final.get("text") or "").strip()
    screen_recovered = (now_at is None and bool(now_text)
                        and (now_text != scan_text or (bool(scan_lead.get("api_error")) and not current.get("api_error"))))
    timestamp_advanced = now_at is not None and (scan_at is None or now_at > scan_at)
    if not timestamp_advanced and not screen_recovered:
        return [], current, False
    if timestamp_advanced and now_at is not None:
        token = lead_resumed_token(now_final["at"], current)
        now_label = f"{now_at.astimezone(scan_sessions.JST):%H:%M}"
    else:
        digest = hashlib.sha256(now_text.encode("utf-8")).hexdigest()[:12]
        token = f"lead-resumed:screen:{digest}"
        now_label = "端末表示"
    if lead_resumed_seen(args.seen, token, now_at, scan_at):
        return [], current, False
    scan_last = f"{scan_at.astimezone(scan_sessions.JST):%H:%M}" if scan_at is not None else "なし"
    line = (f"走査の後に指揮が発言しました（走査時: {'、'.join(reasons)}、最後の発言 {scan_last}／"
            f"今: 最後の発言 {now_label}「{excerpt(now_text)}」）。本文の指揮の状態を直してください")
    changes = format_lead_changes(current, cutoff or scan_at)
    return [line, f"--seen {shlex.quote(token)}", *changes], current, True


def parse_backlog_owner(line: str) -> str:
    cleaned = line.strip().lstrip("-*").strip().strip("`")
    if meta := BACKLOG_METADATA_RE.search(cleaned):
        candidate = meta[3].split(" | ", 1)[0].strip()
        return candidate if candidate and not candidate.startswith(BACKLOG_NON_OWNER) else ""
    parts = [part.strip() for part in cleaned.split("|")]
    for index, part in enumerate(parts[1:], start=1):
        if BACKLOG_ELAPSED_PART.fullmatch(part) and index + 1 < len(parts):
            candidate = parts[index + 1]
            if candidate and not candidate.startswith(BACKLOG_NON_OWNER):
                return candidate
    for part in parts[1:]:
        if (not part or part.startswith(BACKLOG_NON_OWNER) or BACKLOG_ELAPSED_PART.fullmatch(part)
                or BACKLOG_TIME_RE.search(part) or BACKLOG_COMMENT_ID.search(part) or BACKLOG_URL_RE.search(part)):
            continue
        return part
    return ""


def parse_backlog_undelivered(body: str) -> list[tuple[int, BacklogReplyTarget]]:
    found: list[tuple[int, BacklogReplyTarget]] = []
    space = os.environ.get("BACKLOG_SPACE") or BACKLOG_SPACE
    for index, line in enumerate(body.splitlines()):
        if BACKLOG_UNDELIVERED not in line:
            continue
        match = BACKLOG_REPLY_LINE.match(line)
        if not match:
            continue
        key = match[1]
        cleaned = line.strip().lstrip("-*").strip().strip("`")
        if meta := BACKLOG_METADATA_RE.search(cleaned):
            comment_time, comment_id = meta[1], meta[2]
            owner = meta[3].split(" | ", 1)[0].strip()
            if not owner or owner.startswith(BACKLOG_NON_OWNER):
                continue
            url = f"https://{space}/view/{key}#comment-{comment_id}"
            found.append((index, BacklogReplyTarget(key, comment_id, comment_time, url, owner)))
            continue
        owner = parse_backlog_owner(cleaned)
        if not owner:
            continue
        after_summary = cleaned.partition("|")[2]
        comment_match = BACKLOG_COMMENT_ID.search(after_summary)
        comment_id = comment_match[1] if comment_match else None
        url = f"https://{space}/view/{key}#comment-{comment_id}" if comment_id else f"https://{space}/view/{key}"
        time_match = BACKLOG_TIME_RE.search(after_summary)
        comment_time = time_match[1] if time_match else "-"
        found.append((index, BacklogReplyTarget(key, comment_id, comment_time, url, owner)))
    return found


def worktree_matches(row: dict, owner: str, *, default_env: str | None = None) -> bool:
    path_value = str(row.get("path") or "")
    env, sep, raw_owner = owner.rpartition("::")
    row_env = row.get("environment") or default_env
    if sep and env != (row_env or ""):
        return False
    target = raw_owner if sep else owner
    if not target:
        return False
    candidates = {path_value, str(row.get("worktreeId") or ""), str(row.get("displayName") or ""),
                  str(row.get("branch") or "")}
    if path_value:
        loc = Path(path_value)
        candidates.add(loc.name)
        if loc.parent.name:
            candidates.add(f"{loc.parent.name}/{loc.name}")
    return target in candidates


def worktree_terminal_handles(row: dict, terminals: list[dict]) -> frozenset[str]:
    worktree_id = row.get("worktreeId")
    handles = {str(term["handle"]) for term in terminals
               if worktree_id and term.get("worktreeId") == worktree_id and term.get("handle")}
    handles.update(str(term["handle"]) for term in row.get("terminals") or [] if isinstance(term, dict) and term.get("handle"))
    return frozenset(handles)


def worktree_has_tab(row: dict, terminals: list[dict]) -> bool:
    worktree_id = row.get("worktreeId")
    matched_terms = [term for term in terminals if worktree_id and term.get("worktreeId") == worktree_id]
    if any(term.get("connected") is not False and (term.get("agentIdentity") or term.get("agent"))
           for term in matched_terms):
        return True
    if not matched_terms and any(term.get("connected") is not False and (term.get("agentIdentity") or term.get("agent"))
                                 for term in row.get("terminals") or []):
        return True
    return any(not agent.get("restoredUnconfirmed") and agent.get("state") in ("working", "waiting", "done")
               for agent in row.get("agents") or [])


def url_in_text(url: str, text: str) -> bool:
    return bool(re.search(rf"{re.escape(url)}(?![0-9A-Za-z_-])", text))


def consolidate_worktree_matches(
    rows: list[dict], terminals: list[dict], default_env: str | None = None,
) -> list[tuple[str | None, str, bool, frozenset[str], str | None, frozenset[str]]]:
    grouped: dict[tuple[str | None, str], list[dict]] = {}
    for row in rows:
        env = str(row.get("environment") or "") or default_env
        path = str(row.get("path") or row.get("worktreeId") or "")
        grouped.setdefault((env, path), []).append(row)
    consolidated: list[tuple[str | None, str, bool, frozenset[str], str | None, frozenset[str]]] = []
    for (env, path), group in grouped.items():
        has_tab = any(worktree_has_tab(row, terminals) for row in group)
        handles = frozenset().union(*(worktree_terminal_handles(row, terminals) for row in group))
        wt_ids = frozenset(str(row.get("worktreeId") or "") for row in group if row.get("worktreeId"))
        wt_id = next((str(row.get("worktreeId") or "") for row in group if row.get("worktreeId")), None) or None
        consolidated.append((env, path, has_tab, handles, wt_id, wt_ids))
    return consolidated


def resolve_lane_presence(owner: str, read_dir: Path | None, orca: str) -> LanePresence:
    scan_rows: list[dict] = []
    if read_dir is not None and (scan_file := read_dir / "scan.json").is_file():
        try:
            loaded = json.loads(scan_file.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                scan_rows = [row for row in loaded if isinstance(row, dict)]
        except (OSError, ValueError):
            scan_rows = []
    scan_matches = [row for row in scan_rows if worktree_matches(row, owner)]
    scan_consolidated = consolidate_worktree_matches(scan_matches, [])
    if len(scan_consolidated) > 1:
        candidates = tuple((env, path) for env, path, _, _, _, _ in scan_consolidated)
        return LanePresence(owner, None, False, ambiguous_candidates=candidates)
    scan_entry = scan_consolidated[0] if scan_consolidated else None
    environment = scan_entry[0] if scan_entry else (
        owner.partition("::")[0] if "::" in owner else None
    )
    extra = ["--environment", environment] if environment else []
    try:
        raw_worktrees = hourly_runtime.worktree_page(orca, environment=environment, timeout=scan_sessions.ORCA_TIMEOUT)
        worktrees = [{"environment": environment, **row} for row in raw_worktrees["worktrees"]]
        terminals = hourly_runtime.terminal_list(orca, *extra, timeout=scan_sessions.ORCA_TIMEOUT)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        if scan_entry is not None:
            env, path, has_tab, handles, wt_id, wt_ids = scan_entry
            return LanePresence(path or owner, env, has_tab, handles, wt_id, wt_ids)
        target = owner.partition("::")[2] if "::" in owner else owner
        return LanePresence(target, environment, None)
    live_matches = [row for row in worktrees if worktree_matches(row, owner, default_env=environment)]
    live_consolidated = consolidate_worktree_matches(live_matches, terminals, default_env=environment)
    if len(live_consolidated) > 1:
        candidates = tuple((env, path) for env, path, _, _, _, _ in live_consolidated)
        target = owner.partition("::")[2] if "::" in owner else owner
        return LanePresence(target, environment, False, ambiguous_candidates=candidates)
    if live_consolidated:
        env, path, has_tab, handles, wt_id, wt_ids = live_consolidated[0]
        return LanePresence(path or owner, env, has_tab, handles, wt_id, wt_ids)
    if scan_entry is not None:
        env, path, _, handles, wt_id, wt_ids = scan_entry
        return LanePresence(path or owner, env, False, handles, wt_id, wt_ids)
    target = owner.partition("::")[2] if "::" in owner else owner
    return LanePresence(target, environment, False)


def destination_key(target: str, environment: str | None) -> str:
    return f"{environment}::{target}" if environment else target


def event_matches_presence(presence: LanePresence, worktree_value: str, repo_value: str,
                           worktree_id_value: str) -> bool:
    known_ids = presence.worktree_ids | ({presence.worktree_id} if presence.worktree_id else set())
    if worktree_id_value and worktree_id_value in known_ids:
        return True
    if not worktree_value:
        return False
    if worktree_value == presence.target:
        return True
    loc = Path(presence.target)
    if repo_value:
        return loc.name == Path(worktree_value).name and loc.parent.name == repo_value
    return False


def known_handles_for_presence(presence: LanePresence, entries: list[dict], board: list[dict]) -> frozenset[str]:
    handles = set(presence.terminal_handles)
    for event in board:
        if (event.get("environment") or None) != presence.environment:
            continue
        wt = str(event.get("worktree") or event.get("workspace") or event.get("path") or "")
        repo = str(event.get("repo") or "")
        wt_id = str(event.get("worktreeId") or event.get("worktree_id") or "")
        if event.get("type") == "start" and event.get("to") and event_matches_presence(presence, wt, repo, wt_id):
            handles.add(str(event["to"]))
        sender_handle = str(event.get("from") or "")
        if sender_handle.startswith("term_") and event_matches_presence(presence, wt, repo, wt_id):
            handles.add(sender_handle)
    for item in entries:
        handle = str(item.get("handle") or "")
        if not handle.startswith("term_"):
            continue
        if hourly_state.host_environment(item.get("host")) != presence.environment:
            continue
        wt = str(item.get("worktree") or "")
        repo = str(item.get("repo") or "")
        if event_matches_presence(presence, wt, repo, ""):
            handles.add(handle)
    return frozenset(handles)


def prior_backlog_delivery(handoffs_dir: Path, board: list[dict], entries: list[dict], target: BacklogReplyTarget,
                           presence: LanePresence) -> tuple[str, bool] | None:
    dest = destination_key(presence.target, presence.environment)
    log_path = handoffs_dir / BACKLOG_DELIVERIES_LOG
    if log_path.is_file():
        try:
            for raw in log_path.read_text(encoding="utf-8").splitlines():
                if not raw.strip():
                    continue
                item = json.loads(raw)
                if not (isinstance(item, dict) and item.get("kind") == "send"
                        and item.get("key") == target.key and item.get("url") == target.url):
                    continue
                recorded_dest = item.get("destination") or destination_key(
                    str(item.get("target") or ""), item.get("environment") or None
                )
                same_id = (presence.worktree_id and item.get("worktree_id") == presence.worktree_id
                           and (item.get("environment") or None) == presence.environment)
                if recorded_dest == dest or same_id:
                    at = scan_sessions.parse_time(item.get("delivered_at"))
                    if at is not None:
                        return f"{at.astimezone(scan_sessions.JST):%H:%M}", bool(item.get("limited"))
        except (OSError, ValueError):
            pass
    valid_targets = {presence.target, dest, *known_handles_for_presence(presence, entries, board)}
    for event in reversed(board):
        if event.get("type") != "send" or event.get("source") != "send":
            continue
        if not url_in_text(target.url, str(event.get("text") or "")):
            continue
        event_env = event.get("environment") or None
        if event_env != presence.environment:
            continue
        event_wt_id = str(event.get("worktreeId") or event.get("worktree_id") or "")
        if (str(event.get("to") or "") in valid_targets
                or (presence.worktree_id and event_wt_id == presence.worktree_id)):
            at = scan_sessions.parse_time(event.get("ts"))
            if at is not None:
                return f"{at.astimezone(scan_sessions.JST):%H:%M}", False
    return None


def record_backlog_delivery(handoffs_dir: Path, target: BacklogReplyTarget, presence: LanePresence,
                            delivered_at: datetime, *, limited: bool = False) -> None:
    handoffs_dir.mkdir(parents=True, exist_ok=True)
    log_path = handoffs_dir / BACKLOG_DELIVERIES_LOG
    record = {
        "key": target.key,
        "comment_id": target.comment_id,
        "url": target.url,
        "worktree": Path(presence.target).name,
        "target": presence.target,
        "environment": presence.environment,
        "worktree_id": presence.worktree_id,
        "destination": destination_key(presence.target, presence.environment),
        "delivered_at": delivered_at.astimezone(scan_sessions.JST).isoformat(timespec="seconds"),
        "kind": "send",
        **({"limited": True} if limited else {}),
    }
    with log_path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(record, ensure_ascii=False) + "\n")


def open_escalation_exists(entries: list[dict], key: str, url: str) -> bool:
    closed = inbox_read.answered_ids(inbox_read.answers_path()) | set(inbox_read.withdrawal_times(entries))
    for ask in inbox_read.open_asks(entries, closed):
        report = ask.report
        text = str(report.get("text") or "")
        if report.get("waits_on") == "指揮" and key in text and url_in_text(url, text):
            return True
    return False


def deliver_backlog_comments(body: str, args: argparse.Namespace, read_dir: Path | None,
                             entries: list[dict], board: list[dict]) -> tuple[str, list[BacklogEscalation]]:
    matched = parse_backlog_undelivered(body)
    if not matched:
        return body, []
    send_bin = (args.send.expanduser() if getattr(args, "send", None) is not None
                else Path(args.notify).expanduser().with_name("send"))
    handoffs_dir = args.handoffs_dir.expanduser()
    handoffs_dir.mkdir(parents=True, exist_ok=True)
    lock_path = handoffs_dir / f"{BACKLOG_DELIVERIES_LOG}.lock"
    lines = body.splitlines()
    grouped: dict[tuple[str, str, str], tuple[BacklogReplyTarget, list[int]]] = {}
    for line_index, item in matched:
        identity = (item.key, item.url, item.owner)
        if identity not in grouped:
            grouped[identity] = (item, [])
        grouped[identity][1].append(line_index)
    escalations: list[BacklogEscalation] = []
    for item, line_indices in grouped.values():
        presence = resolve_lane_presence(item.owner, read_dir, args.orca)
        message = f"{item.key} に社外からコメントがありました。{item.url} を確認してください。"
        reason = ""
        use_reopen = False
        delivered_mark: str | None = None
        with lock_path.open("a+") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            if presence.ambiguous_candidates:
                labels = [f"{cand_path}（環境: {cand_env or 'ローカル'}）" for cand_env, cand_path in presence.ambiguous_candidates]
                reason = f"作業場名 {item.owner} が複数一致します（{'、'.join(labels)}）"
                use_reopen = False
            elif prior := prior_backlog_delivery(handoffs_dir, board, entries, item, presence):
                hhmm, was_limited = prior
                delivered_mark = (f"担当へ送達（{hhmm}・利用上限で処理停止中）"
                                  if was_limited else f"担当へ送達（{hhmm}）")
            elif presence.has_agent_tab is False:
                reason = "担当のタブなし"
                use_reopen = presence.environment is None
            else:
                command = [str(send_bin), presence.target, message]
                if presence.environment:
                    command.extend(["--environment", presence.environment])
                try:
                    completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
                    stdout_stripped = (completed.stdout or "").lstrip()
                    output = (completed.stdout or "").strip() or (completed.stderr or "").strip()
                    is_failed = stdout_stripped.startswith("FAILED:")
                    is_limited = completed.returncode == 3 or stdout_stripped.startswith("LIMITED:")
                    if not is_failed and (completed.returncode == 0 or is_limited):
                        now_jst = datetime.now(scan_sessions.JST)
                        try:
                            record_backlog_delivery(handoffs_dir, item, presence, now_jst, limited=is_limited)
                        except OSError as error:
                            print(f"handoff: 社外コメント送達記録を保存できません: {error}", file=sys.stderr)
                        delivered_mark = (f"担当へ送達（{now_jst:%H:%M}・利用上限で処理停止中）"
                                          if is_limited else f"担当へ送達（{now_jst:%H:%M}）")
                        if is_limited:
                            print(f"handoff: {item.key} は到達済みですが利用上限で処理停止中です（再送不要）: {output}",
                                  file=sys.stderr)
                    else:
                        reason = output or f"send exit {completed.returncode}"
                        use_reopen = presence.environment is None and "担当は閉じている" in reason
                except (OSError, subprocess.TimeoutExpired) as error:
                    reason = str(error)
        if delivered_mark is not None:
            for idx in line_indices:
                lines[idx] = lines[idx].replace(BACKLOG_UNDELIVERED, delivered_mark)
            continue
        if open_escalation_exists(entries, item.key, item.url):
            continue
        if presence.ambiguous_candidates:
            candidate_lines = "\n".join(
                f"- 環境: {cand_env or 'ローカル'} / 作業場: {cand_path}"
                for cand_env, cand_path in presence.ambiguous_candidates
            )
            ask_body = (
                f"{item.key} の社外コメントを担当へ送達できませんでした（{reason}）。\n"
                f"課題キー: {item.key}\n"
                f"コメント時刻: {item.comment_time}\n"
                f"コメント URL: {item.url}\n"
                f"候補:\n{candidate_lines}\n"
                "宛先の作業場を 1 つ選び、フルパス（別環境は --environment 付き）で send を実行してください。"
            )
        else:
            runnable_parts = [str(send_bin), presence.target, message]
            if presence.environment:
                runnable_parts.extend(["--environment", presence.environment])
            elif use_reopen:
                runnable_parts.append("--reopen")
            ask_body = (
                f"{item.key} の社外コメントを担当へ送達できませんでした（{reason}）。\n"
                f"課題キー: {item.key}\n"
                f"コメント時刻: {item.comment_time}\n"
                f"コメント URL: {item.url}\n"
                f"作業場: {presence.target}"
                + (f"（環境: {presence.environment}）" if presence.environment else "")
                + f"\n実行コマンド:\n{shlex.join(runnable_parts)}"
            )
        escalations.append(BacklogEscalation(item.key, item.url, ask_body))
    return "\n".join(lines), escalations


def record_handoff_keys(path: Path, entries: tuple[lead_decisions.HandOff, ...]) -> None:
    remaining = entries
    for delay in (0.25, 0.5, None):
        try:
            lead_decisions.append(path, *remaining)
            return
        except CommitmentWriteError as error:
            if delay is None or "database is locked" not in str(error).casefold():
                raise
            time.sleep(delay)
            try:
                saved = set(lead_decisions.handed_off(path))
            except OSError:
                continue
            remaining = tuple(entry for entry in remaining if entry not in saved)
            if not remaining:
                return


def named_worktree(body: str, keys: list[str], alias: str) -> bool:
    return (re.search(rf"(?<![\w./-])(?<!::){re.escape(alias)}(?![\w/-]|\.[\w-]|::)", body, re.ASCII) is not None
            or any(key == f"row:{alias}" or (
                key.startswith(("next:", "ask:")) and key.partition(":")[2].rpartition("::")[0] == alias)
                   for key in keys))


def blocked_worktree_handoffs(body: str, keys: list[str], decisions: Mapping[str, lead_decisions.Decision],
                              args: argparse.Namespace) -> list[str]:
    blocked = []
    open_asks = None
    questions = None
    local_paths = None
    for identity, decision in hourly_state.no_handoff_decisions(decisions).items():
        environment, sep, raw_path = identity.partition("::")
        path = Path(raw_path if sep else identity)
        aliases = scan_sessions.row_aliases({"path": str(path), "repo": path.parent.name,
                                            "environment": environment if sep else None})
        qualified = {alias for alias in aliases if not sep or "::" in alias} | {identity}
        if not sep and path.is_relative_to(Path.home()):
            qualified.add(f"~/{path.relative_to(Path.home())}")
        if any(named_worktree(body, keys, alias) for alias in qualified - {path.name}):
            named = True
        elif not sep and named_worktree(body, keys, path.name):
            if local_paths is None:
                try:
                    local_paths = {Path(item["path"]) for item in
                                   hourly_runtime.worktree_page(args.orca)["worktrees"] if item.get("path")}
                except hourly_state.READ_ERRORS as error:
                    print(f"作業場名を照合できません（{path.name}）: {error}", file=sys.stderr)
                    local_paths = set()
            matches = {candidate for candidate in local_paths if candidate.name == path.name}
            if len(matches) > 1:
                print(f"同名の作業場が複数あるため {path.name} を照合できません。リポジトリ名かパスで指定してください。",
                      file=sys.stderr)
            named = matches == {path}
        else:
            named = False
        if not named:
            continue
        row = hourly_state.live_handoff_row(identity, args.orca, args.claude_projects)
        if row is None or not hourly_state.no_handoff_applies(decision, row, hourly_state.prompt_question_at(row)):
            continue
        if open_asks is None:
            entries = inbox_read.inbox_entries(args.inbox.expanduser())
            answered = inbox_read.answered_ids(inbox_read.answers_path()) | frozenset(inbox_read.withdrawal_times(entries))
            open_asks = inbox_read.open_asks(entries, answered)
            questions = hourly_state.read(args.state_file.expanduser())["questions"].values()
        handles = {term["handle"] for term in row.get("terminals") or [] if term.get("handle")}
        question_times = [item["asked_at"] for item in questions or () if item.get("row") == identity
                          and item["answer"] is None and not item.get("withdrawn_at")]
        question_times.extend(ask.report.get("ts") for ask in open_asks
                              if (not sep or ask.report.get("host") or ask.report.get("handle") in handles)
                              and scan_sessions.ask_targets(ask.report, row, handles,
                                                            {(row.get("environment"), h) for h in handles}))
        if hourly_state.no_handoff_applies(decision, row, *question_times):
            cancel = f"lead_decisions.py record --handoff {shlex.quote(identity)} --answer-file FILE"
            blocked.append(f"{identity}（{decision.decided_at}） {decision.answer}\n解除する場合は {cancel}")
    return blocked


def send(args: argparse.Namespace, deliver: Deliver, sender: inbox_read.Sender) -> int:
    keys = list(dict.fromkeys(lead_decisions.checked_key(value, "--decision", "キーごとに --decision を繰り返してください")
                              for value in args.decision))
    answered = lead_decisions.latest(lead_decisions.records(args.decisions_file.expanduser()))
    bound = decision_asks(args.decision_ask, keys)
    history = [item for item in lead_decisions.handed_off(args.handed_off_file.expanduser()) if item.decision in keys]
    selected = {**{item.decision: item.ask_id for item in history if item.ask_id}, **bound}
    checked = {item.decision for item in history} | selected.keys()
    inbox = args.inbox.expanduser()
    asks = {row["id"]: row for row in inbox_read.inbox_entries(inbox)
            if row.get("kind") == "ask" and row.get("id")} if checked else {}
    choices = lead_decisions.ask_answers(inbox_read.answers_path()) if asks else {}
    questions = hourly_state.read(args.state_file.expanduser())["questions"].values() if asks else ()
    settled = []
    for key in keys:
        if key in answered and lead_decisions.decision_for_handoff(answered[key].view(), key in checked):
            settled.append(f"{key}: {answered[key].answer}")
        elif key in checked and (proof := lead_decisions.bound_handoff_answer(key, selected.get(key), choices, asks, questions)):
            settled.append(f"{key}: ask {proof.get('id') or selected.get(key) or key} の回答を記録済みです")
    body = args.body_file.read_text(encoding="utf-8").strip()
    if not body:
        raise ValueError(f"empty handoff: {args.body_file}")
    if excluded := blocked_worktree_handoffs(body, keys, answered, args):
        print("handoff: 未送信。引き継がない決定のある作業場が含まれています。",
              *excluded, sep="\n", file=sys.stderr)
        return 1
    explicit_read_dir = args.read_dir.expanduser() if args.read_dir is not None else None
    saved = saved_read(args.reads_dir.expanduser(), inbox, offset=args.since) if explicit_read_dir is None else None
    read_dir = explicit_read_dir if explicit_read_dir is not None else (saved[0] if saved is not None else None)
    if args.since is not None:
        since = args.since
    elif explicit_read_dir is not None:
        since = read_dir_offset(explicit_read_dir, inbox)
    else:
        since = saved_read_offset(args.reads_dir.expanduser(), inbox)
    before, after, end = inbox_around(inbox, since)
    blockers = []
    if settled:
        blockers.extend(["the lead already answered; follow each answer and drop it from the handoff:", *settled])
    if problems := backlog_turn.contacted_problems(body):
        blockers.extend(["次の課題の「連絡済に変更」を引き継ぎから外すか、正しい状態に直してください:", *problems])
    if not args.force:
        later = inbox_read.later_runs(args.orca, "handoff")
        if any(run.get("status") != "skipped_precheck" for run in later):
            blockers.extend(["a later scheduled run began. Leave the handoff to the run "
                             "that owns the read position; --force sends it as written:",
                             *(hourly_runtime.later_run_note(run) for run in later)])
        else:
            for run in later:
                print(hourly_runtime.later_run_note(run), file=sys.stderr)
    cutoff = read_time(before)
    found = overtaken(body, before, after, sender, os.environ.get("ORCA_TERMINAL_HANDLE", ""),
                      inbox_read.answers_path())
    found.extend(removal_reports(keys, after))
    board = timeline.entries(args.board_events.expanduser())
    if args.lead_worktree:
        found.extend(handed_work(board, [*before, *after], args.lead_worktree, cutoff, body, keys))
    if own := [reason.line for reason in found if reason.own]:
        print("handoff: this run's deliveries need no --seen:", *own, sep="\n", file=sys.stderr)
    resumed_lines, current_lead, resumed_has_changes = ([], None, False) if args.force else lead_resumed_blocker(
        args, read_dir, cutoff)
    if not args.force and (left := unseen(found, args.seen)):
        blockers.extend(["after --since, another tab reported, an ask was answered, a removal target reported, "
                         "or the lead handed work to a named worktree. Read each event in full, update the body, "
                         "then include these --seen arguments:",
                         *(reason.line for reason in left),
                         " ".join(f"--seen {shlex.quote(reason_id)}" for reason_id in
                                  dict.fromkeys(reason.id for reason in left)),
                         *([] if resumed_has_changes else lead_changes(args, cutoff, state=current_lead))])
    if resumed_lines:
        blockers.extend(resumed_lines)
    if blockers:
        print("handoff: 未送信", *blockers, sep="\n", file=sys.stderr)
        return 1
    try:
        if pr_answers := list(handoff_pr_answers.send_notes(body, [*before, *after], lead=args.lead_worktree,
                                                            hourly=str(workspace()), state_file=args.state_file)):
            print("handoff: PR の更新より新しい定時の引き継ぎへの回答", *pr_answers, sep="\n", file=sys.stderr)
    except (OSError, ValueError, RuntimeError, TypeError, LookupError) as error:
        print(f"handoff: PR の回答を照合できません: {error}", file=sys.stderr)
    reports = late_reports(after)
    facts = ["—— 送る直前に道具が足した事実 ——",
             f"走査の開始後に届いた報告: {len(reports)} 件" + ("" if reports else "（なし）"), *reports]
    if refs := getattr(args, "delivery", []):
        if read_dir is None:
            raise ValueError("送達対象には --read-dir でこの回の保存先を指定してください")
        logs = hourly_delivery.Logs(inbox, args.board_events.expanduser(), inbox_read.answers_path())
        selected = hourly_delivery.selection(read_dir, refs, logs=logs)
        facts.append("\n\n".join(map(hourly_delivery.message, selected)))
    lead_now = lead_state(args.claude_projects.expanduser(), args.lead_worktree, args.orca) if args.lead_worktree else None
    if lead_now:
        facts.append(lead_now)
    appendix = "\n".join(facts)
    signature = session_signature()
    entries = [*before, *after]
    open_count = len(inbox_read.open_asks(entries, inbox_read.answered_ids(inbox_read.answers_path())
                                          | set(inbox_read.withdrawal_times(entries))))
    alert = watch_alert(inbox_read.watch_status(inbox_read.LEAD_WATCH_CURSOR), f"未回答の ask {open_count} 件",
                        datetime.now(timezone.utc))
    written = "\n\n".join([*([alert] if alert else []),
                            SIGNATURE_LINE.sub("", body).rstrip() if signature else body,
                            *([signature] if signature else [])])
    if args.kind == "ask":
        deliver(args.kind, written, appendix, check_only=True)
    if keys:
        try:
            record_handoff_keys(args.handed_off_file.expanduser(),
                                tuple(lead_decisions.HandOff.now(key, bound.get(key)) for key in keys))
        except CommitmentWriteError as error:
            print(f"handoff: 未送信。引き継ぎの鍵を記録できません: {error}", file=sys.stderr)
            return 1
    updated_body, escalations = deliver_backlog_comments(body, args, read_dir, entries, board)
    if updated_body != body:
        written = "\n\n".join([*([alert] if alert else []),
                               SIGNATURE_LINE.sub("", updated_body).rstrip() if signature else updated_body,
                               *([signature] if signature else [])])
    deliver(args.kind, written, appendix)
    sent = datetime.now(scan_sessions.JST)
    text = f"{written.strip()}\n\n{appendix}"
    try:
        # triage-notify records the text stripped with the appendix after it, under this workspace's name and
        # this Mac's host.
        end = inbox_read.end_past(inbox, end, lambda item: item.get("kind") == args.kind
                                  and item.get("text") == text and sender.sent(item))
    except OSError as error:
        print(f"handoff: sent, but the inbox could not be read again, so NEXT_OFFSET stays before "
              f"this handoff: {error}", file=sys.stderr)
    notify_bin = Path(args.notify).expanduser()
    escalation_errors: list[str] = []
    for escalation in escalations:
        notify_cmd = [str(notify_bin), "--kind", "ask", "--waits-on", "指揮", escalation.body]
        try:
            subprocess.run(notify_cmd, check=True, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as error:
            detail = (getattr(error, "stderr", None) or str(error)).strip()
            escalation_errors.append(
                f"handoff: {escalation.key} の指揮あて ask 送信に失敗しました: {detail}。"
                f"引き継ぎ本体は送信済みです。この課題だけ再送: {shlex.join(notify_cmd)}"
            )
            continue
        try:
            expected_text = escalation.body.strip()
            end = inbox_read.end_past(inbox, end, lambda item: item.get("kind") == "ask"
                                      and item.get("text") == expected_text and sender.sent(item))
        except OSError as error:
            print(f"handoff: escalation ask sent, but inbox could not be read again: {error}", file=sys.stderr)
    try:
        SavedHandoff(text=text, kind=args.kind, decisions=keys, sent_at=sent.isoformat(timespec="seconds"),
                     next_offset=end).save(args.handoffs_dir.expanduser(), sent)
    except OSError as error:
        print(f"handoff: sent, but it could not be kept for `last`: {error}", file=sys.stderr)
    print(f"NEXT_OFFSET={end}")
    print(f"handoff: 送信済み（{sent.isoformat(timespec='seconds')}）", file=sys.stderr)
    if lead_now:
        print(lead_now, file=sys.stderr)
    for error_line in escalation_errors:
        print(error_line, file=sys.stderr)
    return 1 if escalation_errors else 0


def read_dir_offset(read_dir: Path, inbox: Path) -> int:
    source = str(inbox.resolve())
    try:
        data = json.loads((read_dir / "inbox.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"--read-dir {read_dir} has no readable inbox.json: {error}") from error
    if isinstance(data, dict) and data.get("inbox") == source and type(data.get("next_offset")) is int:
        return data["next_offset"]
    raise ValueError(f"--read-dir {read_dir} inbox.json does not match {inbox}; pass --since explicitly")


def saved_read(reads: Path, inbox: Path, *, offset: int | None = None) -> tuple[Path, int] | None:
    pane = os.environ.get("ORCA_PANE_KEY")
    if pane:
        source = str(inbox.resolve())
        for path in sorted(reads.glob("*/inbox.json"), reverse=True):
            if path.parent.is_symlink():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (isinstance(data, dict) and data.get("pane") == pane and data.get("inbox") == source
                    and type(data.get("next_offset")) is int
                    and (offset is None or data["next_offset"] == offset)):
                return path.parent, data["next_offset"]
    return None


def saved_read_offset(reads: Path, inbox: Path) -> int:
    found = saved_read(reads, inbox)
    if found is not None:
        return found[1]
    raise ValueError("no saved NEXT_OFFSET for this pane and inbox; pass --since with the initial read's NEXT_OFFSET")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    kept = argparse.ArgumentParser(add_help=False)
    kept.add_argument("--handoffs-dir", type=Path, default=HANDOFFS,
                      help="where each sent handoff is kept (default: %(default)s)")
    commands = parser.add_subparsers(dest="action", required=True)
    lead = argparse.ArgumentParser(add_help=False)
    lead.add_argument("--lead-worktree", help="the lead's worktree (default: the shared state's appointed lead)")
    lead.add_argument("--state-file", type=Path, default=Path(hourly_state.DEFAULT_STATE),
                      help="shared hourly state JSON (default: %(default)s)")
    lead.add_argument("--claude-projects", type=Path, default=Path("~/.claude/projects"),
                      help="Claude Code transcript root (default: %(default)s)")
    state_command = commands.add_parser(
        "lead-state", parents=[kept, lead],
        description="JSON keys: worktree (path), agents (type, state, state_started_at, stopped_at, main_agent), "
                    "final (at, text: the lead's newest message of its own, past a running turn or an API error), "
                    "api_error (an unrecovered turn error, or null after the rendered screen proves recovery), "
                    "transcript (current transcript path, or null), "
                    "user_messages (at, text: user speech since the newest kept handoff, no task notifications), "
                    "pending_questions (id, asked_at, questions with choices; answered_elsewhere is the answer time, "
                    "answer_source names its shared record; a fully answered call has close_selector commands), "
                    "answered (questions answered since the newest kept handoff: id, asked_at, answered_at, "
                    "answers by question, notes by question), "
                    "rejected (questions closed unanswered since the newest kept handoff, with ask/close times), "
                    "unseen_asks (id, ts, source, text: open asks whose ID is absent from the lead's transcripts "
                    "outside queued input; includes asks received after final when the watch is stopped), "
                    "terminals (handle, screen_tail: 画面の末尾の行の配列（文字列ではない）), "
                    "queued_input (instructions and enqueue times; handled_at marks notifications already read "
                    "or answered, excluded from stall judgment and send's undelivered list). "
                    "With --grep: matches (at, kind, text, optional tool id), filtered by --since.",
        help="print the appointed lead's current state as JSON, with the questions answered (answered) and closed "
             "unanswered (rejected) since the newest kept handoff")
    state_command.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"),
                               help="Orca CLI executable (default: %(default)s)")
    launch = commands.add_parser("lead-command", help="print the Orca launch command for the configured lead")
    launch.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"))
    output = state_command.add_mutually_exclusive_group()
    output.add_argument("--summary", action="store_true", help="one line per unanswered, answered, or unseen question")
    output.add_argument("--out", type=Path, metavar="FILE",
                               help="atomically write JSON to FILE instead of stdout")
    state_command.add_argument("--grep", metavar="WORD", help="add transcript events containing literal WORD (case ignored)")
    state_command.add_argument("--since", type=inbox_read.since_time, metavar="HH:MM|ISO",
                               help="only --grep events at or after this ISO time or most recent local HH:MM")
    send_command = commands.add_parser("send", parents=[kept, lead],
                                       help="add the reports and lead state of the moment and the run's signature, "
                                            "then send",
                                       description="本文の PR の更新より新しい指揮の回答があれば、回答と記録コマンドを"
                                                   "標準エラーに表示します。番号だけの回答は候補として表示します。")
    send_command.add_argument("--body-file", type=Path, required=True, help="UTF-8 file with the handoff the run wrote")
    send_command.add_argument("--since", type=int,
                              help="the initial inbox read's NEXT_OFFSET (default: this pane's saved hourly read)")
    send_command.add_argument("--reads-dir", type=Path, default=Path("~/.cache/orca-session-triage/reads"),
                              help="the hourly_read.py --output-root to search when --since is omitted")
    send_command.add_argument("--read-dir", type=Path,
                              help="this handoff's specific hourly_read.py run directory (reads/<run>)")
    send_command.add_argument("--decision", action="append", default=[],
                              help="a handed-off question's key, as given to lead_decisions.py; repeat per question")
    send_command.add_argument("--decision-ask", action="append", default=[], metavar="KEY=ID",
                              help="bind a --decision key to an inbox ask id; repeat per key")
    send_command.add_argument("--seen", action="append", default=[], metavar="ID",
                              help="a report or answered ask the body already reflects, by its id or first 8+ "
                                   "characters, taken off the reasons not to send; repeat per id")
    send_command.add_argument("--delivery", action="append", default=[], metavar="REF",
                              help="この回の ask または tracker 差分を本文に追加する（項目ごとに指定）")
    send_command.add_argument("--force", action="store_true",
                              help="skip freshness checks: a later scheduled run, another tab's reports, "
                                   "answers to the asks the body names, removal targets' new reports, and the "
                                   "lead's sends to worktrees the body names")
    send_command.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"),
                              help="Orca CLI executable that lists the later scheduled runs (default: %(default)s)")
    send_command.add_argument("--kind", choices=("ask", "info"), default="ask",
                              help="triage-notify kind (default: ask)")
    send_command.add_argument("--inbox", type=Path, default=Path(os.environ.get("TRIAGE_INBOX") or INBOX),
                              help="triage inbox (default: $TRIAGE_INBOX or %(default)s)")
    send_command.add_argument("--board-events", type=Path,
                              default=Path(os.environ.get("ORCA_BOARD_EVENTS") or timeline.BOARD_EVENTS),
                              help="the board's event log, where send and spawn-lane record the work they hand a "
                                   "worktree (default: $ORCA_BOARD_EVENTS or %(default)s)")
    send_command.add_argument("--decisions-file", type=Path, default=lead_decisions.DEFAULT_LOG,
                              help="the lead's decision log (default: %(default)s)")
    send_command.add_argument("--handed-off-file", type=Path, default=lead_decisions.HANDED_OFF_LOG,
                              help="where the handed-off --decision keys are appended (default: %(default)s)")
    send_command.add_argument("--notify", default=NOTIFY, help="triage-notify executable (default: %(default)s)")
    send_command.add_argument("--send", type=Path,
                              help="send executable for undelivered external Backlog comments (default: beside --notify)")
    commands.add_parser("last", parents=[kept],
                        help="print the newest kept handoff: its time, kind, NEXT_OFFSET, keys, then its text")
    search_command = commands.add_parser(
        "search", parents=[kept],
        help="print each kept handoff whose text or decision keys hold any WORD (case ignored): its time, kind, and "
             "file, then the matching lines and keys")
    search_command.add_argument("words", nargs="+", metavar="WORD")
    search_command.add_argument("--since", type=inbox_read.since_time,
                                help="only handoffs sent at or after this ISO time or most recent local HH:MM")
    args = parser.parse_args(argv)
    try:
        if args.action == "search":
            return search(args.handoffs_dir.expanduser(), args.words, args.since)
        if args.action == "last":
            path, handoff = SavedHandoff.newest(args.handoffs_dir.expanduser())
            print(handoff.shown(path))
            return 0
        if args.action == "lead-command":
            if not (role := triage_roles.load_roles().get("lead")) or not role.agent_id:
                raise ValueError("lead-command requires a lead workspace and agentId in ORCA_TRIAGE_ROLES")
            provider = triage_providers.adapter(role.agent_id)
            arguments = [args.orca, "agent", "launch", "--agent", provider.agent_id,
                         "--worktree", f"path:{role.workspace}"]
            if role.model:
                arguments.extend(provider.model_args(role.model))
            print(shlex.join(arguments))
            return 0
        if args.lead_worktree is None:
            appointed = hourly_state.appointed_lead(hourly_state.read(args.state_file.expanduser()))
            args.lead_worktree = str(appointed) if appointed else None
        if args.action == "lead-state":
            if not args.lead_worktree:
                raise ValueError("--lead-worktree or an appointed lead in --state-file is required")
            if args.since is not None and args.grep is None:
                raise ValueError("lead-state --since requires --grep WORD")
            details = lead_details(args.claude_projects.expanduser(), args.lead_worktree, args.orca,
                                   args.handoffs_dir.expanduser(), state=hourly_state.read(args.state_file.expanduser()),
                                   grep=args.grep, since=args.since)
            if args.summary:
                print(lead_summary(details))
            else:
                json_output.emit(details, args.out)
            return 0
        return send(args, triage_notify(Path(args.notify).expanduser()), inbox_read.Sender.of(workspace()))
    except subprocess.CalledProcessError as error:
        command = "Orca" if args.action == "lead-state" else "triage-notify"
        print(f"handoff: {command} failed: {(error.stderr or '').strip() or error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, LookupError, subprocess.TimeoutExpired, CommitmentWriteError) as error:
        print(f"handoff: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
