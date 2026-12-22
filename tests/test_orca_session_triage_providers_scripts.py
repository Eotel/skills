from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime
import fcntl
import io
from itertools import product
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"))

import cleanup_hourly_tabs  # noqa: E402
import handoff  # noqa: E402
import hourly_runs  # noqa: E402
import hourly_state  # noqa: E402
import inbox_read  # noqa: E402
import precheck  # noqa: E402
import scan_sessions  # noqa: E402


ASK = "abcdabcd-1234-4321-4321-123456789abc"
WORKTREE_PS = ("worktree", "ps", "--limit", "10000")
TERMINAL_LIST = ("terminal", "list", "--limit", "10000")
ISSUED = "2026-11-30T00:00:00Z"
CLAIMED = "2026-11-30T00:01:00Z"
QUESTIONED = "2026-11-30T00:02:00Z"
ANSWERED = "2026-11-30T00:03:00Z"
FINISHED = "2026-11-30T00:04:00Z"


def write_lines(path: Path, *rows: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def rollout(kind: str, at: str, **payload: object) -> dict:
    return {"type": kind, "timestamp": at, "payload": payload}


def tool_call(identifier: str, questions: list[dict], name: str = "request_user_input") -> dict:
    return rollout("response_item", QUESTIONED, type="function_call", call_id=identifier,
                   name=name, arguments=json.dumps({"questions": questions}))


def tool_output(identifier: str, **answers: list[str]) -> dict:
    return rollout("response_item", ANSWERED, type="function_call_output", call_id=identifier,
                   output=json.dumps({"answers": {key: {"answers": value} for key, value in answers.items()}}))


class TriageProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(folder).resolve()
        self.lead = self.home / "lead workspace"
        self.hourly = self.home / "hourly workspace"
        self.projects = self.home / ".claude/projects"
        self.roles = self.home / "roles.json"
        self.state = self.home / "state.json"
        self.status = self.home / "last-status.db"
        self.inbox = self.home / "inbox.jsonl"
        self.answers = self.home / "answers.jsonl"
        self.claims = self.home / "claims.jsonl"
        self.cursor = self.home / "cursor"
        self.enterContext(patch.dict(os.environ, {
            "ORCA_TRIAGE_ROLES": str(self.roles), "CODEX_HOME": str(self.home / ".codex"),
            "TRIAGE_AGENT_STATUS_FILE": str(self.status), "TRIAGE_INBOX": str(self.inbox),
            "TRIAGE_ASK_ANSWERS": str(self.answers), "TRIAGE_ASK_CLAIMS": str(self.claims),
            "TRIAGE_READ_OFFSET": str(self.cursor), "ORCA_CLI_COMMAND": "fixture-orca",
            "TRIAGE_HOST": "fixture", "ORCA_BOARD_EVENTS": str(self.home / "events.jsonl"),
        }))
        for key in ("ORCA_PANE_KEY", "ORCA_WORKTREE_ID", "ORCA_WORKTREE_PATH"):
            os.environ.pop(key, None)
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(inbox_read, "LEAD_WATCH_CURSOR", self.home / "watch.offset"))
        self.enterContext(patch.object(scan_sessions, "running_claude_transcripts", return_value={}))
        self.enterContext(patch.object(scan_sessions, "process_table", return_value={}))
        self.pages: dict[tuple[str, ...], dict] = {}
        self.enterContext(patch.object(subprocess, "run", side_effect=self.orca))
        self.inbox.touch()
        self.cursor.write_text("0")

    def orca(self, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[0] == "fixture-notify":
            if "--check-only" not in args:
                appendix = Path(args[args.index("--appendix-file") + 1]).read_text(encoding="utf-8")
                self.sent = f"{args[-1].strip()}\n\n{appendix}"
            return subprocess.CompletedProcess(args, 0)
        self.assertEqual(args[0], "fixture-orca")
        command = tuple(arg for arg in args[1:] if arg != "--json")
        self.assertIn(command, self.pages)
        return subprocess.CompletedProcess(args, 0, json.dumps({"result": self.pages[command]}))

    def configure(self, lead: str, hourly: str) -> None:
        self.roles.write_text(json.dumps({
            "lead": {"workspace": str(self.lead), "agentId": lead, "model": "lead-model"},
            "hourly": {"workspace": f"repo::{self.hourly}", "agentId": hourly, "model": "hourly-model"},
        }))

    def codex_path(self, identifier: str) -> Path:
        return self.home / f".codex/sessions/2026/11/30/rollout-2026-11-30T00-00-00-{identifier}.jsonl"

    def session(self, workspace: Path, provider: str, identifier: str) -> Path:
        final = f"{provider}: {workspace.name} final"
        if provider == "codex":
            path = self.codex_path(identifier)
            write_lines(path, rollout("session_meta", ISSUED, cwd=str(workspace), id=identifier),
                        rollout("response_item", FINISHED, type="message", role="assistant",
                                content=[{"type": "output_text", "text": final}]))
        else:
            path = scan_sessions.claude_project_dir(self.projects, str(workspace)) / f"{identifier}.jsonl"
            write_lines(path, {"type": "assistant", "timestamp": FINISHED, "message": {"role": "assistant",
                         "content": [{"type": "text", "text": final}]}})
        return path

    def test_hourly_runs_uses_the_original_pane_after_the_automation_provider_changes(self) -> None:
        workspace = f"repo::{self.hourly}"
        pane = "run:leaf"
        path = self.codex_path("old-codex-session")
        write_lines(path, rollout("session_meta", ISSUED, cwd=str(self.hourly), id="old-codex-session"),
                    rollout("event_msg", CLAIMED, type="user_message", message="orca-session-triage hourly"),
                    rollout("response_item", FINISHED, type="message", role="assistant",
                            content=[{"type": "output_text", "text": "Codex run finished"}]))
        broken = self.codex_path("broken-codex-session")
        broken.write_bytes(b"\xff")
        with closing(sqlite3.connect(self.status)) as db, db:
            db.execute("CREATE TABLE rows(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("INSERT INTO rows VALUES (?, ?)", (f"entry\0{pane}", json.dumps({
                "worktreeId": workspace, "payload": {"agentType": "codex"},
                "providerSession": {"id": "old-codex-session", "transcriptPath": str(path)},
            })))
            db.execute("INSERT INTO rows VALUES (?, ?)", ("entry\0broken:leaf", json.dumps({
                "worktreeId": workspace, "payload": {"agentType": "codex"},
                "providerSession": {"id": "broken-codex-session", "transcriptPath": str(broken)},
            })))
        started = int(datetime.fromisoformat(CLAIMED).timestamp() * 1000)
        written = datetime.fromisoformat(FINISHED).timestamp()
        os.utime(path, (written, written))
        self.pages = {
            ("automations", "list"): {"automations": [
                {"id": "hourly", "workspaceId": workspace, "agentId": "claude",
                 "prompt": "/orca-session-triage hourly"},
            ]},
            ("automations", "runs", "--id", "hourly"): {"runs": [
                {"trigger": "scheduled", "status": "completed", "workspaceId": workspace,
                 "terminalPaneKey": pane, "startedAt": started - 5_000,
                 "usage": {"provider": "claude", "providerSessionId": None}},
                {"trigger": "scheduled", "status": "completed", "workspaceId": workspace,
                 "startedAt": started - 5_000,
                 "usage": {"provider": "claude", "providerSessionId": None}},
                {"trigger": "scheduled", "status": "completed", "workspaceId": workspace,
                 "terminalPaneKey": pane, "startedAt": started - 3_600_000,
                 "usage": {"provider": "claude", "providerSessionId": None}},
                {"trigger": "scheduled", "status": "completed", "workspaceId": workspace,
                 "terminalPaneKey": "broken:leaf", "startedAt": started,
                 "usage": {"provider": "codex", "providerSessionId": "broken-codex-session"}},
            ]},
        }
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(hourly_runs.main(["--workspace", str(self.hourly), "--json", "--tail"]), 0)
        rows = json.loads(out.getvalue())
        unreadable = next(row for row in rows if row["pane"] == "broken:leaf")
        matched, archived, other = [row for row in rows if row is not unreadable]
        self.assertEqual((matched["provider"], matched["transcript"]), ("codex", str(path)))
        self.assertEqual(matched["tail"]["text"], "Codex run finished")
        self.assertEqual((archived["provider"], archived["transcript"]), ("codex", str(path)))
        self.assertEqual((other["transcript"], other["tail"]), ("", None))
        self.assertIn("could not read a transcript", unreadable["transcript_error"])

    def test_stopped_lead_watch_counts_unseen_asks_received_after_the_final_message(self) -> None:
        after_final = "2026-11-30T00:05:00Z"
        read_id = "1234abcd-1234-4321-4321-123456789abc"
        cursor = inbox_read.LEAD_WATCH_CURSOR
        self.enterContext(patch.object(handoff, "HANDOFFS", self.home / "handoffs"))
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                self.configure(provider, "claude")
                for previous in (self.codex_path("watch-codex"),
                                 scan_sessions.claude_project_dir(self.projects, str(self.lead)) / "watch-claude.jsonl"):
                    previous.unlink(missing_ok=True)
                self.claims.unlink(missing_ok=True)
                path = self.session(self.lead, provider, f"watch-{provider}")
                with path.open("a") as transcript:
                    transcript.write(json.dumps(
                        {"type": "user", "timestamp": after_final, "isMeta": True,
                         "message": {"role": "user", "content": read_id}} if provider == "claude" else
                        rollout("response_item", after_final, type="function_call_output", call_id="read", output=read_id)
                    ) + "\n")
                write_lines(self.inbox,
                            {"id": ASK, "kind": "ask", "ts": after_final, "worktree": "unread-lane"},
                            {"id": read_id, "kind": "ask", "ts": after_final, "worktree": "read-lane"})
                self.state.write_text(json.dumps({"version": 1, "questions": {}, "handoffs": {}, "left": {},
                                                  "lead": {"worktree": str(self.lead)}}))
                self.pages = {WORKTREE_PS: {"worktrees": [
                    {"path": str(self.lead), "worktreeId": f"repo::{self.lead}",
                     "agents": [{"agentType": provider, "state": "done"}]},
                ]}, TERMINAL_LIST: {"truncated": False, "terminals": []}}
                with patch.dict(os.environ, {"TRIAGE_HOURLY_STATE": str(self.state),
                                             "CLAUDE_CONFIG_DIR": str(self.projects.parent)}), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    with cursor.with_name(cursor.name + ".lock").open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        active_reason = handoff.require_lead_stopped({"unread-lane"}, projects=self.projects)
                        active_claim = inbox_read.main(["claim", ASK, "--by", str(self.hourly)])
                    unread_reason = handoff.require_lead_stopped({"unread-lane"}, projects=self.projects)
                    read_reason = handoff.require_lead_stopped({"read-lane"}, projects=self.projects)
                    unread_claim = inbox_read.main(["claim", ASK, "--by", str(self.hourly)])
                    read_claim = inbox_read.main(["claim", read_id, "--by", str(self.hourly)])
                self.assertIsNotNone(active_reason)
                self.assertIsNotNone(read_reason)
                self.assertEqual((active_claim, unread_reason, unread_claim, read_claim), (1, None, 0, 1))
                self.assertIn(ASK, inbox_read.read_claims(self.claims))
                self.assertNotIn(read_id, inbox_read.read_claims(self.claims))

    def test_existing_entry_points_with_all_four_role_pairs(self) -> None:
        for lead, hourly in product(("claude", "codex"), repeat=2):
            with self.subTest(lead=lead, hourly=hourly):
                self.configure(lead, hourly)
                lead_path = self.session(self.lead, lead, f"lead-{lead}")
                hourly_path = self.session(self.hourly, hourly, f"hourly-{hourly}")
                self.pages = {
                    WORKTREE_PS: {"worktrees": [
                        {"path": str(self.lead), "worktreeId": f"repo::{self.lead}",
                         "agents": [{"agentType": lead, "state": "waiting", "paneKey": "lead:leaf"}]},
                        {"path": str(self.hourly), "worktreeId": f"repo::{self.hourly}",
                         "agents": [{"agentType": hourly, "state": "working", "paneKey": "hourly:leaf"}]},
                    ]},
                    TERMINAL_LIST: {"truncated": False, "terminals": []},
                    ("automations", "list"): {"automations": [
                        {"id": "configured-hourly", "workspaceId": f"repo::{self.hourly}", "agentId": "claude",
                         "precheck": {"timeoutSeconds": 37}, "extraAgentArgs": "--model=old --effort high",
                         "prompt": "/orca-session-triage hourly"},
                    ]},
                    ("automations", "runs", "--id", "configured-hourly"): {"runs": [
                        {"trigger": "scheduled", "status": "dispatched", "workspaceId": f"repo::{self.hourly}",
                         "terminalPaneKey": "hourly:leaf", "usage": {"provider": hourly,
                                                                       "providerSessionId": f"hourly-{hourly}"}},
                    ]},
                }
                with closing(sqlite3.connect(self.status)) as db, db:
                    db.execute("CREATE TABLE IF NOT EXISTS rows(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                    db.execute("INSERT OR REPLACE INTO rows VALUES (?, ?)", ("entry\0lead:leaf", json.dumps({
                        "worktreeId": f"repo::{self.lead}", "payload": {"agentType": lead},
                        "providerSession": {"id": f"lead-{lead}", "transcriptPath": str(lead_path)},
                    })))
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(handoff.main(["lead-state", "--claude-projects", str(self.projects),
                                                   "--state-file", str(self.state),
                                                   "--handoffs-dir", str(self.home / "handoffs")]), 0)
                self.assertEqual(json.loads(out.getvalue())["final"]["text"], f"{lead}: {self.lead.name} final")
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(hourly_runs.main(["--workspace", str(self.hourly), "--tail", "--json"]), 0)
                [run] = json.loads(out.getvalue())
                self.assertEqual((run["provider"], run["transcript"], run["tail"]["text"]),
                                 (hourly, str(hourly_path), f"{hourly}: {self.hourly.name} final"))
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(precheck.main([]), 1)
                self.assertIn("is working", out.getvalue())
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(hourly_runs.main(["--automation-command"]), 0)
                command = shlex.split(out.getvalue())
                self.assertEqual(command[:4], ["fixture-orca", "automations", "edit", "configured-hourly"])
                if hourly == "codex":
                    self.assertIn("--extra-agent-args=--model hourly-model", command)
                    self.assertEqual(command[command.index("--provider") + 1], "codex")
                    self.assertTrue(command[command.index("--prompt") + 1].startswith("orca-session-triage hourly\n"))
                else:
                    self.assertIn("--extra-agent-args=--effort high --model hourly-model", command)
                    self.assertNotIn("--provider", command)
                    self.assertTrue(command[command.index("--prompt") + 1].startswith("/orca-session-triage hourly\n"))
                self.assertEqual(command[command.index("--precheck-timeout") + 1], "37")
                self.assertIn("顧客への未返信", command[command.index("--prompt") + 1])
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(handoff.main(["lead-command"]), 0)
                self.assertEqual(shlex.split(out.getvalue()), ["fixture-orca", "agent", "launch", "--agent", lead,
                                                             "--worktree", f"path:{self.lead}", "--model", "lead-model"])
        self.assertEqual(self.cursor.read_text(), "0")

    def test_only_confirmed_codex_questions_close_their_original_number(self) -> None:
        self.configure("codex", "claude")
        self.pages = {WORKTREE_PS: {"worktrees": []}}
        original = {"header": "確認", "question": "どちらですか？", "recommended": "A",
                    "options": [{"label": "A", "description": "第一案"}, {"label": "B", "description": "第二案"}]}
        write_lines(self.inbox, {"kind": "ask", "id": ASK, "ts": ISSUED, "worktree": "lane",
                                "questions": [original, original, original]})
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(inbox_read.main(["questions", "--provider", "codex"]), 0)
        prompts = json.loads(out.getvalue())["questions"]
        self.assertEqual([question["title"].rsplit(" ", 1)[-1] for question in prompts],
                         [f"{ASK}:{number}]" for number in range(1, 4)])
        write_lines(self.claims, *({"id": f"{ASK}:{number}", "by": str(self.lead), "ts": CLAIMED}
                                  for number in range(1, 4)))
        call = tool_call("call_sync", [{"id": f"{ASK}:{number}", "question": question["title"].split(" [ask ")[0]}
                                       for number, question in enumerate(prompts[:2], 1)])
        partial = tool_output("call_sync", **{f"{ASK}:1": ["A"], f"{ASK}:2": []})
        other_call = tool_output("call_other", **{f"{ASK}:2": ["B"]})
        call_async = tool_call("call_async", [prompts[2]], "request_user_input_async")
        reply = "<send_user_message_question_reply>" + json.dumps([{
            "answer": "B", "question": prompts[2]["title"],
            "questionItemId": json.dumps(["request_user_input_async", "call_async", 0]),
        }]) + "</send_user_message_question_reply>"
        draft = rollout("response_item", ANSWERED, type="message", role="user",
                        content=[{"type": "input_text", "text": reply}])
        not_received = rollout("event_msg", ANSWERED, type="user_message", message=reply)
        transcript = self.codex_path("codex-session")
        write_lines(transcript, rollout("session_meta", ISSUED, cwd=str(self.lead), id="codex-session"),
                    call, partial, other_call, call_async, draft, not_received)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(inbox_read.main(["open-asks", "--json"]), 0)
        [pending] = json.loads(out.getvalue())
        self.assertEqual([question["number"] for question in pending["open_questions"]], [2, 3])
        self.assertEqual(set(inbox_read.answer_records(self.answers)), {f"{ASK}:1"})
        with transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(rollout("response_item", FINISHED, type="message", role="user",
                                           content=[{"type": "input_text", "text": reply}],
                                           internal_chat_message_metadata_passthrough={"content_item_metadata": [
                                               {"provenance": {"type": "user"}},
                                           ]})) + "\n")
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(inbox_read.main(["answered", "--before", "2026-12-01T00:00:00Z"]), 1)
        self.assertEqual(set(inbox_read.answer_records(self.answers)), {f"{ASK}:1", f"{ASK}:3"})
        self.assertEqual(self.cursor.read_text(), "0")

    def test_pending_inherits_codex_for_unrecorded_native_questions(self) -> None:
        self.roles.write_text(json.dumps({"lead": {"workspace": str(self.lead)},
                                          "hourly": {"workspace": str(self.hourly)}}))
        self.pages = {
            WORKTREE_PS: {"worktrees": [
                {"path": str(self.lead), "agents": [{"agentType": "codex"}]},
            ]},
            ("automations", "list"): {"automations": [
                {"id": "hourly", "workspaceId": str(self.hourly), "agentId": "codex",
                 "prompt": "orca-session-triage hourly"},
            ]},
        }
        for workspace in (self.lead, self.hourly):
            name = workspace.name
            write_lines(self.codex_path(name),
                        rollout("session_meta", ISSUED, cwd=str(workspace), id=name),
                        tool_call(name, [{"id": "fixture", "question": name}]))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(hourly_state.main([
                "--state-file", str(self.state), "pending", "--asked-in", str(self.lead),
                "--asked-in", str(self.hourly),
            ]), 0)
        self.assertEqual({question["question"] for question in json.loads(out.getvalue())["unrecorded_questions"]},
                         {self.lead.name, self.hourly.name})

    def test_hourly_inherits_codex_for_its_run_line_and_handoff_signature(self) -> None:
        workspace = f"repo::{self.hourly}"
        pane = "own:leaf"
        self.roles.write_text(json.dumps({"hourly": {"workspace": workspace}}))
        self.enterContext(patch.dict(os.environ, {"ORCA_WORKTREE_ID": workspace, "ORCA_PANE_KEY": pane,
                                                  "CLAUDE_CONFIG_DIR": str(self.home / "empty-claude")}))
        start = datetime.fromisoformat(ISSUED)
        self.pages = {
            ("automations", "list"): {"automations": [
                {"id": "hourly", "workspaceId": workspace, "agentId": "codex",
                 "prompt": "orca-session-triage hourly"},
            ]},
            ("automations", "runs", "--id", "hourly"): {"runs": [
                {"trigger": "scheduled", "workspaceId": workspace, "terminalPaneKey": pane,
                 "startedAt": int(start.timestamp() * 1000), "status": "dispatched", "title": "定時トリアージ"},
            ]},
        }
        label = f"{start.astimezone():%H:%M} の定時"
        self.assertEqual(hourly_state.run_line("確認完了"), (f"{label}: 確認完了", None))
        self.assertEqual(handoff.session_signature(), f"定時トリアージ（{label}）")

    def test_hourly_inherits_the_saved_codex_provider_for_answer_evidence(self) -> None:
        self.roles.write_text(json.dumps({"hourly": {"workspace": f"repo::{self.hourly}"}}))
        self.pages = {
            ("automations", "list"): {"automations": [
                {"id": "other", "workspaceId": f"repo::{self.lead}", "agentId": "claude",
                 "prompt": "/orca-session-triage hourly"},
                {"id": "hourly", "workspaceId": f"repo::{self.hourly}", "agentId": "codex",
                 "prompt": "orca-session-triage hourly"},
            ]},
            WORKTREE_PS: {"worktrees": []},
        }
        write_lines(self.inbox, {"kind": "ask", "id": ASK, "ts": ISSUED, "worktree": "lane",
                                "questions": [{"question": "First?"}, {"question": "Second?"}]})
        key = f"{ASK}:2"
        write_lines(self.claims, {"id": key, "by": str(self.hourly), "ts": CLAIMED})
        write_lines(self.codex_path("hourly-session"),
                    rollout("session_meta", ISSUED, cwd=str(self.hourly), id="hourly-session"),
                    tool_call("call", [{"id": key, "question": "Second?"}]),
                    tool_output("call", **{key: ["B"]}))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(inbox_read.main(["open-asks", "--json"]), 0)
        [pending] = json.loads(out.getvalue())
        self.assertEqual([question["number"] for question in pending["open_questions"]], [1])
        self.assertEqual(inbox_read.answer_records(self.answers)[key]["note"], "B")

    def test_workspace_only_lead_uses_orca_for_handoffs_unseen_asks_and_answers(self) -> None:
        self.roles.write_text(json.dumps({"lead": {"workspace": str(self.lead)}}))
        self.pages = {WORKTREE_PS: {"worktrees": [
            {"path": str(self.lead), "worktreeId": f"repo::{self.lead}",
             "agents": [{"agentType": "codex", "state": "done", "paneKey": "lead:leaf"}]},
        ]}, TERMINAL_LIST: {"truncated": False, "terminals": []}}
        unseen_id = "deadbeef-1234-4321-4321-123456789abc"
        claude = self.session(self.lead, "claude", "old-lead")
        write_lines(claude, {"type": "assistant", "timestamp": FINISHED, "message": {"role": "assistant",
                    "content": [{"type": "text", "text": f"Old Claude saw {unseen_id}"}]}})
        question = {"question": "Second?", "header": "Second"}
        write_lines(self.inbox,
                    {"kind": "ask", "id": ASK, "ts": ISSUED, "worktree": "lane", "questions": [question]},
                    {"kind": "ask", "id": unseen_id, "ts": ISSUED, "worktree": "lane", "text": "Unread request"})
        key = f"{ASK}:1"
        write_lines(self.claims, {"id": key, "by": str(self.lead), "ts": CLAIMED})
        write_lines(self.codex_path("current-lead"),
                    rollout("session_meta", ISSUED, cwd=str(self.lead), id="current-lead"),
                    tool_call("call", [{"id": key, "question": "Second?"}]), tool_output("call", **{key: ["B"]}),
                    rollout("response_item", FINISHED, type="message", role="assistant",
                            content=[{"type": "output_text", "text": "Current Codex lead"}]))
        body = self.home / "handoff.txt"
        body.write_text("Handoff", encoding="utf-8")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(handoff.main(["send", "--state-file", str(self.state), "--since", str(self.inbox.stat().st_size),
                                           "--inbox", str(self.inbox), "--body-file", str(body), "--notify", "fixture-notify",
                                           "--handoffs-dir", str(self.home / "handoffs"),
                                           "--claude-projects", str(self.projects)]), 0)
        self.assertIn("Current Codex lead", self.sent)
        self.assertIn(unseen_id[:8], self.sent)
        self.assertNotIn("Old Claude", self.sent)
        self.assertEqual([ask["id"] for ask in handoff.lead_unseen_asks(self.projects, str(self.lead))], [unseen_id])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(handoff.main(["lead-state", "--summary", "--state-file", str(self.state),
                                           "--handoffs-dir", str(self.home / "no-handoffs")]), 0)
        self.assertIn(f"id=call:{key} | Second? | B", out.getvalue())
        self.assertIn(f"id={unseen_id} | lane | Unread request", out.getvalue())
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(inbox_read.main(["open-asks", "--json"]), 0)
        self.assertEqual([ask["id"] for ask in json.loads(out.getvalue())], [unseen_id])
        self.assertEqual(inbox_read.answer_records(self.answers)[key]["note"], "B")

    def test_cleanup_keeps_a_partial_codex_turn(self) -> None:
        self.configure("claude", "codex")
        transcript = self.codex_path("old-session")
        call = tool_call("call", [{"id": name, "question": name} for name in ("one", "two")])
        write_lines(transcript, rollout("session_meta", ISSUED, cwd=str(self.hourly), id="old-session"),
                    call, tool_output("call", one=["A"]),
                    rollout("response_item", FINISHED, type="message", role="assistant",
                            content=[{"type": "output_text", "text": "作業を確認しました。"}]))
        self.state.write_text('{"questions": {}}')
        with closing(sqlite3.connect(self.status)) as db, db:
            db.execute("CREATE TABLE rows(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        workspace = f"repo::{self.hourly}"
        self.pages = {
            WORKTREE_PS: {"worktrees": [
                {"path": str(self.hourly), "worktreeId": workspace,
                 "agents": [{"agentType": "codex", "state": "done", "paneKey": "old:leaf",
                             "mainAgent": {"state": "done"}}]},
            ]},
            TERMINAL_LIST: {"truncated": False, "terminals": [
                {"worktreeId": workspace, "tabId": "old", "leafId": "leaf", "connected": True, "handle": "old"},
            ]},
            ("terminal", "read", "--terminal", "old", "--screen"): {"terminal": {"source": "screen", "tail": ["›"]}},
            ("automations", "list"): {"automations": [
                {"id": "hourly", "workspaceId": workspace, "agentId": "codex", "prompt": "orca-session-triage hourly"},
            ]},
            ("automations", "runs", "--id", "hourly"): {"runs": [
                {"trigger": "scheduled", "status": "dispatched", "workspaceId": workspace,
                 "terminalPaneKey": "current:leaf", "scheduledFor": 2},
                {"trigger": "scheduled", "status": "completed", "workspaceId": workspace,
                 "terminalPaneKey": "old:leaf", "scheduledFor": 1,
                 "usage": {"provider": "codex", "providerSessionId": "old-session"}},
            ]},
        }
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cleanup_hourly_tabs.main([
                "--workspace", str(self.hourly), "--state-file", str(self.state), "--agent-status-file", str(self.status),
            ]), 0)
        self.assertIn("unanswered conversation question", out.getvalue())

    def test_lead_state_tracks_an_async_selector_through_other_tools_until_stop(self) -> None:
        self.configure("codex", "claude")
        agent = {"agentType": "codex", "state": "working", "paneKey": "lead:leaf",
                 "toolName": "request_user_input_async"}
        self.pages = {TERMINAL_LIST: {"truncated": False, "terminals": []}, WORKTREE_PS: {"worktrees": [
            {"path": str(self.lead), "worktreeId": f"repo::{self.lead}", "agents": [agent]},
        ]}}
        transcript = self.codex_path("codex-session")
        started = rollout("session_meta", ISSUED, cwd=str(self.lead), id="codex-session")
        call = tool_call("call_async", [{"title": "Which marker?"}], "request_user_input_async")
        argv = ["lead-state", "--state-file", str(self.state), "--handoffs-dir", str(self.home / "handoffs")]
        write_lines(transcript, started, call)
        with closing(sqlite3.connect(self.status)) as db, db:
            db.execute("CREATE TABLE rows(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("INSERT INTO rows VALUES (?, ?)", ("entry\0lead:leaf", json.dumps({
                "worktreeId": f"repo::{self.lead}", "payload": {"agentType": "codex"},
                "providerSession": {"id": "codex-session", "transcriptPath": str(transcript)},
            })))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(handoff.main(argv), 0)
        self.assertEqual(json.loads(out.getvalue())["pending_questions"][0]["id"], "call_async")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(handoff.main([*argv, "--summary"]), 0)
        self.assertRegex(out.getvalue(), r"未回答 .*id=call_async.*\| Which marker\?")
        command = rollout("response_item", ANSWERED, type="function_call", call_id="call_sleep",
                          name="exec_command", arguments=json.dumps({"cmd": "sleep 30"}))
        agent["toolName"] = "exec_command"
        write_lines(transcript, started, call, command)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(handoff.main(argv), 0)
        self.assertEqual([call["id"] for call in json.loads(out.getvalue())["pending_questions"]], ["call_async"])
        write_lines(transcript, started, call, command, rollout("event_msg", FINISHED, type="task_complete"))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(handoff.main(argv), 0)
        state = json.loads(out.getvalue())
        self.assertEqual(state["pending_questions"], [])
        self.assertEqual(state["answered"], [])
