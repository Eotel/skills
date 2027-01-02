#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""Close idle previous scheduled triage tabs; keep the shared workspace.

Requires Orca run, terminal, agent, question, transcript, and rendered-screen evidence.
"""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any

import hourly_runtime
import hourly_state
import inbox_read
from commitment_store import read_document
import orca_agent_status
import scan_sessions
import triage_providers

SPINNERS = set("◐◑◒◓⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏✶✻✽✢·")
# Claude Code's selectors say "Enter to select"; Codex's pickers (model switch, /model) say "enter select · esc back".
BUSY = ("esc to interrupt", "Working (", "Enter to select", "Enter to confirm", "Esc to cancel",
        "enter select", "esc back")
QUESTION = re.compile(r"[?？]|ください|お願いします|ご判断|ご回答|選んで|教えて|"
                      r"(?:です|ます|でしょう|よろしい|します)か|"
                      r"\b(?:please|let me know|should I|would you)\b", re.IGNORECASE)
DECISION_PENDING = re.compile(r"決めていただく必要|(?:判断|承認|回答)が必要|要判断|要承認")
BOARD_NOTICE = re.compile(
    r"新しい質問は登録していません[。．.]\s*"
    r"(?:(?:既存の|回答待ちの|未回答の)?(?:質問|伺い)(?:は|については)\s*)?"
    r"(?:\[ボード\]\(https?://[^\s)]+\)|ボード)(?:で|を)\s*(?:ご?確認ください|確認してください)[。．.]?"
)
ENDED_RUNS = frozenset(("completed", "dispatch_failed"))


@dataclass(frozen=True)
class PaneSession:
    session_id: str
    transcript: Path | None
    agent: dict[str, Any]
    provider: str | None = None

    def verified(self) -> triage_providers.Session | None:
        if not self.transcript:
            return None
        return triage_providers.pane_session({
            "providerSession": {"id": self.session_id, "transcriptPath": str(self.transcript), "provider": self.provider},
            "payload": self.agent,
        })


def saved_sessions(path: Path, workspace: str) -> dict[str, PaneSession]:
    """The provider conversation each pane last reported through Orca's agent hooks."""
    sessions = {}
    for pane, entry in orca_agent_status.pane_entries(path).items():
        if hourly_runtime.workspace_path(entry.get("worktreeId")) != os.path.realpath(workspace):
            continue
        provider = entry.get("providerSession") or {}
        identifier = provider.get("id")
        if not identifier and (verified := triage_providers.pane_session(entry)):
            identifier = verified.id
        sessions[pane] = PaneSession(identifier or "",
                                     Path(provider["transcriptPath"]) if provider.get("transcriptPath") else None,
                                     entry.get("payload") or {}, provider.get("provider"))
    return sessions


def shared_conversation(pane: str, sessions: dict[str, PaneSession], live: frozenset[str]) -> bool:
    saved = sessions[pane]
    return any(key != pane and key in live and
               (saved.session_id and saved.session_id == other.session_id
                or saved.transcript and other.transcript and saved.transcript.resolve() == other.transcript.resolve())
               for key, other in sessions.items())


def tab_label(term: dict[str, Any], runs: list[dict[str, Any]]) -> str:
    """Keep the local scheduled/start times beside every per-tab decision."""
    timings = "; ".join(
        f"run {run.get('status') or '-'}, "
        f"scheduled={hourly_runtime.local_minute(run.get('scheduledFor'))}, "
        f"started={hourly_runtime.local_minute(run.get('startedAt'))}" for run in runs)
    return f"{term.get('handle') or hourly_runtime.pane_key(term)} ({timings or 'run -, scheduled=-, started=-'})"


LIMIT_HEAD = 80


def all_done(agents: list[dict[str, Any]]) -> bool:
    return bool(agents) and all(agent.get("state") == "done" and (agent.get("mainAgent") or {}).get("state") == "done"
                                and not agent.get("interrupted")
                                for agent in agents)


