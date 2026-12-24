from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"
sys.path.insert(0, str(SCRIPTS))
import backlog_turn
import handoff

RULES = """
DEVELOPER, OFFICE = 1, 2
class Undecided(ValueError): pass
def recipient_roles(): return {DEVELOPER: "developer", OFFICE: "business"}
def contacted_status(project, statuses): return statuses[1]
def handoff_status(project, statuses, assignee, reporter, roles):
    if assignee["id"] not in roles: raise Undecided("役割が所属一覧にありません")
    return statuses[0] if roles[assignee["id"]] == "developer" else statuses[1]
"""
STATUSES = [{"id": 2, "name": "処理中"}, {"id": 9, "name": "連絡済"}]


class BacklogTurnTests(unittest.TestCase):
    def test_a_handoff_cannot_ask_to_mark_a_developer_turn_as_contacted(self) -> None:
        def read(endpoint: str, _deadline: float, _expected: type) -> object:
            if endpoint.endswith("/statuses"):
                return STATUSES
            assignee = {"DEMO-1": 1, "DEMO-2": 2, "DEMO-3": 3}[
                endpoint.rpartition("/")[2]
            ]
            return {
                "assignee": {"id": assignee, "name": f"担当 {assignee}"},
                "createdUser": {"id": 7},
                "projectId": 5,
            }

        def send(root: Path, body: str) -> tuple[int, str]:
            path = root / "body.md"
            path.write_text(body, encoding="utf-8")
            with (
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as err,
                patch(
                    "subprocess.run",
                    side_effect=lambda *a, **k: handoff.subprocess.CompletedProcess(
                        [], 0
                    ),
                ),
            ):
                code = handoff.main(
                    [
                        "send",
                        "--state-file",
                        str(root / "state.json"),
                        "--claude-projects",
                        str(root / "projects"),
                        "--inbox",
                        str(root / "inbox.jsonl"),
                        "--body-file",
                        str(path),
                        "--since",
                        "0",
                        "--decisions-file",
                        str(root / "decisions.jsonl"),
                        "--handed-off-file",
                        str(root / "handed.jsonl"),
                        "--handoffs-dir",
                        str(root / "handoffs"),
                        "--notify",
                        "fake-notify",
                    ]
                )
            return code, err.getvalue()

        change = "{}: 投稿済みです。状態は「処理中」のままです。「連絡済」に変更してください。"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "inbox.jsonl").touch()
            rules = root / "handoff_status.py"
            rules.write_text(RULES, encoding="utf-8")
            with (
                patch.object(backlog_turn, "RULES", rules),
                patch.object(backlog_turn, "read_backlog", read),
            ):
                code, error = send(
                    root, f"1. {change.format('DEMO-1')}\n2. {change.format('DEMO-2')}"
                )
                self.assertEqual(code, 1)
                self.assertIn("DEMO-1", error)
                self.assertIn("処理中", error)
                self.assertNotIn("DEMO-2", error)
                self.assertIn("所属一覧", send(root, change.format("DEMO-3"))[1])
                self.assertEqual(send(root, change.format("DEMO-2"))[0], 0)
                for refused in (
                    "次の課題を「連絡済」に変更してください: DEMO-1",
                    "DEMO-1: 「連絡済」に変更するため、対応をお願いします。",
                ):
                    self.assertEqual(send(root, refused)[0], 1, refused)
                for allowed in (
                    "変更しないでください",
                    "変更しました",
                    "変更する必要はありません",
                    "変更してはいけません",
                ):
                    self.assertEqual(
                        send(root, f"DEMO-1: 「連絡済」に{allowed}。")[0], 0, allowed
                    )
            with patch.object(backlog_turn, "RULES", root / "missing.py"):
                self.assertEqual(send(root, change.format("DEMO-2"))[0], 1)


if __name__ == "__main__":
    unittest.main()
