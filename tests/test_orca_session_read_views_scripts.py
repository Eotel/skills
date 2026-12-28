from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"
sys.path.insert(0, str(SCRIPTS))
import hourly_read
import scan_sessions as scan


class ReadViews(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def show(self, name: str, data: object, *args: str) -> str:
        (self.root / f"{name}.json").write_text(json.dumps(data))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(hourly_read.main(["show", name, "--dir", str(self.root), *args]), 0)
        return out.getvalue()

    def test_saved_rows_with_changes_and_filters(self) -> None:
        changes = [{"name": "ui-server-waits", "changes": {"new": ["UI-1"], "gone": ["UI-2"]}}]
        (self.root / "results.json").write_text(json.dumps(changes))
        lines = self.show("ui-server-waits", [{"key": "UI-1", "title": "client", "server": "api"}]).splitlines()
        self.assertIn("new", lines[0])
        self.assertIn("UI-2", lines[0])
        self.assertIn("api", lines[1])
        self.assertNotIn("UI-2", self.show("ui-server-waits", [], "--key", "UI-1"))
        gaps = {"gaps": [{"key": "A", "state": "open", "title": "first"}, {"key": "B", "title": "second"}]}
        self.assertIn("first", self.show("tracker-gaps", gaps, "--state", "open"))
        self.assertNotIn("second", self.show("tracker-gaps", gaps, "--key", "A"))
        portfolio = {"projects": [{"name": "app", "status": "warn", "reason": "late"}], "unmatched": []}
        self.assertIn("late", self.show("project-exceptions", portfolio))
        decisions = {"unanswered": [{"decision": "ask-A"}], "settled": [{"decision": "B", "answer": {"answer": "ok"}}]}
        self.assertIn("ask-A", self.show("unanswered", decisions))
        self.assertNotIn("ok", self.show("unanswered", decisions))
        self.assertIn("ok", self.show("unanswered", decisions, "--state", "settled"))

    def test_only_the_requested_queue_item_is_shown_in_full(self) -> None:
        reply = "a" * 180 + "end"
        data = {"rows": [{"key": "A", "kind": "返信"}],
                "queue": [{"key": "A", "status": "ready", "artifact": {"reply": reply}, "answer": "approved",
                           "presentation": {"id": "shown"}, "previous_presentations": [{"id": "prior"}]},
                          {"key": "B", "artifact": {"reply": "private"}}]}
        shown = self.show("customer-reply-candidates", data, "--key", "A")
        for value in (reply, "approved", "shown", "prior", "ready"):
            self.assertIn(value, shown)
        self.assertNotIn("private", shown)
        self.assertFalse(self.show("customer-reply-candidates", data, "--key", "A", "--state", "pending"))
        self.assertNotIn(reply, self.show("customer-reply-candidates", data))

    def test_summary_distinguishes_shell_tabs_from_running_agents(self) -> None:
        names = ("shell", "busy", "detached", "live", "done", "other")
        rows: list[dict] = [{"path": f"/w/{name}", "repo": "app", "class": "working", "terminals": [{"handle": name}]}
                            for name in names]
        rows[0].update(orca_message={"at": "2026-12-01T01:00:00Z", "text": "last\nreply"},
                       cleanup_blockers=["開いた ask id1", "保留中: time"])
        rows[-1].update(environment="remote")
        rows[3].update(claude_sessions=[{"id": "current"}])
        rows[4].update(verdict={"class": "finished"}, cleanup_blockers=["保留中: time"])
        tabs = [{"handle": name, "connected": name != "detached"} for name in names]
        screens: scan.Screens = {(None, name): {"source": "screen", "tail": ["❯"]} for name in names}
        table = {1: (0, "zsh"), 2: (1, "node /bin/codex.js")}
        running: dict[str, bool] = {}
        with patch.object(scan.rm_check, "process_table", return_value=table), \
                patch.object(scan.rm_check, "process_cwds", return_value={1: "/w/shell", 2: "/w/busy/src"}), \
                patch.object(scan.rm_check, "output_readers", return_value=set()):
            scan.worktree_processes([row["path"] for row in rows], self.root / "cpu", 0, agent_running=running)
        scan.add_inactive_tabs(rows, tabs, screens, running, "orca")
        with redirect_stdout(io.StringIO()) as out:
            scan.print_summary(rows, {})
        line, = [line for line in out.getvalue().splitlines() if "シェル" in line]
        for value in ("app/shell", "10:00", "last reply", "ask id1", "保留中"):
            self.assertIn(value, line)
        self.assertNotIn("app/busy", out.getvalue())
        self.assertNotIn("app/detached", out.getvalue())
        self.assertNotIn("app/other", out.getvalue())

    def test_missing_agent_cwd_does_not_report_a_stopped_worktree(self) -> None:
        running: dict[str, bool] = {}
        with patch.object(scan.rm_check, "process_table", return_value={1: (0, "zsh"), 2: (1, "claude")}), \
                patch.object(scan.rm_check, "process_cwds", return_value={1: "/w/app"}), \
                patch.object(scan.rm_check, "output_readers", return_value=set()):
            scan.worktree_processes(["/w/app"], self.root / "cpu", 0, agent_running=running)
        rows = [{"path": "/w/app", "class": "working", "terminals": [{"handle": "tab"}]}]
        scan.add_inactive_tabs(rows, [{"handle": "tab", "connected": True}], {}, running, "orca")
        with redirect_stdout(io.StringIO()) as out:
            scan.print_summary(rows, {})
        self.assertIn("判定できません", out.getvalue())