def pane_done(agents: list[dict], pane: str) -> bool:
    return any(agent.get("paneKey") == pane for agent in agents) and all_done([
        agent for agent in agents if pane in (agent.get("paneKey"), agent.get("parentPaneKey"))])


def still_done(orca: str, workspace: str, pane: str, detached_status: Path | None = None) -> bool:
    owners = [agent for w in worktree_page(orca)["worktrees"]
              if os.path.realpath(w["path"]) == os.path.realpath(workspace)
              for agent in w.get("agents") or [] if pane in (agent.get("paneKey"), agent.get("parentPaneKey"))]
    if not owners and detached_status:
        saved = saved_sessions(detached_status, workspace).get(pane)
        return bool(saved and all_done([saved.agent]))
    return pane_done(owners, pane)


def scheduled_tabs(workspace: str, terminals: list[dict], agents: list[dict], runs: list[dict],
                   screens: scan_sessions.Screens, now: datetime) -> dict[str, str]:
    """Identify finished non-hourly automation tabs by their own conversation, even after a pane was restored."""
    status = Path(os.environ.get("TRIAGE_AGENT_STATUS_FILE") or orca_agent_status.DEFAULT_PATH).expanduser()
    sessions = saved_sessions(status, workspace)
    live = hourly_runtime.live_panes([term for term in terminals if not term.get("_environment")])
    found = {}
    for term in terminals:
        handle, pane = term.get("handle"), hourly_runtime.pane_key(term)
        session = sessions[pane].verified() if pane in sessions else None
        if (not handle or term.get("_environment") or not term.get("connected") or not session
                or hourly_runtime.workspace_path(term.get("worktreeId")) != workspace
                or term.get("agentIdentity") != session.provider.agent_id or not pane_done(agents, pane)
                or handle == os.environ.get("ORCA_TERMINAL_HANDLE") or pane == os.environ.get("ORCA_PANE_KEY")):
            continue
        matches = [run for run in runs if (run.get("usage") or {}).get("providerSessionId") == session.id
                   and hourly_runtime.workspace_path(run.get("workspaceId")) == workspace]
        if len(matches) != 1 or matches[0].get("trigger") != "scheduled" or matches[0].get("status") != "completed":
            continue
        recorded = matches[0].get("terminalPaneKey")
        if recorded and recorded != pane:
            continue
        if not recorded and shared_conversation(pane, sessions, live):
            continue
        screen = scan_sessions.rendered(screens.get((None, handle)))
        if (not screen or scan_sessions.composer_empty(screen, session.provider.agent_id) is not True
                or scan_sessions.has_draft(screen)
                or session.provider.session_id(session.path) != session.id
                or hourly_runtime.is_hourly_prompt(session.provider.first_prompt(session.path)[0])
                or close_blockers(term, session.path, screen, 5, now, session.provider)):
            continue
        found[handle] = pane
    return found


