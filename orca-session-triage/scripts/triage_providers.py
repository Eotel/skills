"""Provider-specific history and startup options for triage roles."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import time
from typing import Any

import codex_inputs
import orca_agent_status
import scan_sessions
from hourly_runtime import worktree_page
import triage_roles


@dataclass(frozen=True)
class Provider:
    agent_id: str
    paths: Callable[[Path, Path, float | None], Iterator[Path]]
    id_paths: Callable[[str, Path], Iterator[Path]]
    session_id: Callable[[Path], str]
    model_args: Callable[[str], tuple[str, ...]]
    first_prompt: Callable[[Path], tuple[str, str | None]]
    input_history: Callable[[Path], codex_inputs.History] | None = None
    format_question: Callable[[str, dict], dict] | None = None
    slash_command: bool = False


def recent_transcripts(paths: Iterable[Path], since: float | None) -> Iterator[Path]:
    if since is None:
        yield from paths
        return
    for path in paths:
        try:
            if path.stat().st_mtime >= since:
                yield path
        except FileNotFoundError:
            continue


def claude_paths(workspace: Path, home: Path, since: float | None) -> Iterator[Path]:
    for root in scan_sessions.CLAUDE_PROJECT_DIRS:
        for projects in home.glob(root):
            paths = scan_sessions.find_claude_dir(projects, str(workspace)).glob("*.jsonl")
            yield from recent_transcripts(paths, since)


def claude_id(path: Path) -> str:
    return path.stem


def claude_id_paths(identifier: str, home: Path) -> Iterator[Path]:
    for root in scan_sessions.CLAUDE_PROJECT_DIRS:
        for projects in home.glob(root):
            yield from projects.glob(f"*/{identifier}.jsonl")


def claude_prompt(path: Path) -> tuple[str, str | None]:
    for entry in scan_sessions.iter_jsonl(path):
        if entry.get("type") == "user" and not entry.get("isMeta") and (text := scan_sessions.user_text(entry)):
            if ("<command-name>/orca-session-triage</command-name>" in text
                    and "<command-args>hourly" in text):
                text = "/orca-session-triage hourly"
            return text, entry.get("timestamp")
    return "", None


def codex_meta(path: Path) -> dict:
    entry = next(scan_sessions.iter_jsonl(path), {})
    payload = entry.get("payload")
    return payload if entry.get("type") == "session_meta" and isinstance(payload, dict) else {}


def codex_roots(home: Path) -> Iterator[Path]:
    roots = [root.removeprefix("~/") for root in scan_sessions.DEFAULT_CODEX_SESSIONS]
    configured = os.environ.get("CODEX_HOME")
    sessions = [Path(configured).expanduser() / "sessions"] if configured else []
    sessions.extend(path for root in roots for path in home.glob(root))
    yield from dict.fromkeys(path.resolve() for path in sessions)


def codex_paths(workspace: Path, home: Path, since: float | None) -> Iterator[Path]:
    for directory in codex_roots(home):
        for path in recent_transcripts(directory.rglob("rollout-*.jsonl"), since):
            try:
                cwd = codex_meta(path).get("cwd")
            except (OSError, UnicodeError):
                continue
            if isinstance(cwd, str) and Path(cwd).resolve() == workspace:
                yield path


def codex_id(path: Path) -> str:
    return str(codex_meta(path).get("id") or "")


def codex_id_paths(identifier: str, home: Path) -> Iterator[Path]:
    for directory in codex_roots(home):
        yield from directory.rglob(f"rollout-*-{identifier}.jsonl")


def codex_prompt(path: Path) -> tuple[str, str | None]:
    for entry in scan_sessions.iter_jsonl(path):
        payload = entry.get("payload")
        if (entry.get("type") == "event_msg" and isinstance(payload, dict)
                and payload.get("type") == "user_message" and isinstance(text := payload.get("message"), str)):
            return text, entry.get("timestamp")
        if entry.get("type") == "response_item" and isinstance(payload, dict):
            if text := next(codex_inputs.native_user_input(payload), ""):
                return text, entry.get("timestamp")
    return "", None


def model_flag(model: str) -> tuple[str, ...]:
    return "--model", model


def codex_question(identifier: str, prompt: dict) -> dict:
    return {"title": f"{prompt['question']} [ask {identifier}]",
            "options": [f"{option['label']} — {option['description']}" for option in prompt["options"]]}


PROVIDERS = {provider.agent_id: provider for provider in (
    Provider("claude", claude_paths, claude_id_paths, claude_id, model_flag, claude_prompt, slash_command=True),
    Provider("codex", codex_paths, codex_id_paths, codex_id, model_flag, codex_prompt,
             codex_inputs.history, codex_question),
)}


def adapter(agent_id: str) -> Provider:
    try:
        return PROVIDERS[agent_id]
    except KeyError:
        raise ValueError(f"no triage adapter registered for Orca agent {agent_id!r}") from None


def lead_source(orca: str, workspace: str, agent_id: str | None) -> tuple[Provider, dict]:
    page = worktree_page(orca, timeout=scan_sessions.ORCA_TIMEOUT)
    row = next((row for row in page["worktrees"] if Path(row["path"]) == Path(workspace)), None)
    if row is None:
        raise LookupError(f"lead worktree is missing from Orca: {workspace}")
    agents = {agent.get("agentType") for agent in row.get("agents") or []
              if agent.get("agentType") in PROVIDERS and not agent.get("restoredUnconfirmed")}
    return adapter(agent_id or (next(iter(agents)) if len(agents) == 1 else "claude")), row


def provider_for_role(name: str, role: triage_roles.Role, orca: str) -> Provider | None:
    from hourly_runtime import triage_automation

    if role.agent_id:
        return adapter(role.agent_id)
    workspace = str(role.workspace)
    try:
        if name == "lead":
            return lead_source(orca, workspace, None)[0]
        agent_id = triage_automation(orca, workspace).get("agentId")
    except (OSError, subprocess.SubprocessError, ValueError, LookupError):
        return None
    return adapter(agent_id) if agent_id else None


@dataclass(frozen=True)
class Session:
    provider: Provider
    id: str
    path: Path


def pane_session(entry: dict[str, Any]) -> Session | None:
    identity = entry.get("providerSession") or {}
    payload = entry.get("payload") or {}
    agent_id = identity.get("provider") or payload.get("agentType")
    path = identity.get("transcriptPath")
    if not isinstance(path, str) or not (transcript := Path(path).expanduser()).is_file():
        return None
    if agent_id is None:
        agent_id = "codex" if transcript.name.startswith("rollout-") else "claude"
    if not (provider := PROVIDERS.get(agent_id)):
        return None
    try:
        actual = provider.session_id(transcript)
    except (OSError, UnicodeError):
        return None
    identifier = identity.get("id") or actual
    if not identifier or (provider.input_history and actual != identifier):
        return None
    return Session(provider, identifier, transcript)


def agent_sessions(workspace: Path, status_file: Path | None = None) -> dict[str, Session]:
    path = status_file or Path(os.environ.get("TRIAGE_AGENT_STATUS_FILE") or orca_agent_status.DEFAULT_PATH).expanduser()
    try:
        entries = orca_agent_status.pane_entries(path)
    except (OSError, orca_agent_status.AgentStatusError):
        return {}
    return {pane: session for pane, entry in entries.items()
            if (worktree := entry.get("worktreeId")) and Path(worktree.split("::", 1)[-1]).resolve() == workspace
            if (session := pane_session(entry))}


def transcript_paths(provider: Provider, workspace: Path, home: Path) -> list[Path]:
    saved = [session.path for session in agent_sessions(workspace).values() if session.provider == provider]
    return list({path.resolve(): path for path in [*saved, *provider.paths(workspace, home, None)]}.values())


def never_dispatched(run: dict[str, Any]) -> bool:
    return run.get("status") == "skipped_precheck" or (
        run.get("status") == "dispatch_failed" and not run.get("dispatchedAt")
        and not run.get("terminalPaneKey") and not (run.get("usage") or {}).get("providerSessionId")
    )


class RunSchedule:
    def __init__(self, runs: Iterable[dict[str, Any]], cached: Iterable[object] = ()) -> None:
        from hourly_runtime import workspace_path

        self.starts: dict[str, dict[float, bool]] = {}
        self.claimed = {session.id for session in cached if isinstance(session, Session)}
        self.manual_ids: set[str] = set()
        self.manual_panes: set[str] = set()
        saved: dict[str, dict[str, Session]] = {}
        for run in runs:
            if never_dispatched(run):
                continue
            identifier = (run.get("usage") or {}).get("providerSessionId")
            workspace = run.get("workspaceId", "")
            if isinstance(identifier, str) and identifier:
                self.claimed.add(identifier)
            if run.get("trigger", "scheduled") != "scheduled":
                if isinstance(identifier, str):
                    self.manual_ids.add(identifier)
                if pane := run.get("terminalPaneKey"):
                    self.manual_panes.add(pane)
                    if workspace not in saved and (path := workspace_path(workspace)):
                        saved[workspace] = agent_sessions(Path(path))
                    if session := saved.get(workspace, {}).get(pane):
                        self.manual_ids.add(session.id)
                        continue
                if isinstance(identifier, str) and identifier:
                    continue
            if isinstance(started := run.get("startedAt"), (int, float)):
                starts = self.starts.setdefault(workspace, {})
                starts[started] = starts.get(started, True) and bool(identifier)

    def until(self, run: dict[str, Any]) -> float | None:
        if not isinstance(started := run.get("startedAt"), (int, float)):
            return None
        starts = self.starts.get(run.get("workspaceId", ""), {})
        following = min((at for at in starts if at > started), default=None)
        if following is None:
            return time.time() * 1000
        return following if starts[following] else following - 5000


def hourly_prompt_at(provider: Provider, path: Path) -> float | None:
    from hourly_runtime import is_hourly_prompt

    try:
        text, timestamp = provider.first_prompt(path)
    except (OSError, UnicodeError):
        return None
    at = scan_sessions.parse_time(timestamp)
    return at.timestamp() * 1000 if at and is_hourly_prompt(text) else None


def scheduled_session(run: dict[str, Any], home: Path, pane: Session | None = None,
                      recorded: tuple[Path, ...] = (), *, until: float | None = None,
                      schedule: RunSchedule | None = None) -> Session | None:
    from hourly_runtime import workspace_path

    if run.get("status") == "skipped_precheck" or (schedule and never_dispatched(run)):
        return None
    usage = run.get("usage") or {}
    identifier, agent_id = usage.get("providerSessionId"), usage.get("provider")
    if identifier and (not isinstance(identifier, str) or not identifier.replace("-", "").replace("_", "").isalnum()):
        return None
    if schedule and (identifier in schedule.manual_ids or (pane and pane.id in schedule.manual_ids)):
        return None
    if pane and identifier and pane.id == identifier and agent_id in (None, pane.provider.agent_id):
        return pane
    workspace = workspace_path(run.get("workspaceId"))
    since = None
    delayed: dict[Path, tuple[float, Session]] = {}
    if not identifier:
        started_at = run.get("startedAt")
        if not workspace or not isinstance(started_at, (int, float)):
            return None
        if pane and (at := hourly_prompt_at(pane.provider, pane.path)) is not None:
            if -5000 <= at - started_at <= 300000:
                if schedule:
                    schedule.claimed.add(pane.id)
                return pane
        since = started_at / 1000 - 5
    choices: dict[Path, Session] = {}
    for provider in PROVIDERS.values():
        if identifier and agent_id and provider.agent_id != agent_id:
            continue
        paths = list(provider.id_paths(identifier, home) if identifier else
                     provider.paths(Path(workspace or ""), home, since))
        named = frozenset(paths) if identifier else frozenset()
        paths.extend(path for path in recorded if path.is_file()
                     and path.name.startswith("rollout-") == bool(provider.input_history))
        if pane and pane.provider == provider:
            paths.append(pane.path)
        for path in {path.resolve(): path for path in paths}.values():
            try:
                if identifier:
                    if provider.session_id(path) == identifier:
                        choices[path.resolve()] = Session(provider, identifier, path)
                    continue
                at = hourly_prompt_at(provider, path)
                if at is None or at < run["startedAt"] - 5000:
                    continue
                session = Session(provider, provider.session_id(path), path)
                if schedule and session.id in schedule.manual_ids:
                    continue
                if at <= run["startedAt"] + 300000:
                    choices[path.resolve()] = session
                elif until is not None and at < until and (not schedule or session.id not in schedule.claimed):
                    delayed[path.resolve()] = at, session
            except (OSError, UnicodeError):
                if path in named:
                    raise
    if not choices and delayed:
        first = min(at for at, _ in delayed.values())
        choices = {path: session for path, (at, session) in delayed.items() if at == first}
    if len(choices) != 1:
        return None
    session = next(iter(choices.values()))
    if schedule:
        schedule.claimed.add(session.id)
    return session
