"""Offline tests for close_tabs.py: a tab the scan listed closes only while nothing moved after the scan."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

NO_BOARD_COMPONENT = tempfile.TemporaryDirectory(prefix="triage-tests-bin-")
os.environ["ORCA_BRIEFS_BIN"] = NO_BOARD_COMPONENT.name

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage" / "scripts"
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("close_tabs", SCRIPTS / "close_tabs.py")
assert spec is not None and spec.loader is not None
close_tabs = importlib.util.module_from_spec(spec)
# dataclasses resolve string annotations through sys.modules.
sys.modules[spec.name] = close_tabs
spec.loader.exec_module(close_tabs)

SCANNED_AT = datetime(2026, 10, 28, 5, 1, tzinfo=timezone.utc)


class FakeTabs:
    """Orca as close_tabs.py sees it: agent state changes per worktree, and the tabs it was asked to close."""

    def __init__(self, updates: dict[tuple[str | None, str], list] | None = None) -> None:
        self.updates = updates or {}
        self.closed: list[tuple[str | None, str]] = []

    def agent_changes(self, environment: str | None, path: str) -> list:
        return [change if isinstance(change, close_tabs.AgentChange) else close_tabs.AgentChange(None, change)
                for change in self.updates.get((environment, path), [])]

    def close(self, environment: str | None, handle: str) -> None:
        self.closed.append((environment, handle))


class CloseTabsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        holds = patch.dict(os.environ, {"TRIAGE_HOLDS": str(self.dir / "no-holds.sqlite")})
        holds.start()
        self.addCleanup(holds.stop)
        self.worktree = self.dir / "workspaces" / "fix-login"
        self.projects = self.dir / "projects"
        self.transcript = close_tabs.scan_sessions.claude_project_dir(self.projects, str(self.worktree)) / "6a0027d4.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text("{}\n")
        self.touch(self.transcript, SCANNED_AT - timedelta(minutes=30))
        self.inbox = self.dir / "triage-inbox.jsonl"
        self.inbox.write_text("")
        self.scan = self.dir / "scan.json"
        self.scan.write_text(json.dumps([{
            "path": str(self.worktree), "repo": "web", "environment": None,
            "scanned_at": SCANNED_AT.isoformat(), "class": "finished",
            "terminals": [{"handle": "term_agent", "agent": "claude", "title": "fix-login"}],
            "claude": {"transcript": str(self.transcript)}, "codex": [],
            "closable": ["term_agent"], "meaningful_tabs": [],
        }]))

    @staticmethod
    def touch(path: Path, at: datetime) -> None:
        os.utime(path, (at.timestamp(), at.timestamp()))

    def run_close(self, tabs: FakeTabs, *handles: str) -> tuple[int, str]:
        argv = ["--from", str(self.scan), "--claude-projects", str(self.projects), "--inbox", str(self.inbox),
                "--state-file", str(self.dir / "state.json"), *handles]
        with redirect_stdout(io.StringIO()) as out:
            code = close_tabs.main(argv, tabs)
        return code, out.getvalue()

    def write_transcript(self, *entries: dict) -> None:
        self.transcript.write_text("".join(json.dumps(entry) + "\n" for entry in entries))

    def test_codex_done_card_keeps_its_tab_when_the_composer_cannot_be_cleared(self) -> None:
        row = json.loads(self.scan.read_text())[0]
        row["terminals"] = []
        row["done_cards"] = [{"handle": "term_agent", "agent": "codex"}]
        caller = close_tabs.Caller.from_environment()
        tabs = close_tabs.OrcaTabs("unused")
        frames = [
            (None, False),
            ({"source": "screen", "tail": ["› unsent text", "? for shortcuts"]}, False),
            ({"source": "screen", "tail": ["›", "typed on the next line", "? for shortcuts"]}, False),
            ({"source": "screen", "tail": ["› keep this draft", "  ›"]}, False),
            ({"source": "screen", "tail": ["• final answer", "Worked for 2s • 12:00"]}, False),
            ({"source": "screen", "tail": ["› Ask Codex to do anything", "  GPT-6.1-Sol xhigh · ~/orca/workspaces/app/fix"]}, True),
            ({"source": "screen", "tail": ["› Ask Codex to do anything", "  GPT-6.2-Sol xhigh · ~/orca/workspaces/app/fix",
                                          "  ← for agents · ? for shortcuts     ⚠ 2 warnings · f2 to view"]}, True),
            ({"source": "screen", "tail": ["› Ask Codex to do anything",
                                          "  GPT-6.2-Sol xhigh · ~/orca/workspaces/app/fix-contract-",
                                          "1201 · 91% context left",
                                          "  ← for agents · ? for shortcuts     ⚠ 2 warnings · f2 to view"]}, True),
            ({"source": "screen", "tail": ["›", "  typed on the next line",
                                          "  GPT-6.2-Sol xhigh · ~/orca/workspaces/app/fix",
                                          "  ← for agents · ? for shortcuts     ⚠ 2 warnings · f2 to view"]}, False),
            ({"source": "screen", "tail": ["› Ask Codex to do anything", "  unsent second line",
                                          "  GPT-6.2-Sol xhigh · ~/orca/workspaces/app/fix"]}, False),
        ]
        for screen, expected in frames:
            with (self.subTest(screen=screen), patch.object(tabs, "agent_changes", return_value=[]),
                  patch.object(close_tabs.hourly_runtime, "orca_result",
                               return_value={"runs": [], "nextCursor": None, "run": None}),
                  patch.object(tabs, "close") as closed, patch.object(close_tabs.scan_sessions, "read_screens",
                                                                   return_value={(None, "term_agent"): screen})):
                result, _ = close_tabs.close_one([row], "term_agent", tabs, self.projects, self.inbox,
                                                 caller, self.dir / "state.json")
                self.assertEqual(result, expected)
                self.assertEqual(closed.call_count, int(expected))

    def test_a_tab_showing_claudes_own_suggestion_closes_and_one_holding_a_draft_stays(self) -> None:
        rows = json.loads(self.scan.read_text())
        tabs = close_tabs.OrcaTabs("unused")
        frame = {"source": "screen", "draft": "merge it once CI passes", "tail": ["─" * 40, "❯", "─" * 40]}
        for extra, allowed in (({"draftIsSuggestion": True}, True), ({}, False)):
            with (self.subTest(extra=extra), patch.object(tabs, "agent_changes", return_value=[]),
                  patch.object(close_tabs.hourly_runtime, "orca_result",
                               return_value={"runs": [], "nextCursor": None, "run": None}),
                  patch.object(close_tabs.scan_sessions, "read_screens",
                               return_value={(None, "term_agent"): {**frame, **extra}})):
                ok, message = close_tabs.close_one(rows, "term_agent", tabs, self.projects, self.inbox,
                                                   close_tabs.Caller(None, None, None), self.dir / "state.json",
                                                   preview=True)
            self.assertEqual(ok, allowed, message)

    def test_a_tab_whose_transcript_moved_after_the_scan_stays_open(self) -> None:
        self.write_transcript({"type": "assistant", "timestamp": "2026-10-28T05:12:58.000Z"},
                              {"type": "cost-state", "totalCostUSD": 1.0})
        self.touch(self.transcript, SCANNED_AT + timedelta(minutes=11, seconds=59))
        tabs = FakeTabs()

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual(code, 1)
        self.assertEqual(tabs.closed, [])
        self.assertIn("term_agent: KEPT -> 走査の後に動いた（", out)
        self.assertIn((SCANNED_AT + timedelta(minutes=11, seconds=58)).astimezone().strftime("%H:%M:%S"), out)

    def test_disconnected_terminal_without_a_process_closes_without_a_frame(self) -> None:
        rows = json.loads(self.scan.read_text())
        rows[0]["terminals"][0].update(agent="codex", disconnected=True)
        tabs = close_tabs.OrcaTabs("unused")
        metadata = {"handle": "term_agent", "connected": False, "writable": False,
                    "orphaned": False, "ptyId": None, "incarnationId": None, "verdict": "exited"}
        def orca_result(orca: str, *args: str, **kwargs: object) -> dict:
            if args[:2] == ("terminal", "list"):
                return {"terminals": [metadata], "truncated": False}
            return {"runs": [], "nextCursor": None, "run": None}

        with (patch.object(tabs, "agent_changes", return_value=[]),
              patch.object(close_tabs.hourly_runtime, "orca_result", side_effect=orca_result) as inventory,
              patch.object(tabs, "close") as closed,
              patch.object(close_tabs.scan_sessions, "read_screens", return_value={}) as frames):
            ok, message = close_tabs.close_one(rows, "term_agent", tabs, self.projects, self.inbox,
                                               close_tabs.Caller(None, None, None), self.dir / "state.json")
        self.assertTrue(ok, message)
        inventory.assert_any_call("unused", "terminal", "list", "--worktree", f"path:{self.worktree}",
                                  "--limit", "10000", timeout=close_tabs.scan_sessions.ORCA_TIMEOUT)
        frames.assert_not_called()
        closed.assert_called_once_with(None, "term_agent")

    def test_codex_repaint_does_not_keep_an_idle_tab_with_the_same_rendered_output(self) -> None:
        scan = close_tabs.scan_sessions
        term = {"handle": "term_agent", "incarnationId": "original", "agentIdentity": "codex",
                "lastOutputAt": (SCANNED_AT + timedelta(seconds=1)).timestamp() * 1000}
        frame = {"source": "screen", "latestCursor": "8", "tail": ["• final reply", "› Ask Codex to do anything"]}
        rows = json.loads(self.scan.read_text())
        rows[0]["terminals"][0].update(agent="codex", codex_idle_screen_signature=
                                       scan.codex_idle_screen_signature(term, frame))
        tabs = close_tabs.OrcaTabs("unused")

        for current, recent_screen, allowed in [
            (term, frame, True),
            (term, {**frame, "latestCursor": "9"}, False),
            (term, {**frame, "tail": ["• new reply", "› Ask Codex to do anything"]}, False),
            ({**term, "incarnationId": "replacement"}, frame, False),
        ]:
            with (self.subTest(current=current, recent_screen=recent_screen),
                  patch.object(tabs, "agent_changes", return_value=[]),
                  patch.object(tabs, "terminals", return_value=[current]),
                  patch.object(tabs, "preview_coordinator_blocker", return_value=None),
                  patch.object(scan, "read_screens", return_value={(None, "term_agent"): recent_screen})):
                ok, message = close_tabs.close_one(
                    rows, "term_agent", tabs, self.projects, self.inbox, close_tabs.Caller(None, None, None),
                    self.dir / "state.json", unattended=True, preview=True)
            self.assertEqual(ok, allowed, message)

    def test_current_working_agent_stays_even_if_it_started_before_the_scan(self) -> None:
        rows = json.loads(self.scan.read_text())
        rows[0]["terminals"][0]["pane"] = "tab:leaf"
        tabs = FakeTabs({(None, str(self.worktree)): [
            close_tabs.AgentChange("tab:leaf", SCANNED_AT - timedelta(minutes=1), "working"),
        ]})
        ok, message = close_tabs.close_one(rows, "term_agent", tabs, self.projects, self.inbox,
                                           close_tabs.Caller(None, None, None), self.dir / "state.json")
        self.assertFalse(ok, message)
        self.assertEqual(tabs.closed, [])

    def test_disconnected_pane_with_unverifiable_pty_stays_open(self) -> None:
        rows = json.loads(self.scan.read_text())
        rows[0]["terminals"][0]["disconnected"] = True
        tabs = close_tabs.OrcaTabs("unused")
        metadata = {"handle": "term_agent", "connected": False, "writable": False,
                    "orphaned": False, "ptyId": None, "incarnationId": None}
        for facts, truncated in [({}, False), ({"verdict": "unverifiable"}, False),
                                 ({"verdict": "live", "connected": True}, False),
                                 ({"verdict": "exited", "handle": "different"}, False),
                                 ({"verdict": "exited"}, True)]:
            with (self.subTest(facts=facts, truncated=truncated), patch.object(tabs, "agent_changes", return_value=[]),
                  patch.object(close_tabs.hourly_runtime, "orca_result",
                               return_value={"terminals": [{**metadata, **facts}], "truncated": truncated}),
                  patch.object(tabs, "close") as closed,
                  patch.object(close_tabs.scan_sessions, "read_screens") as frames):
                ok, message = close_tabs.close_one(rows, "term_agent", tabs, self.projects, self.inbox,
                                                   close_tabs.Caller(None, None, None), self.dir / "state.json")
                self.assertFalse(ok, message)
                closed.assert_not_called()
                frames.assert_not_called()

    def test_a_service_coordinator_is_left_to_its_run(self) -> None:
        rows = json.loads(self.scan.read_text())
        rows[0]["terminals"][0].update(agent=None, title="Harness service coordinator: fixture")
        tabs = FakeTabs()
        ok, message = close_tabs.close_one(rows, "term_agent", tabs, self.projects, self.inbox,
                                           close_tabs.Caller(None, None, None), self.dir / "state.json")
        self.assertFalse(ok, message)
        self.assertEqual(tabs.closed, [])

    def test_coordinator_stays_open_after_the_shell_changes_its_title(self) -> None:
        scan = close_tabs.scan_sessions
        tabs = close_tabs.OrcaTabs("fixture-orca")
        for environment in (None, "macbook-pro-16"):
            with self.subTest(environment=environment):
                terms = [{"handle": handle, "title": "zsh", "worktreeId": "web", "connected": True, "lastOutputAt": 1000,
                          "preview": "$", "_environment": environment} for handle in ("term_agent", "term_shell")]
                worktrees = [{"path": str(self.worktree), "worktreeId": "web", "isMainWorktree": True, "agents": [],
                              "_environment": environment}]
                saved = scan.build_inventory(worktrees, terms, self.dir, {}, "要判断", now=4000)
                saved[0]["scanned_at"] = SCANNED_AT.isoformat()
                self.assertIn("term_agent", saved[0]["closable"])

                def run_list(orca: str, *args: str, timeout: float, env: dict[str, str] | None = None) -> dict:
                    self.assertEqual(orca, tabs.orca)
                    where = ("--environment", environment) if environment else ()
                    if args == ("orchestration", "run-current", "--from", "term_shell", "--full", *where):
                        self.assertIsNotNone(env)
                        self.assertNotIn("ORCA_TERMINAL_HANDLE", env or {})
                        self.assertNotIn("ORCA_PANE_KEY", env or {})
                        return {"run": None}
                    common = ("orchestration", "run-list", "--limit", "100", *where, "--full")
                    if args == common:
                        return {"runs": [{"id": "unbound", "coordinator_handle": None}], "nextCursor": "next"}
                    self.assertEqual(args, (*common, "--cursor", "next"))
                    return {"runs": [{"id": "run_new", "coordinator_handle": "term_agent"}], "nextCursor": None}

                with (patch.object(scan.hourly_runtime, "orca_result", side_effect=run_list) as pages,
                      patch.object(tabs, "agent_changes", return_value=[]),
                      patch.object(tabs, "close") as closed, patch.object(scan, "read_screens") as frames):
                    ok, message = close_tabs.close_one(saved, "term_agent", tabs, self.projects, self.inbox,
                                                      close_tabs.Caller(None, None, None), self.dir / "state.json")
                    self.assertFalse(ok, message)
                    self.assertIn("コーディネーター", message)
                    self.assertEqual(pages.call_count, 2)
                    closed.assert_not_called()
                    frames.assert_not_called()
                    frames.return_value = {(environment, "term_shell"): {"source": "screen", "tail": ["$"]}}
                    ok, message = close_tabs.close_one(saved, "term_shell", tabs, self.projects, self.inbox,
                                                       close_tabs.Caller(None, None, None), self.dir / "state.json")
                    self.assertTrue(ok, message)
                    closed.assert_called_once_with(environment, "term_shell")
                    self.assertEqual(pages.call_count, 3)

    def test_run_lookup_records_the_cli_error_and_keeps_the_shell(self) -> None:
        row = json.loads(self.scan.read_text())[0]
        row["terminals"][0]["agent"] = None
        tabs = close_tabs.OrcaTabs("fixture-orca")
        error = close_tabs.subprocess.CalledProcessError(1, "orca", stderr="consumer_fenced")
        incomplete = {"runs": [], "nextCursor": "next"}
        recovered = {"runs": [], "nextCursor": None}
        caller = close_tabs.Caller(None, None, None)
        with (patch.object(close_tabs.hourly_runtime, "orca_result",
                           side_effect=[incomplete, error, recovered,
                                        {"run": {"id": "run_new", "coordinator_handle": "term_previous"}}]),
              patch.object(close_tabs.scan_sessions, "read_screens",
                           return_value={(None, "term_agent"): {"source": "screen", "tail": ["$"]}}),
              patch.object(tabs, "agent_changes", return_value=[]), patch.object(tabs, "close") as closed):
            ok, message = close_tabs.close_one([row], "term_agent", tabs, self.projects, self.inbox,
                                               caller, self.dir / "state.json")
            self.assertFalse(ok, message)
            self.assertIn("consumer_fenced", message)
            fresh = close_tabs.OrcaTabs("fixture-orca")
            with patch.object(fresh, "agent_changes", return_value=[]), patch.object(fresh, "close") as next_close:
                ok, message = close_tabs.close_one([row], "term_agent", fresh, self.projects, self.inbox,
                                                   caller, self.dir / "state.json")
                self.assertFalse(ok, message)
                self.assertIn("コーディネーター", message)
                next_close.assert_not_called()
            closed.assert_not_called()

    def test_hold_registered_during_final_run_lookup_keeps_the_tab(self) -> None:
        row = json.loads(self.scan.read_text())[0]
        row["terminals"][0]["agent"] = None
        tabs = close_tabs.OrcaTabs("fixture-orca")
        holds = {}

        def lookup(orca: str, command: str, action: str, *args: str, **options: object) -> dict:
            if action == "run-list":
                return {"runs": [], "nextCursor": None}
            self.assertEqual(action, "run-current")
            holds[(None, "term_agent")] = {}
            return {"run": None}

        with (patch.object(close_tabs.hourly_runtime, "orca_result", side_effect=lookup),
              patch.object(close_tabs.scan_sessions, "active_holds", return_value=holds),
              patch.object(close_tabs.scan_sessions, "read_screens",
                           return_value={(None, "term_agent"): {"source": "screen", "tail": ["$"]}}),
              patch.object(tabs, "agent_changes", return_value=[]), patch.object(tabs, "close") as closed):
            ok, message = close_tabs.close_one([row], "term_agent", tabs, self.projects, self.inbox,
                                               close_tabs.Caller(None, None, None), self.dir / "state.json")
        self.assertFalse(ok, message)
        self.assertIn("保留中のタブ", message)
        closed.assert_not_called()

    def test_structured_session_uses_live_inventory_and_keeps_unmatched_coordinators(self) -> None:
        scan = close_tabs.scan_sessions
        page = {"runs": [{"id": "run_1", "coordinator_handle": "term_previous"}], "nextCursor": None}
        terminal = {"handle": "term_shell", "connected": True}
        inventory = {"terminals": [terminal, {"handle": "term_previous", "connected": True}], "truncated": False}
        incomplete = {"terminals": [terminal], "truncated": False}
        disconnected = {"terminals": [{**terminal, "connected": False, "verdict": "exited", "writable": False}],
                        "truncated": False}
        with (patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": "fixture-session"}),
              patch.object(scan.hourly_runtime, "orca_result", side_effect=[
                  page, inventory, page, incomplete, {"runs": [], "nextCursor": None}, disconnected]) as orca):
            self.assertIsNone(scan.coordinator_close_blocker("fixture-orca", "paired", "term_shell"))
            self.assertIn(scan.RUN_LOOKUP_FAILED,
                          scan.coordinator_close_blocker("fixture-orca", "paired", "term_shell") or "")
            self.assertIsNone(scan.coordinator_close_blocker("fixture-orca", "paired", "term_shell"))
        self.assertEqual([call.args[1:3] for call in orca.call_args_list],
                         [("orchestration", "run-list"), ("terminal", "list")] * 3)
        self.assertTrue(all("--environment" in call.args and "paired" in call.args for call in orca.call_args_list))

    def test_narrow_codex_frame_keeps_real_drafts_and_allows_the_empty_placeholder(self) -> None:
        scan = close_tabs.scan_sessions
        prompt = "› Ask Codex to do anything"
        lines = [*prompt, *"GPT-6.2-Sol xhigh · ~/orca/workspaces/app/fix"]
        frame = {"source": "screen", "tail": lines, "tailRows": [
            {"wrapped": index not in (0, len(prompt)), "trailingSpaces": 0} for index in range(len(lines))]}
        self.assertTrue(scan.composer_empty(frame, "codex"))
        self.assertTrue(scan.has_draft({**frame, "draft": "send later"}))

    def test_a_transcript_rewritten_after_the_scan_with_no_new_entry_closes(self) -> None:
        # Claude Code appends untimed bookkeeping (bridge-session, cost-state) to an idle session's transcript.
        self.write_transcript({"type": "assistant", "timestamp": "2026-10-28T01:46:42.803Z"},
                              {"type": "bridge-session", "sessionId": "6a0027d4"})
        self.touch(self.transcript, SCANNED_AT + timedelta(minutes=21))
        tabs = FakeTabs()

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (0, [(None, "term_agent")]), out)

    def test_an_idle_compaction_after_the_scan_does_not_keep_the_tab_until_the_agent_answers(self) -> None:
        # 2026-11-16: a finished lane's tab stayed for "17:08:37 会話記録 … ほか 2 件": the lines and the agent's
        # state changes Claude Code wrote compacting the idle session on its own (dacd0ab4).
        def at(seconds: float) -> str:
            return (SCANNED_AT + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")
        compaction = [
            {"type": "assistant", "timestamp": "2026-10-28T04:40:00.000Z"},
            {"type": "pr-link", "timestamp": at(96.5), "prNumber": 3784},
            {"type": "system", "subtype": "compact_boundary", "timestamp": at(96.6), "content": "Conversation compacted",
             "compactMetadata": {"trigger": "auto", "durationMs": 177702}},
            {"type": "user", "isCompactSummary": True, "timestamp": at(96.5),
             "message": {"role": "user", "content": "This session is being continued from a previous conversation"}},
            {"type": "attachment", "timestamp": at(96.7), "attachment": {"type": "file"}},
            {"type": "attachment", "timestamp": at(97.3), "attachment": {"type": "hook_additional_context"}},
            {"type": "system", "subtype": "informational", "timestamp": at(97.5),
             "content": "Compacted while idle, before the prompt cache expired"},
            {"type": "pr-link", "timestamp": at(97.6), "prNumber": 3784},
            {"type": "cost-state", "totalCostUSD": 1.0}]
        self.write_transcript(*compaction)
        self.touch(self.transcript, SCANNED_AT + timedelta(seconds=98))
        changes = [close_tabs.AgentChange("tab-agent:leaf", SCANNED_AT + timedelta(seconds=seconds)) for seconds in (97, 98)]
        tabs = FakeTabs({(None, str(self.worktree)): changes})

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (0, [(None, "term_agent")]), out)

        # 20 seconds after the compaction's last line, the agent's change is its own work again.
        tabs = FakeTabs({(None, str(self.worktree)): [
            *changes, close_tabs.AgentChange("tab-agent:leaf", SCANNED_AT + timedelta(seconds=117.6))]})

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (1, []), out)

        # The transcript names no pane: beside another agent, a change in the span may be that agent starting work.
        tabs = FakeTabs({(None, str(self.worktree)): [
            *changes, close_tabs.AgentChange("tab-other:leaf", SCANNED_AT + timedelta(seconds=97))]})

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (1, []), out)

        self.write_transcript(*compaction, {"type": "assistant", "timestamp": at(120)})
        tabs = FakeTabs({(None, str(self.worktree)): changes})

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (1, []), out)
        self.assertIn("会話記録 6a0027d4.jsonl の assistant の行", out)

    def test_a_report_the_worktree_sent_after_the_scan_keeps_its_tab(self) -> None:
        self.inbox.write_text(json.dumps({
            "ts": "2026-10-28T14:12:40+0900", "kind": "info", "worktree": "fix-login",
            "repo": "web", "host": "eotel-macbook-pro", "text": "staging に配備しました。確かめを待ちます"},
            ensure_ascii=False) + "\n")
        tabs = FakeTabs()

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual(code, 1)
        self.assertEqual(tabs.closed, [])
        self.assertIn("走査の後に動いた（", out)
        self.assertIn("info", out)

    def test_a_remote_tab_whose_agent_changed_state_after_the_scan_stays_open(self) -> None:
        rows = json.loads(self.scan.read_text())
        rows[0] |= {"environment": "mbp16", "claude": None}
        self.scan.write_text(json.dumps(rows))
        tabs = FakeTabs({("mbp16", str(self.worktree)): [SCANNED_AT + timedelta(minutes=5)]})

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (1, []))
        self.assertIn("走査の後に動いた（", out)

    def test_undelivered_promise_created_after_scan_keeps_its_destination_tab(self) -> None:
        state = self.dir / "state.json"
        state.write_text(json.dumps({"handoffs": {"h": {"to": "web/fix-login", "delivered_at": None}}}))
        tabs = FakeTabs()
        code, out = self.run_close(tabs, "term_agent")
        self.assertEqual((code, tabs.closed), (1, []))
        self.assertIn("未配信の約束", out)
        state.write_text(json.dumps({"handoffs": {"h": {"to": "web/fix-login", "delivered_at": "done"}}}))
        self.assertEqual(self.run_close(tabs, "term_agent")[0], 0)

    def test_whitespace_separated_handles_close_known_tabs_and_keep_unknown_ones(self) -> None:
        tabs = FakeTabs()
        code, out = self.run_close(tabs, "term_agent\n unknown_handle")
        self.assertEqual(code, 1)
        self.assertEqual(tabs.closed, [(None, "term_agent")])
        self.assertIn("unknown_handle: KEPT", out)
        self.assertIn("term_agent: CLOSED", out)

    def test_a_tab_with_nothing_after_the_scan_closes(self) -> None:
        self.inbox.write_text(json.dumps({"ts": "2026-10-28T13:40:00+0900", "kind": "done",
                                          "worktree": "fix-login", "repo": "web"}) + "\n")
        tabs = FakeTabs({(None, str(self.worktree)): [SCANNED_AT - timedelta(minutes=40)]})

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (0, [(None, "term_agent")]))
        self.assertIn("term_agent: CLOSED", out)

    def test_a_tab_whose_host_cannot_be_read_stays_open(self) -> None:
        class Unreachable(FakeTabs):
            def agent_changes(self, environment: str | None, path: str) -> list[datetime]:
                raise RuntimeError("Could not read Orca runtime metadata")
        tabs = Unreachable()

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (1, []))
        self.assertIn("term_agent: KEPT -> Could not read Orca runtime metadata", out)

    def test_a_transcript_written_after_the_scan_that_cannot_be_read_keeps_its_tab(self) -> None:
        self.write_transcript({"type": "assistant", "timestamp": "2026-10-28T05:12:58.000Z"})
        self.touch(self.transcript, SCANNED_AT + timedelta(minutes=12))
        self.transcript.chmod(0)
        self.addCleanup(self.transcript.chmod, 0o600)
        tabs = FakeTabs()

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (1, []))
        self.assertIn("term_agent: KEPT", out)

    def test_an_inbox_that_cannot_be_read_keeps_the_tab(self) -> None:
        self.inbox.chmod(0)
        self.addCleanup(self.inbox.chmod, 0o600)
        tabs = FakeTabs()

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (1, []))
        self.assertIn("term_agent: KEPT", out)

    def test_the_transcript_the_scan_read_is_read_again_under_another_projects_root(self) -> None:
        # The scan ran with another --claude-projects; the close command it printed does not repeat it.
        self.write_transcript({"type": "assistant", "timestamp": "2026-10-28T05:12:58.000Z"})
        self.touch(self.transcript, SCANNED_AT + timedelta(minutes=12))
        tabs = FakeTabs()
        argv = ["--from", str(self.scan), "--claude-projects", str(self.dir / "default-projects"),
                "--inbox", str(self.inbox), "term_agent"]

        with redirect_stdout(io.StringIO()) as out:
            code = close_tabs.main(argv, tabs)

        self.assertEqual((code, tabs.closed), (1, []))
        self.assertIn("走査の後に動いた（", out.getvalue())

    def test_orca_is_read_again_for_each_tab_it_closes(self) -> None:
        # A second worktree whose agent starts working while the first tab closes must not be closed with it.
        other = self.dir / "workspaces" / "fix-header"
        rows = json.loads(self.scan.read_text())
        rows.append({**rows[0], "path": str(other), "claude": None,
                     "terminals": [{"handle": "term_other", "agent": "claude", "title": "fix-header"}]})
        self.scan.write_text(json.dumps(rows))
        orca = self.dir / "orca"
        state = self.dir / "orca-state"
        before = int((SCANNED_AT - timedelta(minutes=30)).timestamp() * 1000)
        orca.write_text(f"""#!{sys.executable}