def prior_tabs(runs: list[dict[str, Any]], terminals: list[dict[str, Any]], agents: list[dict[str, Any]],
               workspace: str, current_pane: str | None,
               sessions: dict[str, PaneSession] | None = None,
               ) -> Iterator[tuple[dict[str, Any] | None, dict[str, Any]]]:
    """Only completed scheduled runs with an idle, owned terminal can be closed. A connected tab with a handle that
    no run record names comes with None while its agents are done: it closes only on a usage-limit screen."""
    sessions = sessions or {}
    recorded = [session.transcript for session in sessions.values() if session.transcript]
    live = hourly_runtime.live_panes(terminals)
    runs = [dict(run) for run in runs]
    without_pane = [run for run in runs if not run.get("terminalPaneKey")]
    by_pane = {}
    for term in terminals:
        if hourly_runtime.workspace_path(term.get("worktreeId")) != os.path.realpath(workspace):
            continue
        pane = hourly_runtime.pane_key(term)
        matches = [run for run in runs if run.get("terminalPaneKey") == pane]
        saved = sessions.get(pane)
        if not matches and term.get("connected") and saved and saved.transcript:
            if shared_conversation(pane, sessions, live):
                print(f"keep: {tab_label(term, [])}: multiple connected tabs share this conversation")
                continue
            candidates = [run for run in without_pane if run.get("status") in ENDED_RUNS]
            if not term.get("orphaned"):
                candidates = [run for run in candidates if saved.session_id
                              and (run.get("usage") or {}).get("providerSessionId") == saved.session_id]
            matches = [run for run in candidates if (transcript := transcript_for(run, Path.home(), recorded))
                       and transcript.resolve() == saved.transcript.resolve()]
        by_pane[pane] = term, matches
    for pane, (_, matches) in by_pane.items():
        if len(matches) == 1:
            matches[0]["terminalPaneKey"] = pane
    latest = hourly_runtime.latest_pane(runs, live)
    for pane, (term, matches) in by_pane.items():
        if (pane in (current_pane, os.environ.get("ORCA_PANE_KEY"))
                or term.get("handle") and term["handle"] == os.environ.get("ORCA_TERMINAL_HANDLE")):
            continue
        saved = sessions.get(pane)
        label = tab_label(term, matches)
        if pane == latest:
            if any(run is candidate for run in matches for candidate in without_pane):
                print(f"keep: {label}: latest scheduled run")
            continue
        owned_agents = [agent for agent in agents
                        if agent.get("paneKey") == pane or agent.get("parentPaneKey") == pane]
        if not owned_agents and term.get("orphaned") and saved and saved.agent:
            owned_agents = [saved.agent]
        if not matches:
            if term.get("handle") and term.get("connected") and all_done(owned_agents):
                yield None, term
            else:
                print(f"keep: {label}: run の記録に無い")
            continue
        if len(matches) != 1:
            print(f"keep: {label}: no unique scheduled run and transcript")
            continue
        run = matches[0]
        problems = []
        if run.get("status") not in ENDED_RUNS:
            problems.append("scheduled run is not completed")
        if not term.get("handle") or not term.get("connected"):
            problems.append("terminal is not connected or has no handle")
        if not all_done(owned_agents) or not term.get("orphaned") and not pane_done(owned_agents, pane):
            problems.append("agent or background work is active or unknown")
        if problems:
            print(f"keep: {label}: " + "; ".join(problems))
            continue
        yield {**run, "terminalPaneKey": pane}, term


def transcript_for(run: dict[str, Any], home: Path, recorded: Iterable[Path] = ()) -> Path | None:
    session = triage_providers.scheduled_session(run, home, recorded=tuple(recorded))
    return session.path if session else None


def newest_activity(transcript: Path) -> datetime | None:
    newest = None
    with transcript.open(encoding="utf-8", errors="replace") as stream:
        for raw in deque(stream, maxlen=400):
            try:
                entry = json.loads(raw)
                if entry.get("type") not in ("user", "assistant", "response_item", "event_msg"):
                    continue
                stamp = entry.get("timestamp")
                when = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else None
                if when and (newest is None or when > newest):
                    newest = when
            except (ValueError, TypeError, AttributeError):
                continue
    return newest


