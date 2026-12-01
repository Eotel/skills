"""Offline behavior tests for the lead's decision log read by hourly triage runs."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

NO_BOARD_COMPONENT = tempfile.TemporaryDirectory(prefix="triage-tests-bin-")
os.environ["ORCA_BRIEFS_BIN"] = NO_BOARD_COMPONENT.name


SCRIPT = Path(__file__).resolve().parents[1] / "orca-session-triage" / "scripts" / "lead_decisions.py"
# gh is outside this repository: answer each GraphQL query from a fixture of {"owner/name": {number: pr}} and
# log the repository it asked for; a repository missing from the fixture fails as gh does for one it cannot read.
FAKE_GH = """#!{python}
import json, os, re, sys

query = next(arg[len("query="):] for arg in sys.argv if arg.startswith("query="))
slug = "/".join(re.search(r'repository\\(owner: "([^"]+)", name: "([^"]+)"\\)', query).groups())
open(os.environ["FAKE_GH_LOG"], "a").write(slug + "\\n")
prs = json.load(open(os.environ["FAKE_GH_PRS"])).get(slug)
if prs is None:
    sys.exit("GraphQL: Could not resolve to a Repository with the name '" + slug + "'.")
print(json.dumps({{"data": {{"repository": {{
    alias: prs.get(number) for alias, number in re.findall(r"((?:pr|item)_(\\d+)):", query)}}}}}}))