import json, sys, time
from pathlib import Path

state = Path({str(state)!r})
if sys.argv[1:3] == ["terminal", "close"]:
    state.write_text("closed")
    print(json.dumps({{"ok": True, "result": {{}}}}))
elif sys.argv[1:3] == ["terminal", "read"]:
    print(json.dumps({{"ok": True, "result": {{"source": "screen", "tail": ["────", "❯", "────"]}}}}))
elif sys.argv[1:3] == ["orchestration", "run-list"]:
    print(json.dumps({{"ok": True, "result": {{"runs": [], "nextCursor": None}}}}))
elif sys.argv[1:3] == ["orchestration", "run-current"]:
    print(json.dumps({{"ok": True, "result": {{"run": None}}}}))
else:
    other = int(time.time() * 1000) if state.exists() else {before}
    print(json.dumps({{"ok": True, "result": {{"worktrees": [
        {{"path": {str(self.worktree)!r}, "agents": [{{"stateStartedAt": {before}}}]}},
        {{"path": {str(other)!r}, "agents": [{{"stateStartedAt": other}}]}}]}}}}))
""")
        orca.chmod(0o755)
        argv = ["--from", str(self.scan), "--claude-projects", str(self.projects), "--inbox", str(self.inbox),
                "--orca", str(orca), "term_agent", "term_other"]

        with redirect_stdout(io.StringIO()) as out:
            code = close_tabs.main(argv)

        self.assertEqual(code, 1)
        self.assertIn("term_agent: CLOSED", out.getvalue())
        self.assertIn("term_other: KEPT -> 走査の後に動いた（", out.getvalue())

    def test_the_callers_own_session_in_the_worktree_does_not_keep_the_tab(self) -> None:
        # 2026-10-29: an hourly run closing the previous hourly tab of its own workspace kept it, citing the run's
        # own transcript; its own agent state and its own inbox reports move after the scan the same way.
        caller = self.transcript.with_name("75c2227b.jsonl")
        caller.write_text(json.dumps({"type": "assistant", "timestamp": "2026-10-28T05:12:58.000Z"}) + "\n")
        self.touch(caller, SCANNED_AT + timedelta(minutes=12))
        self.inbox.write_text(json.dumps({"ts": "2026-10-28T14:12:40+0900", "kind": "info", "worktree": "fix-login",
                                          "repo": "web", "handle": "term_caller"}) + "\n")
        tabs = FakeTabs({(None, str(self.worktree)): [
            close_tabs.AgentChange("tab-caller:leaf", SCANNED_AT + timedelta(minutes=5)),
            close_tabs.AgentChange("tab-agent:leaf", SCANNED_AT - timedelta(minutes=40))]})
        environment = {"CLAUDE_CODE_SESSION_ID": "75c2227b", "ORCA_PANE_KEY": "tab-caller:leaf",
                       "ORCA_TERMINAL_HANDLE": "term_caller"}

        with patch.dict(os.environ, environment):
            code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (0, [(None, "term_agent")]), out)

    def test_a_scan_saved_without_its_start_time_closes_nothing(self) -> None:
        rows = json.loads(self.scan.read_text())
        del rows[0]["scanned_at"]
        self.scan.write_text(json.dumps(rows))
        tabs = FakeTabs()

        code, out = self.run_close(tabs, "term_agent")

        self.assertEqual((code, tabs.closed), (1, []))
        self.assertIn("scanned_at", out)


if __name__ == "__main__":
    unittest.main()