def latest_exchange(transcript: Path, provider: triage_providers.Provider | None = None,
                    ) -> tuple[str | None, bool, str | None, bool]:
    if provider and provider.input_history:
        history = provider.input_history(transcript)
        final = next((event for event in reversed(history.events) if event["kind"] in ("assistant", "user")), {})
        pending = any(not question.answered_at for call in history.calls.values() for question in call.questions)
        if final.get("kind") == "assistant":
            return final["text"], pending, final["at"], bool(history.calls)
        return None, pending, None, bool(history.calls)
    final_text = None
    final_at = None
    pending_tools = set()
    used_selector = False
    with transcript.open(encoding="utf-8", errors="replace") as stream:
        for raw in stream:
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            message = entry.get("message") or {}
            content = message.get("content") if isinstance(message, dict) else None
            blocks = content if isinstance(content, list) else []
            if entry.get("type") == "user" and not entry.get("isMeta") and not entry.get("isCompactSummary"):
                spoken = content if isinstance(content, str) else " ".join(
                    block.get("text", "") for block in blocks if isinstance(block, dict)
                    and block.get("type") == "text")
                if spoken.strip() and not spoken.lstrip().startswith("<"):
                    final_text, pending_tools, final_at = None, set(), None
                    used_selector = False
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if entry.get("type") == "assistant":
                    if block.get("type") == "text" and block.get("text", "").strip():
                        final_text = block["text"]
                        final_at = entry.get("timestamp")
                    elif block.get("type") == "tool_use" and block.get("name") == "AskUserQuestion":
                        pending_tools.add(block.get("id"))
                        used_selector = True
                elif block.get("type") == "tool_result":
                    pending_tools.discard(block.get("tool_use_id"))
    return final_text, bool(pending_tools), final_at, used_selector


def requests(text: str) -> list[str]:
    """Lines of a final message that ask the user something, for the current run to carry over."""
    return [line.strip() for line in text.splitlines() if QUESTION.search(line)]


def close_blockers(term: dict, transcript: Path, screen: dict, min_idle_minutes: float, now: datetime,
                   provider: triage_providers.Provider | None = None) -> list[str]:
    problems = []
    newest = newest_activity(transcript)
    if newest is None or (now - newest).total_seconds() < min_idle_minutes * 60:
        problems.append("recent or unknown transcript activity")
    final_text, asking, _, _ = latest_exchange(transcript, provider)
    if asking or not final_text:
        problems.append("unanswered conversation question")
    return problems + screen_blockers(term, screen)


def limit_notices(lines: list[str]) -> list[int]:
    """The indexes of the stripped lines a usage-limit notice ends on. Claude Code prints it as a result line (⎿),
    which a narrow pane wraps onto the next line mid-word or at a space; a reply (⏺) naming a limit is not one."""
    def notice(text: str) -> bool:
        return text.startswith("⎿") and bool(scan_sessions.USAGE_LIMIT.search(text[:LIMIT_HEAD]))

    return [index for index, line in enumerate(lines)
            if notice(line) or index and not notice(lines[index - 1])
            and any(notice(lines[index - 1] + glue + line) for glue in ("", " "))]


def ended_on_usage_limit(screen: dict) -> bool:
    """Whether the screen's last turn ended on a usage-limit notice: its turn-end line follows the notice with no
    reply or tool call (⏺) between."""
    lines = [line.strip() for line in scan_sessions.screen_lines(screen)]
    notices = limit_notices(lines)
    after = lines[notices[-1] + 1:] if notices else []
    return (bool(notices) and not any(line.startswith("⏺ ") for line in after)
            and any(scan_sessions.CLAUDE_TURN_END.match(line) for line in after))


def screen_blockers(term: dict, screen: dict) -> list[str]:
    problems = []
    if (term.get("title") or "")[:1] in SPINNERS:
        problems.append("title is spinning")
    if screen.get("source") != "screen":
        problems.append("rendered screen unavailable")
    if scan_sessions.has_draft(screen):
        problems.append(f"unsent draft: draft_text={scan_sessions.draft_excerpt(screen)!r}, "
                        f"composer_empty={scan_sessions.composer_empty(screen)}")
    lines = scan_sessions.screen_lines(screen)
    visible = "\n".join(lines[-15:])
    if any(marker in visible for marker in BUSY):
        problems.append("screen shows active input or work")
    prompt = next((line.strip() for line in reversed(lines[-10:]) if line.lstrip().startswith(("❯", "›"))), "")
    empty = scan_sessions.composer_empty(screen, "codex") if prompt.startswith("›") else prompt == "❯"
    if empty is not True or scan_sessions.composer_empty(screen) is False:
        problems.append("empty composer is not visible")
    return problems


