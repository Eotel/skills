#!/usr/bin/env -S uv run --no-project --no-config --python >=3.12
"""List a triage workspace's scheduled hourly runs, newest first, one line each.

Each line gives when the run was scheduled and started (local time), Orca's status,
what the precheck printed when it skipped the run, the run's tab pane, and its provider's
transcript, so neither Orca's automation records nor transcript paths that contain
spaces have to be read by hand. `--json` prints the same fields as a list.

`--prompt` prints the prompt of the workspace's scheduled triage automation, and
`--set-prompt FILE` replaces it with the file's whole text (less its final newline)
through `orca automations edit`, then reads it back: when Orca keeps another text,
it prints the difference and exits 1.
"""

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime
from difflib import unified_diff
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from typing import Any

import hourly_runtime
import scan_sessions
import triage_providers
import triage_roles


@dataclass
class Question:
    tool_use_id: str
    question: str
    asked_at: str
    answered_at: str | None = None
    answer: str | None = None
    result_received: bool = False
    header: str = ""
    selector: str | None = None
    question_id: str | None = None


@dataclass(frozen=True)
class Conversation:
    tail: dict[str, str]
    questions: list[Question]

    @property
    def waiting(self) -> bool:
        return any(not question.result_received for question in self.questions)


def conversation(path: Path, provider: triage_providers.Provider | None = None) -> Conversation:
    """The last utterance and each AskUserQuestion, matched to its tool_result by id."""
    if provider and provider.input_history:
        history = provider.input_history(path)
        last = next((event for event in reversed(history.events) if event["kind"] in ("user", "assistant")), None)
        return Conversation({"role": last["kind"], "at": last["at"], "text": last["text"]} if last else {}, [
            Question(call.id, question.wording, call.at, question.answered_at or None, question.answer or None,
                     bool(question.answered_at), question.header, question_id=question.id)
            for call in history.calls.values() for question in call.questions])
    tail: dict[str, str] = {}
    asked: dict[str, list[Question]] = {}
    with path.open(encoding="utf-8") as stream:
        for raw in stream:
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            content = scan_sessions.message_of(entry).get("content")
            blocks = content if isinstance(content, list) else []
            at = entry.get("timestamp") or ""
            said = scan_sessions.user_text(entry)
            if said and (entry.get("type") == "assistant" or scan_sessions.is_real_user_message(entry)):
                tail = {"role": entry["type"], "at": at, "text": said}
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if entry.get("type") == "assistant" and block.get("name") == "AskUserQuestion":
                    tool_id = str(block.get("id") or "")
                    asked[tool_id] = [Question(tool_id, str(question.get("question") or ""), at,
                                               header=str(question.get("header") or ""))
                                      for question in (block.get("input") or {}).get("questions") or []
                                      if isinstance(question, dict)]
                elif block.get("type") == "tool_result":
                    result = entry.get("toolUseResult") or {}
                    if not isinstance(result, dict):
                        result = {}
                    answers = result.get("answers") or {}
                    for question in asked.get(str(block.get("tool_use_id") or ""), []):
                        question.result_received = True
                        if isinstance(answers, dict) and question.question in answers:
                            question.answered_at = at
                            question.answer = str(answers[question.question])
    return Conversation(tail, [question for batch in asked.values() for question in batch])


@dataclass(frozen=True)
class Run:
    scheduled: str
    status: str
    started: str
    precheck: str
    pane: str
    transcript: str
    provider: str | None

    def line(self) -> str:
        return " | ".join((self.scheduled or "-", self.status, f"started {self.started or '-'}",
                           self.precheck or "-", f"pane {self.pane or '-'}", self.transcript or "-"))


def local_time(epoch_ms: object) -> str:
    if not isinstance(epoch_ms, (int, float)):
        return ""
    return datetime.fromtimestamp(epoch_ms / 1000).astimezone().isoformat(timespec="seconds")