"""


class LeadDecisionsTests(unittest.TestCase):
    def test_record_refuses_fused_decision_keys_without_appending(self) -> None:
        self.record("old", "Keep")
        before = self.log.read_bytes()
        result = self.run_tool("record", "--decision", "spawn:app#1 spawn:app#2",
                               "--answer-file", str(self.root / "answer.txt"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("zsh", result.stderr)
        self.assertEqual(self.log.read_bytes(), before)

    def test_recording_explicit_removal_approval_and_archive_paths(self) -> None:
        answer = self.root / "answer.txt"
        answer.write_text("閉じる。", encoding="utf-8")
        result = self.run_tool("record", "--decision", "remove:/w/clean", "--answer-file", str(answer), "--approve")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIs(json.loads(result.stdout)["removal"]["approve"], True)
        combined = self.run_tool("record", "--decision", "remove:/w/cleanup", "--answer-file", str(answer),
                                 "--approve", "--archive-path", ".notes", "--discard", ".env")
        self.assertEqual(combined.returncode, 0, combined.stderr)
        terms = json.loads(combined.stdout)["removal"]
        self.assertEqual((terms["approve"], terms["archive_path"], terms["discard"]), (True, [".notes"], [".env"]))
        archives = {"decision": "remove:/w/notes", "answer": "記録を保管", "archive_path": [".notes", "logs/data"]}
        result = self.run_tool("record-many", stdin=json.dumps(archives) + "\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)[0]["removal"]["archive_path"], [".notes", "logs/data"])
        for path in ("../outside", ".git/index", "vendor/clone/.GIT/index"):
            rejected = self.run_tool("record-many", stdin=json.dumps({**archives, "archive_path": [path]}) + "\n")
            self.assertNotEqual(rejected.returncode, 0)

    def test_nested_restore_is_recorded_as_removal_cleanup(self) -> None:
        answer = self.root / "answer.txt"
        answer.write_text("閉じる。", encoding="utf-8")
        command = ("record", "--decision", "remove:/w/cleanup", "--answer-file", str(answer), "--restore-nested")
        result = self.run_tool(*command, "local-deps/library")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.run_tool("show").stdout)[0]["removal"]["restore_nested"], ["local-deps/library"])
        for path in ("../outside", "/w/other", "local-deps/library/.git"):
            self.assertNotEqual(self.run_tool(*command, path).returncode, 0)
        result = self.run_tool("record", "--decision", "remove:app/cleanup", "--answer-file", str(answer),
                               "--restore-nested", "local-deps/library")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("absolute path", result.stderr)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log = self.root / "lead-decisions.jsonl"
        self.handed_off = self.root / "handed-off.jsonl"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH.format(python=sys.executable), encoding="utf-8")
        (bin_dir / "gh").chmod(0o755)
        self.gh_log = self.root / "gh.log"
        self.gh_prs = self.root / "prs.json"
        self.env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                    "FAKE_GH_LOG": str(self.gh_log), "FAKE_GH_PRS": str(self.gh_prs),
                    "TRIAGE_INBOX": str(self.root / "inbox.jsonl"), "TRIAGE_ASK_ANSWERS": str(self.root / "answers.jsonl")}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_tool(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), "--decisions-file", str(self.log), *args],
                              capture_output=True, text=True, input=stdin, env=self.env)

    def record(self, decision: str, answer: str) -> dict[str, str]:
        answer_file = self.root / "answer.txt"
        answer_file.write_text(answer, encoding="utf-8")
        result = self.run_tool("record", "--decision", decision, "--answer-file", str(answer_file))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_unanswered_lists_only_the_questions_the_lead_has_not_answered(self) -> None:
        self.record("remove:macbook-pro-16::/Users/eotel/orca/workspaces/x/fix", "消す")

        result = self.run_tool("unanswered", "--decision", "remove:macbook-pro-16::/Users/eotel/orca/workspaces/x/fix",
                               "--decision", "keep-uncommitted:/Users/eotel/orca/workspaces/y/z")

        self.assertEqual(result.returncode, 0, result.stderr)
        shown = json.loads(result.stdout)
        self.assertEqual([item["decision"] for item in shown["unanswered"]],
                         ["keep-uncommitted:/Users/eotel/orca/workspaces/y/z"])
        self.assertEqual([item["decision"] for item in shown["settled"]],
                         ["remove:macbook-pro-16::/Users/eotel/orca/workspaces/x/fix"])

    def test_a_later_answer_wins_and_earlier_lines_stay_as_written(self) -> None:
        self.record("merge:Eotel/skills#80", "待つ")
        first_line = self.log.read_text(encoding="utf-8").splitlines()[0]
        self.record("merge:Eotel/skills#80", "merge する")

        result = self.run_tool("show")

        self.assertEqual(result.returncode, 0, result.stderr)
        shown = json.loads(result.stdout)
        self.assertEqual([(item["decision"], item["answer"]) for item in shown],
                         [("merge:Eotel/skills#80", "merge する")])
        self.assertEqual(self.log.read_text(encoding="utf-8").splitlines()[0], first_line)

    def test_unanswered_and_match_find_the_inbox_answer_to_an_implicit_key(self) -> None:
        ask_id = "a1234567-1234-4567-8888-123456789abc"
        key = "answer:app/lane::a1234567"
        Path(self.env["TRIAGE_INBOX"]).write_text(json.dumps({
            "id": ask_id, "kind": "ask", "repo": "app", "worktree": "lane", "text": "次の配備先は？",
            "ts": "2026-11-25T01:00:00Z"}) + "\n")
        Path(self.env["TRIAGE_ASK_ANSWERS"]).write_text(json.dumps({
            "id": ask_id, "ts": "2026-11-25T02:00:00Z", "how": "inbox_read.py answered",
            "note": "検証環境に配備する"}) + "\n")
        self.handed_off.write_text(json.dumps({"decision": key, "handed_off_at": "2026-11-25T01:30:00Z"}) + "\n")
        unresolved = self.run_tool("unanswered", "--handed-off-file", str(self.handed_off), "--decision", key,
                                   "--state-file", str(self.root / "state.json"), "--orca", "false")
        self.assertEqual(unresolved.returncode, 0, unresolved.stderr)
        result = json.loads(unresolved.stdout)
        self.assertEqual(result["unanswered"], [])
        self.assertEqual(result["settled"][0]["answer"]["note"], "検証環境に配備する")
        found = self.run_tool("show", "--match", "配備先", "--json")
        self.assertEqual(found.returncode, 0, found.stderr)
        [answer] = json.loads(found.stdout)
        self.assertEqual((answer["ask_id"], answer["decided_at"], answer["answer"]),
                         (ask_id, "2026-11-25T02:00:00Z", "検証環境に配備する"))

    def test_summary_lists_open_keys_without_dumping_settled_answers(self) -> None:
        self.record("remove:/w/done", "回答の長い本文" * 100)
        result = self.run_tool("unanswered", "--decision", "remove:/w/done",
                               "--decision", "ask:/w/waiting", "--summary")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ask:/w/waiting", result.stdout)
        self.assertIn("settled: 1", result.stdout)
        self.assertNotIn("回答の長い本文", result.stdout)
        self.assertEqual(len(result.stdout.splitlines()), 2)

    def test_show_history_prints_the_answers_a_later_record_replaced_with_their_times(self) -> None:
        # 2026-11-06: show --match montly printed only 「中継済み」, hiding the answer recorded before it.
        self.run_tool("record-many", stdin="".join(json.dumps(line, ensure_ascii=False) + "\n" for line in [
            {"decision": "ask:montly-report::spare-24man", "answer": "1,000 万円のまま",
             "decided_at": "2026-11-05T12:21:00+09:00"},
            {"decision": "ask:montly-report::spare-24man", "answer": "中継済み（12:2x send montly-report）",
             "decided_at": "2026-11-05T04:16:40+00:00"}]))

        lines = self.run_tool("show", "--match", "montly", "--history")
        shown = self.run_tool("show", "--history")

        self.assertEqual(lines.stdout.splitlines(), [
            "2026-11-05T13:16:40+09:00 ask:montly-report::spare-24man  中継済み（12:2x send montly-report）",
            "2026-11-05T12:21:00+09:00 ask:montly-report::spare-24man 置き換え済み  1,000 万円のまま"])
        self.assertEqual([(item["answer"], [(earlier["decided_at"], earlier["answer"]) for earlier in item["replaced"]])
                          for item in json.loads(shown.stdout)],
                         [("中継済み（12:2x send montly-report）", [("2026-11-05T12:21:00+09:00", "1,000 万円のまま")])])

    def test_recording_a_delivery_note_over_an_answer_warns_and_still_records_it(self) -> None:
        self.record("ask:montly-report::spare-24man", "1,000 万円のまま")
        self.record("merge:Eotel/skills#80", "待つ")
        relayed = self.root / "relayed.txt"
        relayed.write_text("中継済み（12:2x send montly-report）", encoding="utf-8")

        single = self.run_tool("record", "--decision", "ask:montly-report::spare-24man", "--answer-file", str(relayed))
        many = self.run_tool("record-many", stdin="".join(json.dumps(line, ensure_ascii=False) + "\n" for line in [
            {"decision": "ask:montly-report::spare-24man", "answer": "中継済み"},
            {"decision": "merge:Eotel/skills#80", "answer": "merge する"}]))

        for result in (single, many):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
            self.assertIn("ask:montly-report::spare-24man", result.stderr)
            self.assertIn("1,000 万円のまま", result.stderr)
        self.assertEqual(len(self.log.read_text(encoding="utf-8").splitlines()), 5)

    def test_an_answer_on_an_asana_item_keeps_the_value_it_puts_there(self) -> None:
        # An answer that moved 担当 in words only could not be compared with Asana, which kept the old assignee for days.
        assignee, complete = "asana:assignee:acme/app#12", "asana:complete:acme/app#12"
        answer_file = self.root / "answer.txt"
        answer_file.write_text("未完了のまま", encoding="utf-8")

        many = self.run_tool("record-many", stdin=json.dumps(
            {"decision": assignee, "answer": "担当を reviewer に", "value": "1200000000000001"}, ensure_ascii=False))
        single = self.run_tool("record", "--decision", complete, "--answer-file", str(answer_file), "--value", "false")

        for result in (many, single):
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([(item["decision"], item["value"]) for item in json.loads(self.run_tool("show").stdout)],
                         [(assignee, "1200000000000001"), (complete, False)])

    def test_a_value_its_item_cannot_hold_writes_nothing(self) -> None:
        for line, reason in (({"decision": "asana:complete:o/r#1", "answer": "完了", "value": "done"}, "true or false"),
                             ({"decision": "asana:assignee:o/r#1", "answer": "reviewer に", "value": "reviewer-login"},
                              "Asana user gid"),
                             ({"decision": "merge:o/r#1", "answer": "merge する", "value": "yes"}, "asana:<item>")):
            with self.subTest(line=line):
                result = self.run_tool("record-many", stdin=json.dumps(line, ensure_ascii=False))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertFalse(self.log.exists())

    def test_a_removal_answer_keeps_its_condition_and_cleanup_and_other_keys_refuse_them(self) -> None:
        # 2026-11-18: 「merge させてから消す」 and 「.env は捨て、compose project と volume も消す」 were only words.
        url = "https://github.com/acme/app/pull/6"
        answer_file = self.root / "answer.txt"
        answer_file.write_text("担当に PR を merge させてから消す", encoding="utf-8")

        single = self.run_tool("record", "--decision", "remove:local::/w/docs", "--answer-file", str(answer_file),
                               "--after", f"pr-merged:{url}")
        many = self.run_tool("record-many", stdin=json.dumps(
            {"decision": "remove:local::/w/group", "answer": "消してよい（.env は捨て、compose project と volume も消す）",
             "discard": [".env"], "compose_down": True}, ensure_ascii=False))

        for result in (single, many):
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([(item["decision"], item["removal"]) for item in json.loads(self.run_tool("show").stdout)],
                         [("remove:local::/w/docs", {"after": f"pr-merged:{url}", "discard": [], "compose_down": False}),
                          ("remove:local::/w/group", {"after": None, "discard": [".env"], "compose_down": True})])
        written = self.log.read_text(encoding="utf-8")
        for line, reason in (({"decision": "merge:acme/app#6", "answer": "消す", "compose_down": True}, "remove:"),
                             ({"decision": "remove:/w/x", "answer": "消す", "after": "merged:acme/app#6"}, "pr-merged:"),
                             ({"decision": "remove:/w/x", "answer": "消す", "discard": ["../main/.env"]}, "inside"),
                             ({"decision": "remove:/w/x", "answer": "消す", "discard": ["/w/x/.env"]}, "inside")):
            with self.subTest(line=line):
                result = self.run_tool("record-many", stdin=json.dumps(line, ensure_ascii=False))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertEqual(self.log.read_text(encoding="utf-8"), written)

    def test_discard_in_prose_requires_an_explicit_path(self) -> None:
        answer = self.root / "discard.txt"
        answer.write_text("nvim.log を捨てて消す", encoding="utf-8")
        command = ("record", "--decision", "remove:/w/lane", "--answer-file", str(answer))
        declined = self.run_tool(*command)
        self.assertEqual(declined.returncode, 1, declined.stderr)
        self.assertIn("--discard nvim.log", declined.stderr)
        self.assertFalse(self.log.exists())
        accepted = self.run_tool(*command, "--discard", "nvim.log")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(json.loads(accepted.stdout)["removal"]["discard"], ["nvim.log"])

    def test_an_empty_answer_is_refused_and_nothing_is_written(self) -> None:
        answer_file = self.root / "empty.txt"
        answer_file.write_text("  \n", encoding="utf-8")

        result = self.run_tool("record", "--decision", "merge:Eotel/skills#80", "--answer-file", str(answer_file))

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.log.exists())

    def test_a_damaged_line_is_reported_instead_of_hiding_an_answer(self) -> None:
        self.record("merge:Eotel/skills#80", "merge する")
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write("{not json\n")

        result = self.run_tool("unanswered", "--decision", "merge:Eotel/skills#80")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(":2", result.stderr)


    def test_unanswered_without_keys_lists_every_handed_off_key_with_its_prs(self) -> None:
        self.handed_off.write_text("".join(json.dumps(row) + "\n" for row in [
            {"decision": "merge:Eotel/orca-board#12+#14", "handed_off_at": "2026-10-27T01:00:00+00:00"},
            {"decision": "remove:mac::/w/a", "handed_off_at": "2026-10-27T01:00:00+00:00"},
            {"decision": "spawn:acme/web#6303::review-fix", "handed_off_at": "2026-10-27T02:00:00+00:00"},
            {"decision": "merge:Eotel/orca-board#12+#14", "handed_off_at": "2026-10-28T01:00:00+00:00"},
            {"decision": "keep-uncommitted:/w/b", "handed_off_at": "2026-10-28T01:00:00+00:00"}]))
        self.record("remove:mac::/w/a", "消す")
        self.gh_prs.write_text(json.dumps({"Eotel/orca-board": {
            "12": {"__typename": "PullRequest", "state": "MERGED", "updatedAt": "2026-10-28T02:00:00Z"},
            "14": {"__typename": "PullRequest", "state": "OPEN", "updatedAt": "2026-10-27T23:00:00Z"}}}))

        result = self.run_tool("unanswered", "--handed-off-file", str(self.handed_off))

        self.assertEqual(result.returncode, 0, result.stderr)
        shown = json.loads(result.stdout)
        self.assertEqual([item["decision"] for item in shown["settled"]], ["remove:mac::/w/a"])
        self.assertEqual(shown["unanswered"], [
            {"decision": "merge:Eotel/orca-board#12+#14", "handed_off_at": "2026-10-28T01:00:00+00:00",
             "first_handed_off_at": "2026-10-27T01:00:00+00:00", "handoff_count": 2,
             "reports": {"before": [], "after": []}, "prs": [
                {"repo": "Eotel/orca-board", "number": 12, "type": "pr", "state": "MERGED", "updatedAt": "2026-10-28T02:00:00Z",
                 "updated_after_handoff": True},
                {"repo": "Eotel/orca-board", "number": 14, "type": "pr", "state": "OPEN", "updatedAt": "2026-10-27T23:00:00Z",
                 "updated_after_handoff": False}]},
            {"decision": "spawn:acme/web#6303::review-fix", "handed_off_at": "2026-10-27T02:00:00+00:00",
             "first_handed_off_at": "2026-10-27T02:00:00+00:00", "handoff_count": 1,
             "reports": {"before": [], "after": []}, "prs": [{"repo": "acme/web", "number": 6303, "type": None, "state": None, "updatedAt": None,
                      "updated_after_handoff": None}]},
            {"decision": "keep-uncommitted:/w/b", "handed_off_at": "2026-10-28T01:00:00+00:00",
             "first_handed_off_at": "2026-10-28T01:00:00+00:00", "handoff_count": 1, "prs": []}])
        self.assertIn("acme/web", result.stderr)
        self.assertEqual(sorted(self.gh_log.read_text().split()), ["Eotel/orca-board", "acme/web"])

    def test_record_many_checks_every_line_before_writing_any(self) -> None:
        lines = [{"decision": "merge:Eotel/skills#80", "answer": "merge する"},
                 {"decision": "remove:mac::/w/a", "answer": "消す", "note": "?"},
                 {"decision": "merge:Eotel/skills#81", "answer": "待つ", "decided_at": "2026-10-27T10:00:00"},
                 {"decision": " ", "answer": "空の鍵"}]
        answers = self.root / "answers.jsonl"
        answers.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")

        refused = self.run_tool("record-many", "--file", str(answers))

        self.assertEqual(refused.returncode, 1)
        self.assertEqual(sorted({int(number) for number in re.findall(r"line (\d+)", refused.stderr)}), [2, 3, 4])
        self.assertFalse(self.log.exists())

        recorded = self.run_tool("record-many", stdin=json.dumps(lines[0], ensure_ascii=False) + "\n"
                                 + json.dumps({**lines[2], "decided_at": "2026-10-27T10:00:00+09:00"}) + "\n")

        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.assertEqual([item["decision"] for item in json.loads(recorded.stdout)],
                         ["merge:Eotel/skills#80", "merge:Eotel/skills#81"])
        shown = {item["decision"]: item for item in json.loads(self.run_tool("show").stdout)}
        self.assertEqual(shown["merge:Eotel/skills#80"]["answer"], "merge する")
        self.assertEqual(shown["merge:Eotel/skills#81"]["decided_at"], "2026-10-27T10:00:00+09:00")

    def test_answered_at_in_an_answer_becomes_its_recorded_time_in_jst(self) -> None:
        answer_file = self.root / "answer.txt"
        answer_file.write_text("答え「担当に渡す」（定時のタブの AskUserQuestion、{answered_at}）",
                               encoding="utf-8")
        braces = "URL は /ui/{system}/xxx/、@{u}..HEAD、terraform/{devel,stage,prod}/、${each.key}、{\"note\": \"x\"}"

        single = self.run_tool("record", "--decision", "assign:backlog:DEMO-378::hand-off",
                               "--answer-file", str(answer_file), "--decided-at", "2026-11-16T08:18:30+00:00")
        many = self.run_tool("record-many", stdin=json.dumps(
            {"decision": "merge:Eotel/skills#80", "answer": f"{{answered_at}} に merge してよいと答えた。{braces}",
             "decided_at": "2026-11-16T17:19:00+09:00"}, ensure_ascii=False))

        for result in (single, many):
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["answer"] for item in json.loads(self.run_tool("show").stdout)], [
            "答え「担当に渡す」（定時のタブの AskUserQuestion、17:18）",
            f"17:19 に merge してよいと答えた。{braces}"])

    def test_an_answer_with_a_placeholder_left_unfilled_writes_nothing(self) -> None:
        answer_file = self.root / "answer.txt"
        answer_file.write_text("答え（{decided_at}）: merge する", encoding="utf-8")

        single = self.run_tool("record", "--decision", "merge:Eotel/skills#80", "--answer-file", str(answer_file))
        many = self.run_tool("record-many", stdin="".join(json.dumps(line, ensure_ascii=False) + "\n" for line in [
            {"decision": "merge:Eotel/skills#80", "answer": "{answered_at} に merge する"},
            {"decision": "merge:Eotel/skills#81", "answer": "待つ（{asked_at} の問い）"}]))

        self.assertEqual(single.returncode, 1)
        self.assertIn("{decided_at}", single.stderr)
        self.assertEqual(many.returncode, 1)
        self.assertRegex(many.stderr, r"line 2: .*\{asked_at\}")
        self.assertNotIn("line 1", many.stderr)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