def no_pending_questions(state_file: Path, pane: str) -> bool:
    document = read_document(state_file)
    if document is None:
        return True
    data = json.loads(document)
    questions = data["questions"]
    return isinstance(questions, dict) and all(
        isinstance(question, dict) and
        (question.get("answer") is not None or question.get("withdrawn_at") or
         question.get("owner_pane") not in (None, pane))
        for question in questions.values())


def protected_tab(row: dict, known_tabs: set[tuple[str | None, str]], handle: str) -> bool:
    if (None, handle) in scan_sessions.active_holds(datetime.now(timezone.utc)):
        return True
    inbox, _ = inbox_read.paths()
    try:
        entries = inbox_read.inbox_entries(inbox)
    except FileNotFoundError:
        return False
    answered = inbox_read.answered_ids(inbox_read.answers_path()) | frozenset(inbox_read.withdrawal_times(entries))
    return any(scan_sessions.ask_targets(ask.report, row, {handle}, known_tabs)
               for ask in inbox_read.open_asks(entries, answered))


def worktree_page(orca: str) -> dict:
    try:
        return hourly_runtime.worktree_page(orca)
    except (OSError, ValueError, subprocess.SubprocessError):
        time.sleep(2)
        return hourly_runtime.worktree_page(orca)


def settled_selector(state_file: Path, pane: str, transcript: Path, screen: dict) -> bool:
    """Only dismiss a visible AskUserQuestion with a complete, settled record of its batch."""
    import hourly_state

    prompt = scan_sessions.question_prompt(screen, pane)
    if screen.get("source") != "screen" or not prompt or scan_sessions.permission_prompt(screen, pane):
        return False
    document = read_document(state_file)
    if document is None:
        return False
    records = [item for item in json.loads(document)["questions"].values()
               if item.get("owner_pane") == pane and item.get("session") in (None, transcript.stem)]
    pending = [(asked, taken, left) for asked, taken, left in hourly_state.paired_calls(records, transcript)
               if not asked[0].result_received]
    return bool(pending) and all(
        not left and len(taken) == len(asked)
        and all(item.get("answer") is not None or item.get("withdrawn_at") for item in taken)
        for asked, taken, left in pending) and any(
            question.question and question.question in prompt["question"]
            for asked, _, _ in pending for question in asked)


def dismiss_settled(args: argparse.Namespace, term: dict, pane: str) -> dict | None:
    """Dismiss once, send the settlement, then require the completed turn and a fresh idle screen."""
    handle = term["handle"]
    hourly_runtime.orca_result(args.orca, "terminal", "send", "--terminal", handle, "--text", "\x1b")
    read = hourly_runtime.orca_result(args.orca, "terminal", "read", "--terminal", handle, "--screen")
    screen = read.get("terminal") or read
    if (screen.get("source") != "screen" or scan_sessions.composer_empty(screen) is not True
            or scan_sessions.has_draft(screen)):
        return None
    sent = hourly_runtime.orca_result(args.orca, "terminal", "send", "--terminal", handle,
                                      "--text", "別のタブで答え済み", "--enter", "--wait-submit", "10")
    if "turn_started" not in (sent.get("prompt") or {}).get("stages", []):
        return None
    hourly_runtime.orca_result(args.orca, "terminal", "wait", "--terminal", handle,
                               "--for", "tui-idle", "--timeout-ms", "20000")
    page = worktree_page(args.orca)
    agents = [agent for row in page["worktrees"]
              if os.path.realpath(row["path"]) == os.path.realpath(args.workspace)
              for agent in row.get("agents") or []
              if agent.get("paneKey") == pane or agent.get("parentPaneKey") == pane]
    if not agents or any(agent.get("state") != "done" or (agent.get("mainAgent") or {}).get("state") != "done"
                         for agent in agents) or not no_pending_questions(args.state_file, pane):
        return None
    read = hourly_runtime.orca_result(args.orca, "terminal", "read", "--terminal", handle, "--screen")
    return read.get("terminal") or read