def run_of(record: dict[str, Any], home: Path, sessions: dict[str, triage_providers.Session] | None = None, *,
           resolve_transcript: bool = True, schedule: triage_providers.RunSchedule | None = None) -> Run:
    sessions = sessions or {}
    session = (triage_providers.scheduled_session(record, home, sessions.get(record.get("terminalPaneKey") or ""),
                                                  tuple(item.path for item in sessions.values()),
                                                  until=schedule.until(record) if schedule else None,
                                                  claimed=schedule.claimed if schedule else None)
               if resolve_transcript else None)
    return Run(scheduled=local_time(record.get("scheduledFor")), status=str(record.get("status") or ""),
               started=local_time(record.get("startedAt")),
               precheck=hourly_runtime.precheck_reason(record),
               pane=record.get("terminalPaneKey") or "", transcript=str(session.path) if session else "",
               provider=session.provider.agent_id if session else (record.get("usage") or {}).get("provider"))


def selector_headers(screen: dict, pane: str) -> set[str] | None:
    if screen.get("source") != "screen":
        return None
    if not scan_sessions.question_prompt(screen, pane):
        return set()
    lines = [line.strip() for line in scan_sessions.screen_lines(screen) if line.strip()]
    footer = max(index for index, line in enumerate(lines) if scan_sessions.SELECTOR_FOOTER.search(line))
    tabs = next((line for line in reversed(lines[:footer]) if "✔ Submit" in line), "")
    return {header.strip() for header in re.split(r"[☐☒]", tabs.split("✔ Submit", 1)[0])[1:]}


def locate_selectors(orca: str, runs: list[Run], conversations: list[Conversation | None]) -> None:
    pending = [(run.pane, question) for run, found in zip(runs, conversations) if run.provider == "claude"
               for question in (found.questions if found else []) if not question.result_received]
    if not pending:
        return
    terminals = None
    if any(pane for pane, _ in pending):
        try:
            terminals = {hourly_runtime.pane_key(term): term["handle"]
                         for term in hourly_runtime.orca_result(orca, "terminal", "list")["terminals"]
                         if term.get("handle")}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError):
            pass
    headers: dict[str, set[str] | None] = {"": set()}
    for pane, question in pending:
        if pane not in headers:
            headers[pane] = None
            if terminals is not None:
                if handle := terminals.get(pane):
                    try:
                        read = hourly_runtime.orca_result(orca, "terminal", "read", "--terminal", handle, "--screen")
                        headers[pane] = selector_headers(read.get("terminal") or read, pane)
                    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                        pass
                else:
                    headers[pane] = set()
        visible = headers[pane]
        question.selector = ("未確認" if visible is None or (visible and not question.header)
                             else "表示中" if question.header in visible else "消えた")


def set_prompt(orca: str, workspace: str, path: Path) -> int:
    """Replace the triage automation's prompt with the file's text, then compare what Orca reads back."""
    prompt = path.read_text(encoding="utf-8").removesuffix("\n")
    if not hourly_runtime.is_hourly_prompt(prompt):
        raise ValueError(f"{path} must start with {hourly_runtime.HOURLY_PROMPT_TEXT!r} (optional leading slash)")
    automation_id = str(hourly_runtime.triage_automation(orca, workspace)["id"])
    hourly_runtime.orca_result(orca, "automations", "edit", automation_id, "--prompt", prompt)
    saved = next((str(automation.get("prompt") or "")
                  for automation in hourly_runtime.orca_result(orca, "automations", "list")["automations"]
                  if automation.get("id") == automation_id), "")
    if saved != prompt:
        print(f"hourly runs: Orca reads back another prompt for {automation_id}:", file=sys.stderr)
        sys.stderr.writelines(unified_diff(prompt.splitlines(keepends=True), saved.splitlines(keepends=True),
                                           str(path), f"orca automation {automation_id}"))
        return 1
    print(f"prompt set: {automation_id} ({len(prompt)} characters, read back the same)")
    return 0


