"""What shows that an inbox ask was answered, for tools that must not take a mark for an answer.

An answer is one of:
- a decision the lead recorded with lead_decisions.py, the latest one per key (a later record replaces the earlier);
- an AskUserQuestion answer in the Claude transcripts of the worktrees that ask the user (the lead's, and the
  hourly runs' triage workspace);
- an answer `send --ask <id>[:<n>]` delivered, with or without --decision (`send --decision` or `send` in
  ask-answers.jsonl).
- an explicit answer or correction `hourly_state.py answered` recorded under the linked ask id.
- an answer the asking lane received in its own tab and recorded from the local transcript or with `triage-notify --answered`.

Only an answer that came after the ask and names it is proof: one delivered to it, or for an ask without
structured questions one naming its id (in full or its first 8 or more characters), and for an ask with them one
per question, delivered to `<id>:<n>` or quoting the question as `inbox_read.py questions` shows it (its text, then
its issue in brackets) when no other ask of the inbox shows the same. An answer that names only the asking worktree or a
PR number of the ask (`#1234`, `owner/repo#1234`) is related: a lane asks more than once, so it is a candidate to
check, never proof. A mark `inbox_read.py answered` wrote is not an answer: on 2026-10-29 an ask marked answered
in bulk waited 25 hours with no answer anywhere. inbox_read.py `answered --before` refuses to mark an ask without
proof, and hourly_state.py `stale-asks` reads the waiting rows of a scan against them.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
import json
from operator import attrgetter, itemgetter
import os
from pathlib import Path
import re
import subprocess

import ask_state
import hourly_runtime
import lead_decisions
import inbox_read
import retro
import scan_sessions
import triage_providers
import triage_roles

# How ask-answers.jsonl records an answer send delivered to the ask, with and without --decision.
DELIVERED = ("send --decision", "send")
# A worktree name this short ("main", "web") appears in unrelated answers.
NAME_MIN = 4
# `#1234` or `owner/repo#1234`; shorter numbers are too common to name a PR.
PR_NUMBER = re.compile(r"(?<![#\d])#(\d{3,})(?!\d)")
ID_PREFIX = 8
ASK_KEY = re.compile(r"(?<![\w-])ask-([a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}|\w+)")
# A word of a question a user's own message may repeat: two or more kanji, katakana, or letters and digits.
QUESTION_WORD = re.compile(r"[一-龯々]{2,}|[ァ-ヺー]{2,}|[A-Za-z0-9_]{2,}")
# rm_check.py asks the lead `remove:<path>` about a worktree's keep note: an answer about the worktree, not to its ask.
NOT_ANSWERS = ("remove:",)
# The toolUseResult Claude Code writes when the user closes a tool's prompt, an AskUserQuestion's included.
REJECTED = "User rejected tool use"
CODEX_ASK_REF = re.compile(r"\[ask ([\w-]+(?::[1-9]\d*)?)\]")


@dataclass(frozen=True)
class Answer:
    at: datetime
    source: str
    text: str
    ask_id: str | None = None  # the `<id>` or `<id>:<n>` a delivered answer names exactly
    answered: tuple[str, ...] = ()  # the questions an AskUserQuestion answer answered, as it showed them
    free_text: bool = False  # a user's ordinary message is a candidate, never proof
    selections: tuple[tuple[str, str], ...] = ()


def key_ask_id(key: str) -> str | None:
    found = ASK_KEY.search(key)
    return found.group(1) if found else None


def names_ask_id(named: str, ask_id: str) -> bool:
    return named == ask_id or len(named) >= ID_PREFIX and ask_id.startswith(named)


def matches_ask(answer: Answer, ask_id: str, number: int | None = None) -> bool:
    named = answer.ask_id or ""
    if answer.source.startswith("lead_decisions "):
        return names_ask_id(named, ask_id)
    return named in (ask_id, f"{ask_id}:{number}")


def shown_question(question: dict) -> str:
    """A structured question as inbox_read.ask_user_question shows it to the user: its context (what the work
    is and what choosing does) first, then its impact (what users see after a production write), then the
    question, then the issue."""
    before = "".join(f"{question[key]} " for key in ("context", "impact") if question.get(key))
    issue = f"（{question['issue']}）" if question.get("issue") else ""
    return before + str(question.get("question") or "") + issue


def questions_of(ask: dict) -> list[str]:
    """Each structured question as inbox_read.ask_user_question shows it to the user."""
    return [shown_question(question) if isinstance(question, dict) else "" for question in ask.get("questions") or []]


def shared_questions(entries: Iterable[dict]) -> frozenset[str]:
    """Questions two or more asks show alike: quoting one cannot tell which ask it answers."""
    shown = Counter(question for item in entries if item.get("kind") == "ask"
                    for question in dict.fromkeys(questions_of(item)) if question)
    return frozenset(question for question, count in shown.items() if count > 1)


def names_id(text: str, ask_id: str) -> bool:
    """Whether `text` holds the id in full or one of its prefixes of ID_PREFIX or more characters."""
    found = re.finditer(rf"(?<![\w-]){re.escape(ask_id[:ID_PREFIX])}[\w-]*", text)
    return len(ask_id) >= ID_PREFIX and any(ask_id.startswith(match.group(0)) for match in found)


def proves(answer: Answer, ask: dict, number: int | None, shared: frozenset[str]) -> bool:
    """Whether the answer names the ask (number None) or its structured question `number` exactly."""
    ask_id = str(ask.get("id") or "")
    if answer.free_text:
        return False
    if answer.ask_id is not None:
        return matches_ask(answer, ask_id, number)
    if number is None:
        return bool(ask_id) and names_id(answer.text, ask_id)
    question = questions_of(ask)[number - 1]
    if not question or question in shared:
        return False
    return question in answer.answered if answer.answered else question in answer.text


def relates(answer: Answer, ask: dict) -> bool:
    if (answer.source.startswith("lead_decisions ") and answer.ask_id is not None
            and not matches_ask(answer, str(ask.get("id") or ""))):
        return False
    worktree = str(ask.get("worktree") or "")
    numbers = dict.fromkeys(PR_NUMBER.findall(str(ask.get("text") or "")))
    question = "\n".join(questions_of(ask)) or str(ask.get("text") or "")
    words = QUESTION_WORD.findall(question)
    if answer.free_text and any(word.casefold() in answer.text.casefold() for word in words):
        return True
    return ((len(worktree) >= NAME_MIN
             and re.search(rf"(?<![\w-]){re.escape(worktree)}(?![\w-])", answer.text) is not None)
            or any(re.search(rf"(?<![#\d])#{number}(?!\d)", answer.text) for number in numbers))


def after_ask(ask: dict, answers: Sequence[Answer]) -> list[Answer]:
    asked_at = scan_sessions.parse_time(ask.get("ts"))
    return [] if asked_at is None else sorted((answer for answer in answers if answer.at >= asked_at),
                                              key=attrgetter("at"))


def answers_to(ask: dict, answers: Sequence[Answer], questions: Iterable[int] | None = None,
               shared: frozenset[str] = frozenset()) -> list[Answer]:
    """The answers that prove the ask answered, earliest first; [] while one of `questions` (default: all of its
    structured questions) has none, or for an ask without a readable time. `shared` is shared_questions of the
    inbox."""
    later = after_ask(ask, answers)
    if not ask.get("questions"):
        return [answer for answer in later if proves(answer, ask, None, shared)]
    numbers = list(range(1, len(questions_of(ask)) + 1) if questions is None else questions)
    per_question = [[answer for answer in later if proves(answer, ask, number, shared)] for number in numbers]
    if not all(per_question):
        return []
    return sorted({id(answer): answer for found in per_question for answer in found}.values(),
                  key=attrgetter("at"))


def related_to(ask: dict, answers: Sequence[Answer]) -> list[Answer]:
    """Answers after the ask that name only its worktree or PR numbers, earliest first: candidates to check."""
    return [answer for answer in after_ask(ask, answers) if relates(answer, ask)]


def decisions(log: Path) -> Iterator[Answer]:
    yield from (Answer(at, f"lead_decisions {item.decision}", f"{item.decision}\n{item.answer}",
                      ask_id=key_ask_id(item.decision))
                for item in lead_decisions.latest(lead_decisions.records(log)).values()
                if not item.decision.startswith(NOT_ANSWERS)
                if (at := scan_sessions.parse_time(item.decided_at)) is not None)


def delivered(log: Path) -> Iterator[Answer]:
    for record in inbox_read.answer_entries(log):
        if record.get("how") in DELIVERED and (at := scan_sessions.parse_time(record.get("ts"))) is not None:
            yield Answer(at, record["how"], str(record.get("note") or ""), record["id"])


def asked_user(transcripts: Iterable[Path]) -> Iterator[Answer]:
    """AskUserQuestion answers with their questions, choices and notes, and ordinary user messages as candidates.
    Text stays one item per line: JSON would escape the quotes and line breaks a question holds."""
    for path in transcripts:
        with path.open("rb") as stream:
            # Skip assistant/tool traffic in the lead's large transcript before decoding it.
            for raw in (line for line in stream if b'"answers"' in line or b'"user"' in line):
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                result = entry.get("toolUseResult") if isinstance(entry, dict) else None
                if (isinstance(entry, dict) and not result and scan_sessions.is_real_user_message(entry)
                        and (at := scan_sessions.parse_time(entry.get("timestamp"))) is not None):
                    text = scan_sessions.user_text(entry)
                    assert text is not None
                    yield Answer(at, f"user {path.name}", text, free_text=True)
                if not (isinstance(result, dict) and isinstance(result.get("answers"), dict)
                        and (at := scan_sessions.parse_time(entry.get("timestamp"))) is not None):
                    continue
                asked = [question for question in result.get("questions") or [] if isinstance(question, dict)]
                notes = [note.get("notes") for note in (result.get("annotations") or {}).values()
                         if isinstance(note, dict)] if isinstance(result.get("annotations"), dict) else []
                lines = [*(question.get("question") for question in asked),
                         *(f"{option.get('label')}: {option.get('description')}" for question in asked
                           for option in question.get("options") or [] if isinstance(option, dict)),
                         *result["answers"].values(), *notes]
                yield Answer(at, f"AskUserQuestion {path.name}", "\n".join(str(line) for line in lines if line),
                             answered=tuple(str(question) for question in result["answers"]),
                             selections=tuple((str(question), str(value)) for question, value in result["answers"].items()))


def rejected_questions(transcripts: Iterable[Path], since: datetime | None) -> list[dict]:
    """AskUserQuestion calls closed without an answer (Claude Code records the tool use rejected) at or after
    `since`, closed earliest first, each with its id, questions, and asked and closed times. Its tool_result
    takes a question out of the pending ones as an answer does."""
    closed = []
    for path in transcripts:
        asked: dict[object, dict] = {}
        with path.open("rb") as stream:
            for raw in (line for line in stream if b"AskUserQuestion" in line or REJECTED.encode() in line):
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                content = scan_sessions.message_of(entry).get("content") if isinstance(entry, dict) else None
                for block in content if isinstance(content, list) else []:
                    if not isinstance(block, dict):
                        continue
                    if (entry.get("type") == "assistant" and block.get("type") == "tool_use"
                            and block.get("name") == "AskUserQuestion"):
                        asked[block.get("id")] = {"id": block.get("id"), "asked_at": entry.get("timestamp"),
                                                  "questions": (block.get("input") or {}).get("questions", [])}
                    elif (entry.get("type") == "user" and entry.get("toolUseResult") == REJECTED
                          and block.get("type") == "tool_result"
                          and (question := asked.pop(block.get("tool_use_id"), None)) is not None
                          and (at := scan_sessions.parse_time(entry.get("timestamp"))) is not None
                          and (since is None or at >= since)):
                        closed.append((at, {**question, "closed_at": entry.get("timestamp")}))
    return [item for _, item in sorted(closed, key=itemgetter(0))]


def answered_questions(transcripts: Iterable[Path], since: datetime | None) -> list[dict]:
    """AskUserQuestion calls answered at or after `since`, answered earliest first, each with its id, asked and
    answered times, the choice per question, and the notes the user added to a question."""
    found = []
    for path in transcripts:
        asked: dict[object, str | None] = {}
        with path.open("rb") as stream:
            for raw in (line for line in stream if b"AskUserQuestion" in line or b'"answers"' in line):
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                content = scan_sessions.message_of(entry).get("content") if isinstance(entry, dict) else None
                result = entry.get("toolUseResult") if isinstance(entry, dict) else None
                for block in content if isinstance(content, list) else []:
                    if not isinstance(block, dict):
                        continue
                    if (entry.get("type") == "assistant" and block.get("type") == "tool_use"
                            and block.get("name") == "AskUserQuestion"):
                        asked[block.get("id")] = entry.get("timestamp")
                    elif (block.get("type") == "tool_result" and isinstance(result, dict)
                          and isinstance(result.get("answers"), dict)
                          and (at := scan_sessions.parse_time(entry.get("timestamp"))) is not None
                          and (since is None or at >= since)):
                        notes = result.get("annotations") if isinstance(result.get("annotations"), dict) else {}
                        found.append((at, {"id": block.get("tool_use_id"), "asked_at": asked.get(block.get("tool_use_id")),
                                           "answered_at": entry.get("timestamp"), "answers": result["answers"],
                                           "notes": {question: note["notes"] for question, note in notes.items()
                                                     if isinstance(note, dict) and note.get("notes")}}))
    return [item for _, item in sorted(found, key=itemgetter(0))]


def transcripts_of(projects: Path, worktrees: Iterable[Path]) -> Iterator[Path]:
    for worktree in dict.fromkeys(worktrees):
        yield from sorted(scan_sessions.find_claude_dir(projects, str(worktree)).glob("*.jsonl"))


@dataclass(frozen=True)
class InputAnswer:
    key: str
    at: str
    answer: str
    workspace: Path
    session: str


def input_reference(identifier: str, wording: str, entries: list[dict]) -> tuple[str, frozenset[int]] | None:
    refs = CODEX_ASK_REF.findall(wording)
    if len(refs) > 1:
        return None
    declared = ask_state.reference(refs[0], entries) if refs else None
    named = ask_state.reference(identifier, entries) if len(identifier.partition(":")[0]) >= ID_PREFIX else None
    if refs and (not declared or named and named != declared):
        return None
    return declared or named


def input_providers(roles: dict[str, triage_roles.Role], claims: dict[str, inbox_read.Claim], orca: str,
                    ) -> set[tuple[Path, triage_providers.Provider]]:
    sources = set()
    for name, role in roles.items():
        workspace = str(role.workspace)
        if not any(ask_state.same_workspace(claim.by, workspace) for claim in claims.values()):
            continue
        agent_id = role.agent_id
        if agent_id is None:
            try:
                if name == "lead":
                    agent_id = triage_providers.lead_source(orca, workspace, None)[0].agent_id
                else:
                    agent_id = hourly_runtime.triage_automation(orca, workspace).get("agentId")
            except (OSError, subprocess.SubprocessError, ValueError, LookupError):
                continue
        if agent_id and (provider := triage_providers.adapter(agent_id)).input_history:
            sources.add((role.workspace, provider))
    return sources


def provider_answers(entries: list[dict], claims: dict[str, inbox_read.Claim],
                     recorded: dict[str, dict], *,
                     sources: set[tuple[Path, triage_providers.Provider]] | None = None) -> Iterator[InputAnswer]:
    withdrawn = inbox_read.withdrawal_times(entries)
    pending = {ask.report["id"]: ask for ask in inbox_read.open_asks(entries, frozenset(recorded) | set(withdrawn))}
    if sources is None:
        sources = input_providers(triage_roles.load_roles(), claims, os.environ.get("ORCA_CLI_COMMAND", "orca"))
    for workspace, provider in sources:
        if (read := provider.input_history) is None:
            continue
        for path in triage_providers.transcript_paths(provider, workspace, Path.home()):
            for call in read(path).calls.values():
                for question in call.questions:
                    if not question.answered_at:
                        continue
                    ref = input_reference(question.id, question.wording, entries)
                    if ref is None or not (ask := pending.get(ref[0])) or inbox_read.is_handoff(ask.report):
                        continue
                    numbers = ref[1]
                    if inbox_read.questions_of(ask.report):
                        if len(numbers) != 1 or not numbers.issubset(ask.open_questions):
                            continue
                        key = f"{ref[0]}:{next(iter(numbers))}"
                    elif numbers:
                        continue
                    else:
                        key = ref[0]
                    claim = claims.get(key) or claims.get(ref[0])
                    if (claim is None or not ask_state.same_workspace(claim.by, str(workspace))
                            or not (issued := scan_sessions.parse_time(claim.at))
                            or not (asked := scan_sessions.parse_time(call.at)) or ask.at is None
                            or not (confirmed := scan_sessions.parse_time(question.answered_at))
                            or not ask.at <= issued <= asked <= confirmed):
                        continue
                    yield InputAnswer(key, question.answered_at, question.answer, workspace, provider.session_id(path))


def reconcile_provider_answers(inbox: Path, log: Path, orca: str) -> None:
    if not (roles := triage_roles.load_roles()):
        return
    claims_path = inbox_read.claims_path()
    sources = input_providers(roles, inbox_read.read_claims(claims_path), orca)
    if not sources:
        return
    with retro.locked(claims_path.with_name(claims_path.name + ".lock")):
        entries = inbox_read.inbox_entries(inbox)
        claims = inbox_read.read_claims(claims_path)
        recorded = inbox_read.answer_records(log)
        proofs: dict[str, list[InputAnswer]] = {}
        for proof in provider_answers(entries, claims, recorded, sources=sources):
            proofs.setdefault(proof.key, []).append(proof)
        for key, candidates in proofs.items():
            if len({proof.answer for proof in candidates}) != 1:
                continue
            proof = min(candidates, key=lambda item: datetime.fromisoformat(item.at))
            current = inbox_read.answer_records(log)
            if key in current or key.partition(":")[0] in current:
                continue
            inbox_read.record_answers(log, [key], inbox_read.PROVIDER_ANSWER, proof.answer, at=proof.at,
                                      sender={"worktree": str(proof.workspace), "session": proof.session})


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--decisions-file", type=Path, default=lead_decisions.DEFAULT_LOG,
                        help="the lead's recorded answers (default: %(default)s)")
    parser.add_argument("--asked-in", type=Path, action="append", default=[], metavar="WORKTREE",
                        help="a worktree whose Claude transcripts hold user answers, such as the lead's "
                             "or the triage workspace; repeat per worktree. The current directory is always read")
    parser.add_argument("--claude-projects", type=Path,
                        default=Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude") / "projects",
                        help="Claude Code transcript root (default: $CLAUDE_CONFIG_DIR/projects, else %(default)s)")


def asking_worktrees(args: argparse.Namespace) -> list[Path]:
    """The worktrees whose transcripts hold the user's answers: the current directory and each --asked-in."""
    return list(dict.fromkeys([Path.cwd(), *(path.expanduser().absolute() for path in args.asked_in)]))


def from_arguments(args: argparse.Namespace, answers_log: Path) -> list[Answer]:
    import inbox_read

    available = inbox_read.answer_records(answers_log)
    deliveries = inbox_read.delivered_records(answers_log)
    inbox_answers = [Answer(at, item["how"], str(item.get("note") or ""), key)
                     for key, item in available.items()
                     if item.get("how") in inbox_read.HOURLY_ANSWERS
                     if (at := scan_sessions.parse_time(item.get("ts"))) is not None]
    delivery_proof = [Answer(at, item["how"], str((available.get(key) or item).get("note") or ""), key)
                      for key, item in deliveries.items()
                      if (at := scan_sessions.parse_time(item.get("ts"))) is not None]
    return [*decisions(args.decisions_file.expanduser()), *inbox_answers, *delivery_proof,
            *asked_user(transcripts_of(args.claude_projects.expanduser(), asking_worktrees(args)))]