def close_unrecorded(args: argparse.Namespace, term: dict, protected: Callable[[str], bool]) -> None:
    """Close a tab no run record names once its screen shows a turn the usage limit ended, an empty composer, and
    no output for --min-idle-minutes: a run the limit stopped at once leaves no record to match."""
    label = tab_label(term, [])
    quiet = term.get("lastOutputAt")
    if (not isinstance(quiet, (int, float)) or time.time() - quiet / 1000 < args.min_idle_minutes * 60
            or not no_pending_questions(args.state_file, hourly_runtime.pane_key(term))):
        print(f"keep: {label}: run の記録に無い")
        return
    read = hourly_runtime.orca_result(args.orca, "terminal", "read", "--terminal", term["handle"], "--screen")
    screen = read.get("terminal") or read
    if (not ended_on_usage_limit(screen) or screen_blockers(term, screen) or protected(term["handle"])
            or not still_done(args.orca, args.workspace, hourly_runtime.pane_key(term),
                              args.agent_status_file if term.get("orphaned") else None)):
        print(f"keep: {label}: run の記録に無い")
        return
    hourly_runtime.orca_result(args.orca, "terminal", "close", "--terminal", term["handle"])
    print(f"closed: {label}: run の記録に無いが、利用上限の通知で turn が終わり composer が空")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", default=hourly_runtime.workspace_path(
        os.environ.get("ORCA_WORKTREE_ID") or os.environ.get("ORCA_WORKTREE_PATH")))
    parser.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"))
    parser.add_argument("--state-file", type=Path, default=Path.home() /
                        ".cache/orca-session-triage/hourly-state.json")
    parser.add_argument("--min-idle-minutes", type=int, default=5)
    parser.add_argument("--agent-status-file", type=Path, default=orca_agent_status.DEFAULT_PATH,
                        help="Orca's saved pane and provider-session records, last-status.db "
                             "(default: %(default)s); a missing or unreadable file stops the cleanup")
    args = parser.parse_args(argv)
    if not args.workspace:
        parser.error("--workspace or ORCA_WORKTREE_ID is required")
    try:
        history = hourly_runtime.scheduled_runs(args.orca, args.workspace, include_manual=True)
        runs = [run for run in history if run.get("trigger", "scheduled") == "scheduled"]
        terminals = hourly_runtime.terminal_list(args.orca)
        page = worktree_page(args.orca)
        worktrees, terminals = scan_sessions.one_per_path(page["worktrees"], terminals)
        row = next((row for row in worktrees
                    if os.path.realpath(row["path"]) == os.path.realpath(args.workspace)), None)
        if row is None:
            print("keep: workspace is missing")
            return 0
        known_tabs = {(None, term["handle"]) for term in terminals if term.get("connected") and term.get("handle")}
        local_row = {"path": row["path"], "repo": row.get("repo"), "other_repos": row.get("_other_repos", []),
                     "host_id": row.get("hostId"), "environment": None}

        def protected(handle: str) -> bool:
            return protected_tab(local_row, known_tabs, handle)

        sessions = saved_sessions(args.agent_status_file, args.workspace)
        recorded = [session.transcript for session in sessions.values() if session.transcript]
        schedule = triage_providers.RunSchedule(history)
        for run, term in prior_tabs(runs, terminals, row.get("agents") or [], args.workspace, None,
                                    sessions):
            tab = hourly_runtime.pane_key(term)
            saved = sessions.get(tab)
            if tab in schedule.manual_panes or (saved and saved.session_id in schedule.manual_ids):
                print(f"keep: {term.get('handle')} belongs to a manual run")
                continue
            if run is None:
                close_unrecorded(args, term, protected)
                continue
            label = tab_label(term, [run])
            if not no_pending_questions(args.state_file, run["terminalPaneKey"]):
                print(f"keep: {label} may have an unanswered question")
                continue
            saved = sessions.get(run["terminalPaneKey"])
            pane = saved.verified() if saved else None
            session = triage_providers.scheduled_session(
                run, Path.home(), pane, tuple(recorded), until=schedule.until(run) if pane else None,
                schedule=schedule)
            if pane and session and pane.path.resolve() != session.path.resolve():
                print(f"keep: {label} transcript differs from the current pane")
                continue
            if session is None:
                print(f"keep: {label} has no unique transcript")
                continue
            transcript, provider = session.path, session.provider
            read = hourly_runtime.orca_result(args.orca, "terminal", "read", "--terminal",
                                              term["handle"], "--screen")
            screen = read.get("terminal") or read
            problems = close_blockers(term, transcript, screen, args.min_idle_minutes,
                                      datetime.now(timezone.utc), provider)
            selector_blockers = {"unanswered conversation question", "screen shows active input or work",
                                 "empty composer is not visible"}
            if (not provider.input_history and problems and not (set(problems) - selector_blockers)
                    and settled_selector(args.state_file, run["terminalPaneKey"], transcript, screen)
                    and not protected(term["handle"])):
                screen = dismiss_settled(args, term, run["terminalPaneKey"])
                if screen is None:
                    print(f"keep: {label}: settlement sent or selector dismissed; idle turn not confirmed")
                    continue
                problems = close_blockers(term, transcript, screen, 0, datetime.now(timezone.utc), provider)
            if problems:
                print(f"keep: {label}: " + "; ".join(problems)
                      + f" | draft_text={scan_sessions.draft_excerpt(screen)!r}, "
                        f"composer_empty={scan_sessions.composer_empty(screen)}")
                continue
            final_text, _, final_at, used_selector = latest_exchange(transcript, provider)
            when = scan_sessions.parse_time(final_at)
            old = " [前日以前]" if when and when.astimezone().date() < datetime.now().astimezone().date() else ""
            final = (final_text or "").strip()
            paragraphs = re.split(r"\n\s*\n", final)
            if BOARD_NOTICE.fullmatch(paragraphs[-1]):
                final = "\n\n".join(paragraphs[:-1])
            carried = requests(final)
            if not used_selector:
                ending = re.split(r"\n\s*\n", final.strip())[-1]
                if QUESTION.search(ending) or DECISION_PENDING.search(ending):
                    key = "carry:" + hashlib.sha256(f"{transcript}:{final_at}:{ending}".encode()).hexdigest()[:16]
                    with tempfile.TemporaryDirectory() as folder:
                        source = Path(folder) / "carry.txt"
                        source.write_text(ending, encoding="utf-8")
                        with redirect_stdout(io.StringIO()):
                            code = hourly_state.main(["--state-file", str(args.state_file), "presented", "--key", key,
                                                      "--text-file", str(source), "--since",
                                                      (when or datetime.now(timezone.utc)).isoformat(),
                                                      "--owner", args.workspace])
                    if code:
                        print(f"keep: {label}: presented {key} を記録できません")
                        continue
                    carried = [line for line in carried if line not in ending.splitlines()]
                    carried.append(" ".join(ending.splitlines()))
            for line in carried:
                print(f"carry: {term['handle']}: {final_at or '日時不明'}{old}: {line}")
            if (protected(term["handle"])
                    or not no_pending_questions(args.state_file, run["terminalPaneKey"])):
                print(f"keep: {label}: 未回答の質問または保留中のタブ")
                continue
            if not still_done(args.orca, args.workspace, run["terminalPaneKey"],
                              args.agent_status_file if term.get("orphaned") else None):
                print(f"keep: {label}: agent or background work is active or unknown")
                continue
            hourly_runtime.orca_result(args.orca, "terminal", "close", "--terminal", term["handle"])
            print(f"closed: {label}: idle transcript and empty composer")
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as error:
        detail = error.stderr if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
        print(f"keep: could not verify previous tabs: {detail.strip()}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