def automation_command(orca: str, workspace: str, automation: dict[str, Any] | None = None) -> list[str]:
    automation = automation or hourly_runtime.triage_automation(orca, workspace)
    role = triage_roles.role_for("hourly", workspace)
    current = str(automation.get("agentId") or "claude")
    provider = triage_providers.adapter((role.agent_id if role else None) or current)
    root = Path(__file__).absolute().parents[1]
    body = (root / "references/hourly-prompt.md").read_text(encoding="utf-8").strip()
    prefix = hourly_runtime.HOURLY_PROMPT if provider.slash_command else hourly_runtime.HOURLY_PROMPT_TEXT
    prompt = f"{prefix}\n\n{body}"
    precheck = [str(root / "scripts/precheck.py"), "--workspace", workspace]
    if role_file := os.environ.get("ORCA_TRIAGE_ROLES"):
        path = Path(role_file).expanduser().resolve()
        precheck[:0] = ["env", f"ORCA_TRIAGE_ROLES={path}"]
        instruction = f"スクリプトの実行時は ORCA_TRIAGE_ROLES={shlex.quote(str(path))} を設定する。"
        if instruction not in prompt:
            prompt += "\n\n" + instruction
    command = [orca, "automations", "edit", automation["id"], "--prompt", prompt, "--precheck", shlex.join(precheck)]
    if timeout := (automation.get("precheck") or {}).get("timeoutSeconds"):
        command.extend(["--precheck-timeout", str(timeout)])
    if provider.agent_id != current:
        command.extend(["--provider", provider.agent_id])
    if role and role.model:
        args = shlex.split(automation.get("extraAgentArgs") or "") if provider.agent_id == current else []
        indexes = {index for index, arg in enumerate(args) if arg == "--model"}
        args = [arg for index, arg in enumerate(args) if not arg.startswith("--model=")
                and index not in indexes and index - 1 not in indexes]
        command.append("--extra-agent-args=" + shlex.join([*args, *provider.model_args(role.model)]))
    elif provider.agent_id != current:
        command.append("--extra-agent-args=")
    return command


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workspace", help="triage workspace path (default: this Orca worktree)")
    parser.add_argument("--orca", default=os.environ.get("ORCA_CLI_COMMAND", "orca"),
                        help="Orca CLI executable (default: $ORCA_CLI_COMMAND or orca)")
    parser.add_argument("--limit", type=int, default=12, help="newest runs to list (default: %(default)s)")
    parser.add_argument("--json", action="store_true", help="print the runs as a JSON list")
    parser.add_argument("--tail", action="store_true",
                        help="include each run's last utterance and whether a question remains unanswered")
    parser.add_argument("--questions", action="store_true",
                        help="include each question, its answer, and when each was recorded")
    prompt = parser.add_mutually_exclusive_group()
    prompt.add_argument("--prompt", action="store_true",
                        help="print the prompt of the workspace's scheduled triage automation instead of its runs")
    prompt.add_argument("--automation-command", action="store_true",
                        help="print an edit command for the existing automation with the common prompt and precheck")
    prompt.add_argument("--set-prompt", type=Path, metavar="FILE",
                        help="replace that prompt with FILE's whole text (less its final newline; it must start "
                             f"with {hourly_runtime.HOURLY_PROMPT_TEXT}, optionally with a leading slash), "
                             "read it back, and exit 1 printing the "
                             "difference when Orca keeps another")
    args = parser.parse_args(argv)
    if args.automation_command and not args.workspace:
        try:
            if role := triage_roles.load_roles().get("hourly"):
                args.workspace = str(role.workspace)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    args.workspace = args.workspace or hourly_runtime.workspace_path(
        os.environ.get("ORCA_WORKTREE_ID") or os.environ.get("ORCA_WORKTREE_PATH"))
    if not args.workspace:
        parser.error("--workspace or ORCA_WORKTREE_ID is required")
    if args.prompt or args.set_prompt or args.automation_command:
        try:
            if args.set_prompt:
                return set_prompt(args.orca, args.workspace, args.set_prompt)
            if args.automation_command:
                print(shlex.join(automation_command(args.orca, args.workspace)))
                return 0
            print(hourly_runtime.triage_automation(args.orca, args.workspace)["prompt"])
            return 0
        except subprocess.CalledProcessError as error:
            print(f"hourly runs: orca {' '.join(error.cmd[1:3])} failed: "
                  f"{(error.stderr or error.stdout or '').strip()}", file=sys.stderr)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
            print(f"hourly runs: {error}", file=sys.stderr)
        return 1
    try:
        history = hourly_runtime.scheduled_runs(args.orca, args.workspace, include_manual=True)
        records = [row for row in history if row.get("trigger", "scheduled") == "scheduled"][:args.limit]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        print(f"hourly runs: could not read Orca's automation runs: {error}", file=sys.stderr)
        return 1
    if any(record.get("status") == "skipped_precheck" and
           not hourly_runtime.TURN_WORKING.fullmatch(hourly_runtime.precheck_reason(record)) for record in records):
        try:
            automation = hourly_runtime.triage_automation(args.orca, args.workspace)
            saved = (automation.get("precheck") or {}).get("command")
            command = automation_command(args.orca, args.workspace, automation)
            expected = command[command.index("--precheck") + 1]
            if saved != expected:
                repair = [args.orca, "automations", "edit", automation["id"], "--precheck", expected]
                print(f"事前検査の登録内容が異なります。登録済み {saved}\n修正コマンド {shlex.join(repair)}", file=sys.stderr)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
            print(f"事前検査の登録内容を取得できませんでした。{error}", file=sys.stderr)
    sessions = triage_providers.agent_sessions(Path(args.workspace).resolve())
    runs = []
    conversations = []
    errors = []
    schedule = triage_providers.RunSchedule(history)
    for record in records:
        found, error = None, None
        run = None
        try:
            run = run_of(record, Path.home(), sessions, schedule=schedule)
            if args.tail or args.questions:
                if run.transcript:
                    found = conversation(Path(run.transcript), triage_providers.adapter(run.provider or "claude"))
                elif run.status != "skipped_precheck":
                    error = "transcript なし"
        except (OSError, ValueError, KeyError, TypeError) as failure:
            if not (args.tail or args.questions):
                print(f"hourly runs: could not read a transcript: {failure}", file=sys.stderr)
                return 1
            error = f"could not read a transcript: {failure}"
            if run is None:
                run = run_of(record, Path.home(), resolve_transcript=False)
        runs.append(run)
        conversations.append(found)
        errors.append(error)
    if args.questions:
        locate_selectors(args.orca, runs, conversations)
    if args.json:
        print(json.dumps([{**asdict(run), **({"tail": found.tail if found else None,
                                               "ask_user_question_waiting": found.waiting if found else None}
                                              if args.tail else {}),
                           **({"questions": [asdict(question) for question in found.questions] if found else []}
                              if args.questions else {}), **({"transcript_error": error} if error else {})}
                          for run, found, error in zip(runs, conversations, errors, strict=True)],
                         ensure_ascii=False, indent=2))
        return 0
    for run, found, error in zip(runs, conversations, errors, strict=True):
        print(run.line())
        if error:
            print(f"  {error}")
            continue
        if args.tail:
            tail = found.tail if found else {}
            print(f"  tail {tail.get('at') or '-'} {tail.get('role') or '-'}: {tail.get('text') or '-'}")
            print(f"  waiting for an answer: {found.waiting if found else None}")
        for question in found.questions if found and args.questions else []:
            print(f"  asked {question.asked_at or '-'}: {question.question}")
            print(f"  answered {question.answered_at or '-'}: {question.answer or '-'}")
            if question.selector is not None:
                print(f"  selector: {question.selector}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
