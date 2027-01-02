"""Behavior checks for waiting reports, shared answers, and duplicate question guards."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest

NO_BOARD_COMPONENT = tempfile.TemporaryDirectory(prefix="triage-tests-bin-")
os.environ["ORCA_BRIEFS_BIN"] = NO_BOARD_COMPONENT.name



SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"


class AskStateTests(unittest.TestCase):
    ASK = "a1234567-1234-4567-8888-123456789abc"
    AT = "2026-11-14T09:01:00+00:00"
    KEY = f"answer:worker::{ASK}"

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "hourly-state.json"
        self.log = self.root / "lead.jsonl"
        self.handed = self.root / "handed.jsonl"
        self.inbox = self.root / "inbox.jsonl"
        self.answers = self.root / "answers.jsonl"
        self.claims = self.root / "claims.jsonl"
        self.env = {**os.environ, "TRIAGE_INBOX": str(self.inbox), "TRIAGE_ASK_ANSWERS": str(self.answers),
                    "TRIAGE_ASK_CLAIMS": str(self.claims), "TRIAGE_HOURLY_STATE": str(self.state),
                    "TRIAGE_STATE_DIR": str(self.root), "TRIAGE_LEAD_DECISIONS": str(self.log),
                    "TRIAGE_HANDED_OFF": str(self.handed), "ORCA_SESSION_TRIAGE_SCRIPTS": str(SCRIPTS),
                    "ORCA_WORKTREE_PATH": "/w/hourly", "ORCA_WORKTREE_ID": "repo::/w/hourly",
                    "ORCA_PANE_KEY": "", "CLAUDE_CODE_SESSION_ID": "hourly-session"}
        self.env.pop("CODEX_THREAD_ID", None)
        self.question = {"question": "公開しますか？", "header": "公開", "multiSelect": False,
                         "options": [{"label": "公開する", "description": "公開する"},
                                     {"label": "待つ", "description": "待つ"}]}
        self.write_lines(self.inbox, [{"id": self.ASK, "ts": "2026-11-14T09:00:00Z", "kind": "ask",
                                      "worktree": "worker", "text": "公開しますか？", "questions": [self.question]}])

    def write_lines(self, path: Path, items: list[dict]) -> None:
        path.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items))

    def run_tool(self, script: str, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPTS / script), *args], env=self.env,
                              input=stdin, text=True, capture_output=True, timeout=30)

    def ask(self, *, key: str | None = None, covers: list[str] | None = None) -> dict:
        item = {"row": "/w/worker", "decision": key or "publish", "final_message": "公開しますか？",
                "question": "公開しますか？", "header": "公開", "asked_at": self.AT,
                "covers": covers if covers is not None else [self.KEY]}
        result = self.run_tool("hourly_state.py", "asked-many", "--no-comment", stdin=json.dumps(item))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)[0]

    def test_recording_an_answer_stays_quick_with_a_large_inbox_and_question_history(self) -> None:
        asks = [{"id": f"{number:08x}-1234-4567-8888-123456789abc", "ts": "2026-11-14T09:00:00Z", "kind": "ask",
                 "worktree": "worker", "text": "公開しますか？"} for number in range(30_000)]
        with self.inbox.open("a") as stream:
            stream.writelines(json.dumps(item, ensure_ascii=False) + "\n" for item in asks)
        self.state.write_text(json.dumps({"version": 1, "left": {}, "handoffs": {}, "questions": {
            str(number): {"row": "/w/worker", "decision": f"answer:worker::{item['id']}", "covers": [], "answer": "公開する",
                          "answered_at": self.AT, "asked_at": self.AT, "question": "公開しますか？"}
            for number, item in enumerate(asks[:3_000])}}))
        code = (f"import resource, answer_sync; answer_sync.record([{self.ASK!r}], '公開する', 'send'); "
                "print(resource.getrusage(resource.RUSAGE_SELF).ru_utime)")
        result = subprocess.run([sys.executable, "-c", code], env={**self.env, "PYTHONPATH": str(SCRIPTS)},
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(float(result.stdout), 10)
        saved = [json.loads(line) for line in self.answers.read_text().splitlines()]
        self.assertEqual([(item["id"], item["note"], item["how"]) for item in saved], [(self.ASK, "公開する", "send")])

    def test_questions_and_claim_accept_multiple_ask_ids(self) -> None:
        other = "b8765432-1234-4567-8888-123456789abc"
        first = json.loads(self.inbox.read_text())
        self.write_lines(self.inbox, [first, {**first, "id": other}])
        for flags in (["--id", f"{other[:8]},{self.ASK[:8]}"],
                      ["--id", other[:8], "--id", self.ASK[:8]]):
            result = self.run_tool("inbox_read.py", "questions", *flags)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([json.loads(line)["items"][0]["id"] for line in result.stdout.splitlines()],
                             [f"{other}:1", f"{self.ASK}:1"])
        claimed = self.run_tool("inbox_read.py", "claim", self.ASK[:8], other[:8], "--by", "/w/hourly")
        self.assertEqual(claimed.returncode, 0, claimed.stderr)
        self.assertEqual(self.claimed(), [(self.ASK, "/w/hourly"), (other, "/w/hourly")])

    def test_both_question_recording_commands_refuse_an_ask_claimed_elsewhere(self) -> None:
        self.write_lines(self.claims, [{"id": f"{self.ASK}:1", "by": "/w/lead", "ts": self.AT}])
        item = {"row": "/w/worker", "decision": self.KEY, "final_message": "公開しますか？",
                "question": "公開しますか？"}
        text = self.root / "question.txt"
        text.write_text(item["question"])
        commands = [
            (("asked-many", "--no-comment"), json.dumps(item)),
            (("asked", "--no-comment", "--row", item["row"], "--decision", self.KEY,
              "--final-message-file", str(text), "--question-file", str(text)), None),
        ]
        for args, stdin in commands:
            with self.subTest(command=args[0]):
                result = self.run_tool("hourly_state.py", *args, stdin=stdin)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("/w/lead", result.stderr)
                self.assertIn(self.ASK, result.stderr)
                self.assertFalse(self.state.exists())

    def test_open_asks_explains_a_partial_claim_and_an_answered_question(self) -> None:
        second = {**self.question, "header": "日付", "question": "日付を変更しますか？"}
        self.write_lines(self.inbox, [{"id": self.ASK, "ts": self.AT, "kind": "ask",
                                      "worktree": "worker", "questions": [self.question, second, self.question]}])
        self.write_lines(self.answers, [{"id": f"{self.ASK}:1", "ts": self.AT, "how": "send", "note": "公開する"}])
        self.write_lines(self.claims, [{"id": f"{self.ASK}:2", "by": "/w/lead", "ts": self.AT}])
        shown = self.run_tool("inbox_read.py", "open-asks", "--json", "--orca", "false")
        [ask] = json.loads(shown.stdout)
        self.assertEqual(ask["answered_questions"], [1])
        self.assertEqual(ask["open_questions"][0]["claimed"], {"by": "/w/lead", "at": self.AT})
        line = self.run_tool("inbox_read.py", "open-asks", "--orca", "false")
        self.assertIn("Q1 回答済み", line.stdout)
        self.assertIn("Q2 伺い中 /w/lead", line.stdout)

    def test_hourly_waiting_list_and_claim_respect_confirmed_partial_delivery_failure(self) -> None:
        ask = json.loads(self.inbox.read_text())
        whole = "b1234567-1234-4567-8888-123456789abc"
        partial = f"{self.ASK}:1"
        second = {**self.question, "question": "並び順を変更しますか？"}
        wording = "修正を続けてください。"
        board = self.root / "board.sqlite3"
        self.env["ORCA_BOARD_DB"] = str(board)
        notices = {ref: f"ボードで {lane} の伺いへの回答を送信できませんでした。\nask {ref}\n{wording}"
                   for ref, lane in ((partial, "worker"), (whole, "other"))}
        with closing(sqlite3.connect(board)) as db, db:
            db.execute("CREATE TABLE ask_answer_delivery (lane, ask_ids, message, received_at, status, result, review)")
            db.executemany("INSERT INTO ask_answer_delivery VALUES (?, ?, ?, ?, 'failed', ?, NULL)",
                           [(lane, ref, wording, self.AT, json.dumps({"notify_text": notices[ref]}))
                            for ref, lane in ((partial, "worker"), (whole, "other"))])
        self.write_lines(self.inbox, [{**ask, "questions": [self.question, second]},
                                     {**ask, "id": whole, "worktree": "other"},
                                     *({"kind": "info", "step": "board-answer", "text": notice}
                                       for notice in notices.values())])
        scan = self.root / "scan.json"
        scan.write_text(json.dumps([{"path": f"/w/{lane}", "repo": "", "class": "waiting",
                                     "claude": {"final_text": ask["text"], "final_at": ask["ts"]}}
                                    for lane in ("worker", "other")]))
        stale = self.root / "stale.json"
        report = self.root / "waiting.md"
        listed = self.run_tool("hourly_state.py", "stale-asks", "--from", str(scan), "--out", str(stale),
                               "--verdicts", str(self.root / "no-verdicts"), "--claude-projects", str(self.root / "projects"))
        self.assertEqual(listed.returncode, 0, listed.stderr)
        items = json.loads(stale.read_text())
        self.assertCountEqual([row["state"] for row in items], ["undelivered_board_answer"] * 2 + ["unanswered"])
        [open_question] = [row for row in items if row["state"] == "unanswered"]
        self.assertEqual(open_question["ask"]["question_numbers"], [2])
        rendered = self.run_tool("hourly_state.py", "waiting-list", "--from", str(stale), "--out", str(report))
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertIn("回答済み・未配信 2 件", rendered.stdout)
        self.assertIn("未提示 1 件", rendered.stdout)
        resend = f"send worker --ask {partial} --decision-from-board"
        self.assertIn(resend, report.read_text())

        for kind, key in (("handed-off", f"answer:other::{whole}"), ("asked-many", f"answer:other::{whole}"),
                          ("presented", whole), ("presented-with-owner", partial), ("presented-mixed", self.ASK)):
            with self.subTest(kind=kind):
                self.state.unlink(missing_ok=True)
                self.handed.unlink(missing_ok=True)
                if kind == "handed-off":
                    self.write_lines(self.handed, [{"decision": key, "ask_id": whole, "handed_off_at": self.AT}])
                elif kind == "asked-many":
                    registered = self.run_tool("hourly_state.py", "asked-many", "--no-comment", stdin=json.dumps({
                        "row": "/w/other", "decision": key, "final_message": ask["text"], "question": ask["text"],
                        "header": self.question["header"], "asked_at": self.AT,
                    }))
                    self.assertEqual(registered.returncode, 0, registered.stderr)
                else:
                    owner = ("--owner", "/w/worker") if kind == "presented-with-owner" else ()
                    registered = self.run_tool("hourly_state.py", "presented", "--key", key, "--since", self.AT, *owner)
                    self.assertEqual(registered.returncode, 0, registered.stderr)
                listed = self.run_tool("hourly_state.py", "stale-asks", "--from", str(scan), "--out", str(stale),
                                       "--verdicts", str(self.root / "no-verdicts"), "--claude-projects", str(self.root / "projects"))
                self.assertEqual(listed.returncode, 0, listed.stderr)
                items = json.loads(stale.read_text())
                expected = "提示済み・未回答" if kind == "presented-mixed" else "unanswered"
                self.assertCountEqual([row["state"] for row in items],
                                      ["undelivered_board_answer"] * 2 + [expected])
                [pending] = [row for row in items if row["state"] == expected]
                self.assertEqual(pending["ask"]["question_numbers"], [2])
                self.assertEqual(pending["question"], second["question"])
        self.state.unlink(missing_ok=True)
        self.handed.unlink(missing_ok=True)

        blocked = self.run_tool("inbox_read.py", "claim", partial, self.ASK, "--by", "/w/hourly")
        self.assertEqual(blocked.returncode, 1, blocked.stdout)
        self.assertIn(resend, blocked.stderr)
        self.assertFalse(self.claims.exists())
        self.hourly_automation()
        hook = self.run_tool("stop_check.py", stdin=json.dumps({
            "cwd": "/w/hourly", "session_id": "hourly-session", "tool_use_id": "toolu_402",
            "tool_name": "AskUserQuestion", "hook_event_name": "PreToolUse",
            "tool_input": {"questions": [{**self.question, "question": f"ask {partial} 公開しますか？"}]},
        }))
        self.assertIn(resend, hook.stdout)
        self.assertFalse(self.claims.exists())
        allowed = self.run_tool("inbox_read.py", "claim", f"{self.ASK}:2", "--by", "/w/hourly")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(self.claimed(), [(f"{self.ASK}:2", "/w/hourly")])

    def test_open_asks_separates_confirmed_delivery_failures(self) -> None:
        board = self.root / "board.sqlite3"
        self.env["ORCA_BOARD_DB"] = str(board)
        ids = [f"{number:08x}-1234-4567-8888-123456789abc" for number in range(10, 16)]
        partial, unknown, delivered, closed, failed, unreported = ids
        outcomes = ["failed", "unknown", "delivered", "failed", "failed", "failed"]
        reports = [{"id": ask, "kind": "ask", "worktree": "worker", "ts": self.AT,
                    "waits_on": "三浦さん",
                    "questions": [self.question, {**self.question, "question": "日付を変えますか？"}]
                    if ask == partial else [self.question]} for ask in ids]
        rows = []
        wording = "修正を続ける\n確認事項を報告する"
        for ask, status in zip(ids, outcomes, strict=True):
            ref = f"{ask}:1" if ask == partial else ask
            subject = {"failed": "を送信できませんでした", "unknown": "は到達未確認です",
                       "delivered": "を送信しましたが利用上限に達しました"}[status]
            notice = f"ボードで worker の伺いへの回答{subject}。\nask {ref}\n{wording}"
            if ask != unreported:
                reports.append({"kind": "info", "step": "board-answer", "text": notice})
            rows.append(("worker", ref, wording, self.AT, status, json.dumps({"notify_text": notice})))
        with closing(sqlite3.connect(board)) as db, db:
            db.execute("CREATE TABLE ask_answer_delivery (lane, ask_ids, message, received_at, status, result, review)")
            db.executemany("INSERT INTO ask_answer_delivery VALUES (?, ?, ?, ?, ?, ?, NULL)", rows)
        self.write_lines(self.inbox, reports)
        settled = [{"id": closed, "ts": self.AT, "how": "inbox_read.py answered"},
                   {"id": delivered, "ts": self.AT, "how": "send"}]
        self.write_lines(self.answers, settled)

        opened = self.run_tool("inbox_read.py", "open-asks", "--json", "--orca", "false")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual({row["id"]: [part["number"] for part in row["open_questions"]]
                          for row in json.loads(opened.stdout)}, {partial: [2], unknown: [1], unreported: [1]})
        pending = self.run_tool("inbox_read.py", "open-asks", "--undelivered", "--json", "--orca", "false")
        self.assertEqual(pending.returncode, 0, pending.stderr)
        self.assertCountEqual(json.loads(pending.stdout), [
            {"asks": [ref], "answer": wording, "command": f"send worker --ask {ref} --decision-from-board"}
            for ref in (f"{partial}:1", failed)
        ])
        lines = self.python("import customer_reply_queue as queue; "
                            "print(*queue.miura_ask_lines(frozenset()), sep='\\n')").stdout
        self.assertNotIn(failed[:8], lines)
        self.assertIn(f"{partial[:8]}` worker", lines)
        self.assertIn("日付を変えますか？", lines)
        self.assertIn(unknown[:8], lines)

        cursor = self.root / "read-offset"
        cursor.write_text(str(self.inbox.stat().st_size))
        self.env["TRIAGE_READ_OFFSET"] = str(cursor)
        reminder = self.run_tool("inbox_read.py", "watch", "--once", "--remind-after", "0")
        self.assertEqual(reminder.returncode, 0, reminder.stderr)
        self.assertIn("回答済み・未配信", reminder.stdout)
        self.assertIn(f"ask {partial}:1", reminder.stdout)
        self.assertIn(f"ask {failed}", reminder.stdout)
        self.assertEqual(self.run_tool("inbox_read.py", "watch", "--once", "--remind-after", "0").stdout, "")
        self.write_lines(self.answers, [*settled, *({"id": ref, "ts": self.AT, "how": "send"}
                                                   for ref in (failed, f"{partial}:1"))])
        retried = self.run_tool("inbox_read.py", "open-asks", "--undelivered", "--json", "--orca", "false")
        self.assertEqual(json.loads(retried.stdout), [])

    def test_combined_board_answer_has_no_resend_command_after_one_part_is_settled(self) -> None:
        board = self.root / "board.sqlite3"
        self.env["ORCA_BOARD_DB"] = str(board)
        notice = f"ボードで worker の伺いへの回答を送信できませんでした。\nask {self.ASK}"
        wording = "青にします。\n日付順にします。"
        with closing(sqlite3.connect(board)) as db, db:
            db.execute("CREATE TABLE ask_answer_delivery (lane, ask_ids, message, received_at, status, result, review)")
            db.execute("INSERT INTO ask_answer_delivery VALUES (?, ?, ?, ?, 'failed', ?, NULL)",
                       ("worker", self.ASK, wording, self.AT, json.dumps({"notify_text": notice})))
        self.write_lines(self.inbox, [
            {"id": self.ASK, "kind": "ask", "worktree": "worker", "ts": self.AT,
             "questions": [self.question, {**self.question, "question": "順番は？"}]},
            {"kind": "info", "step": "board-answer", "text": notice},
        ])
        self.write_lines(self.answers, [{"id": f"{self.ASK}:1", "ts": self.AT, "how": "send"}])

        opened = self.run_tool("inbox_read.py", "open-asks", "--undelivered", "--json", "--orca", "false")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        row, = json.loads(opened.stdout)
        self.assertEqual((row["asks"], row["answer"], row["command"]), ([f"{self.ASK}:2"], wording, None))
        self.assertIn("未配信の質問を指定してボードで回答を保存", row["resend_guidance"])
        claimed = self.run_tool("inbox_read.py", "claim", f"{self.ASK}:2", "--by", "lead")
        self.assertNotEqual(claimed.returncode, 0)
        self.assertIn("未配信の質問を指定してボードで回答を保存", claimed.stderr)
        self.assertNotIn("--decision-from-board", claimed.stderr)
        self.assertNotIn("指揮に再送を依頼", claimed.stderr)

    def python(self, code: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run([sys.executable, "-c", code], cwd=SCRIPTS, env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def relay(self, text: str, at: str, *, ask: str | None = None) -> None:
        self.python(f"import answer_sync; answer_sync.record([{ask or self.ASK!r}], {text!r}, 'send', at={at!r})")

    def test_question_hook_claims_and_answers_only_the_bound_part(self) -> None:
        second = {**self.question, "header": "日付", "question": "日付を変更しますか？"}
        self.write_lines(self.inbox, [{"id": self.ASK, "ts": self.AT, "kind": "ask",
                                      "worktree": "worker", "questions": [self.question, second]}])
        self.hourly_automation()
        displayed = {**self.question, "question": f"ask {self.ASK}:1 公開しますか？"}
        hook = {"cwd": "/w/hourly", "session_id": "hourly-session", "tool_use_id": "toolu_010",
                "tool_name": "AskUserQuestion", "tool_input": {"questions": [displayed]}}
        pre = self.run_tool("stop_check.py", stdin=json.dumps({**hook, "hook_event_name": "PreToolUse"}))
        self.assertEqual((pre.returncode, pre.stdout), (0, ""), pre.stderr)
        [claim] = [json.loads(line) for line in self.claims.read_text().splitlines()]
        self.assertEqual((claim["id"], claim["by"]), (f"{self.ASK}:1", "/w/hourly"))
        updated_display = "表示された文言が異なる場合"
        response = {"questions": [{**displayed, "question": updated_display}],
                    "answers": {updated_display: "待つ"}}
        post = self.run_tool("stop_check.py", stdin=json.dumps({**hook, "hook_event_name": "PostToolUse",
            "tool_input": {"questions": response["questions"]}, "tool_response": response}))
        self.assertEqual((post.returncode, post.stdout), (0, ""), post.stderr)
        [answer] = [json.loads(line) for line in self.answers.read_text().splitlines()]
        self.assertEqual((answer["id"], answer["note"]), (f"{self.ASK}:1", "待つ"))

    def test_answers_to_the_questions_a_later_ask_did_not_repeat_are_recorded_and_delivered(self) -> None:
        second = {**self.question, "header": "日付", "question": "日付を変更しますか？"}
        later = "d1234567-1234-4567-8888-123456789abc"
        reworded = {**second, "question": f"ask {self.ASK[:8]}:2 の日付は変更しますか？"}
        cases = {"named": (second, {"questions": [second]}),
                 "reworded when shown": (reworded, {"questions": [second]}),
                 "withdrawn": (second, {"questions": [second], "withdraws": [f"{self.ASK}:2"]})}
        for name, (shown, link) in cases.items():
            with self.subTest(name):
                for path in (self.answers, self.claims, self.state):
                    path.unlink(missing_ok=True)
                self.write_lines(self.inbox, [
                    {"id": self.ASK, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
                     "questions": [self.question, second]}])
                self.assertEqual(self.hourly_asks(self.question, "toolu_020", shown).stdout, "")
                asked = json.loads(self.inbox.read_text())
                self.write_lines(self.inbox, [asked, {
                    "id": later, "ts": "2026-11-14T09:00:30Z", "kind": "ask", "worktree": "worker",
                    "text": f"{self.ASK[:8]} の日付をもう一度伺います", **link}])
                questions = [self.question, shown]
                post = self.run_tool("stop_check.py", stdin=json.dumps({
                    "cwd": "/w/hourly", "session_id": "hourly-session", "tool_use_id": "toolu_020",
                    "tool_name": "AskUserQuestion", "tool_input": {"questions": questions},
                    "hook_event_name": "PostToolUse",
                    "tool_response": {"questions": questions,
                                      "answers": {question["question"]: "待つ" for question in questions}}}))
                self.assertIn(shown["question"], json.loads(post.stdout)["reason"])
                self.assertNotIn("公開しますか？", json.loads(post.stdout)["reason"])
                self.assertEqual([json.loads(line)["id"] for line in self.answers.read_text().splitlines()],
                                 [f"{self.ASK}:1"])
                replaced = self.python(
                    "import json, hourly_state; entries = hourly_state.inbox_entries(); "
                    f"items = [{{'id': str(n), 'ask_id': f'{self.ASK}:{{n}}'}} for n in (1, 2)]; "
                    "hourly_state.reissue_notices(items); "
                    f"print(json.dumps([[hourly_state.reissued_ask_ids(f'{self.ASK}:{{n}}', entries) for n in (1, 2)], "
                    "['reissued_by' in item for item in items]]))")
                self.assertEqual(json.loads(replaced.stdout), [[[], [later]], [False, True]])

    def hourly_automation(self) -> None:
        state = json.loads(self.state.read_text()) if self.state.exists() else {
            "version": 1, "left": {}, "questions": {}, "handoffs": {}}
        state.pop("lead", None)
        self.state.write_text(json.dumps(state))
        cli = self.root / "orca"
        cli.write_text("""#!/bin/sh
echo '{"automations":[{"workspaceId":"repo::/w/hourly","id":"a1","prompt":"/orca-session-triage hourly"}],"runs":[]}'
""")
        cli.chmod(0o755)
        self.env["ORCA_CLI_COMMAND"] = str(cli)

    def hourly_asks(self, question: dict, call: str, *extra: dict) -> subprocess.CompletedProcess[str]:
        self.hourly_automation()
        hook = {"cwd": "/w/hourly", "session_id": "hourly-session", "tool_use_id": call,
                "tool_name": "AskUserQuestion", "tool_input": {"questions": [question, *extra]},
                "hook_event_name": "PreToolUse"}
        return self.run_tool("stop_check.py", stdin=json.dumps(hook, ensure_ascii=False))

    def claimed(self) -> list[tuple[str, str]]:
        if not self.claims.exists():
            return []
        return [(item["id"], item["by"]) for item in map(json.loads, self.claims.read_text().splitlines())]

    def test_a_question_citing_an_ask_id_claims_it_though_its_options_were_reworded(self) -> None:
        # 12/04 11:26: the lead reworded the options of ask 19dda726, nothing bound or claimed the question,
        # and the hourly tab asked the same ask again and posted the old reply.
        reworded = {"question": f"ask {self.ASK[:8]} の返信案はどちらにしますか？", "header": "返信案",
                    "multiSelect": False, "options": [{"label": "回答どおりに書き直す", "description": "書き直す"},
                                                      {"label": "そのまま投稿する", "description": "投稿する"}]}

        result = self.hourly_asks(reworded, "toolu_101")

        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.claimed(), [(f"{self.ASK}:1", "/w/hourly")])

    def test_a_question_sharing_an_issue_key_with_one_open_ask_claims_it_and_with_two_is_refused(self) -> None:
        other = "b7654321-1234-4567-8888-123456789abc"
        keyed = {"question": "TOUGOU_KAIKEI-1096 の期限の連絡を送りますか？", "header": "期限連絡",
                 "multiSelect": False, "options": [{"label": "送る", "description": "送る"},
                                                   {"label": "待つ", "description": "待つ"}]}
        first = {"id": self.ASK, "ts": "2026-12-04T18:10:00+09:00", "kind": "ask", "worktree": "tk-1096-deadline",
                 "text": "TOUGOU_KAIKEI-1096 の期限を先方に連絡してよいですか"}
        self.write_lines(self.inbox, [first])

        bound = self.hourly_asks(keyed, "toolu_102")

        self.assertEqual((bound.returncode, bound.stdout), (0, ""), bound.stderr)
        self.assertEqual(self.claimed(), [(self.ASK, "/w/hourly")])

        self.claims.unlink()
        self.write_lines(self.inbox, [first, {**first, "id": other, "worktree": "tk-1096-kouban",
                                              "text": "TOUGOU_KAIKEI-1096 の工番を削除してよいですか"}])
        refused = self.hourly_asks(keyed, "toolu_103")

        reason = json.loads(refused.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn(self.ASK[:8], reason)
        self.assertIn(other[:8], reason)
        self.assertIn("引用", reason)
        self.assertEqual(self.claimed(), [])

    def test_a_question_bound_to_an_ask_with_a_later_ask_from_the_same_lane_is_refused_once(self) -> None:
        # 12/04 18:04: the lead asked ask cac22109 (waiting for a re-review) though the same lane had sent
        # ask c3d5ca83 (approved, may it merge?) at 17:55.
        later = "c3d5ca83-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [
            {"id": self.ASK, "ts": "2026-12-04T17:49:00+09:00", "kind": "ask", "worktree": "tk-1096",
             "text": "奈良さんの再レビュー待ちです。待ちますか"},
            {"id": later, "ts": "2026-12-04T17:55:00+09:00", "kind": "ask", "worktree": "tk-1096",
             "text": "APPROVED になりました。merge してよいですか"}])
        question = {"question": f"ask {self.ASK[:8]} の再レビューを待ちますか？", "header": "再レビュー",
                    "multiSelect": False, "options": [{"label": "待つ", "description": "待つ"},
                                                      {"label": "催促する", "description": "催促する"}]}

        refused = self.hourly_asks(question, "toolu_104")
        cited = self.hourly_asks({**question, "question": question["question"] + f"（後続 {later[:8]} を確認済み）"},
                               "toolu_105")

        reason = json.loads(refused.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn(f"後続: {later[:8]}", reason)
        self.assertIn("APPROVED になりました", reason)
        self.assertEqual((cited.returncode, cited.stdout), (0, ""), cited.stderr)
        self.claims.unlink()
        self.assertEqual(self.hourly_asks(question, "toolu_106").stdout, "")

    def test_citing_a_later_ask_to_acknowledge_it_still_claims_the_reworded_original(self) -> None:
        later = "c3d5ca83-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [
            {"id": self.ASK, "ts": "2026-12-04T17:49:00+09:00", "kind": "ask", "worktree": "worker",
             "text": "公開しますか？", "questions": [self.question]},
            {"id": later, "ts": "2026-12-04T17:55:00+09:00", "kind": "ask", "worktree": "worker",
             "text": "日付を変更しますか？", "questions": [{**self.question, "question": "日付を変更しますか？"}]}])
        reworded = {"question": f"ask {self.ASK[:8]} の返信案はどちらにしますか？", "header": "返信案",
                    "multiSelect": False, "options": [{"label": "回答どおりに書き直す", "description": "書き直す"},
                                                      {"label": "そのまま投稿する", "description": "投稿する"}]}

        refused = self.hourly_asks(reworded, "toolu_107")
        acknowledged = self.hourly_asks({**reworded, "question": reworded["question"] + f"（後続 {later[:8]} を確認済み）"},
                                      "toolu_108")

        self.assertIn(f"後続: {later[:8]}", json.loads(refused.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual((acknowledged.returncode, acknowledged.stdout), (0, ""), acknowledged.stderr)
        self.assertEqual(self.claimed(), [(f"{self.ASK}:1", "/w/hourly")])

    def test_an_earlier_ask_cited_for_context_does_not_take_the_question_from_the_later_one(self) -> None:
        later = "c3d5ca83-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [
            {"id": self.ASK, "ts": "2026-12-04T17:49:00+09:00", "kind": "ask", "worktree": "worker",
             "text": "公開しますか？", "questions": [self.question]},
            {"id": later, "ts": "2026-12-04T17:55:00+09:00", "kind": "ask", "worktree": "worker",
             "text": "日付を変更しますか？", "questions": [{**self.question, "question": "日付を変更しますか？"}]}])
        question = {"question": f"ask {later[:8]} の日付はどうしますか？（以前の ask {self.ASK[:8]} とは別件）",
                    "header": "日付", "multiSelect": False,
                    "options": [{"label": "変更する", "description": "変更する"},
                                {"label": "そのままにする", "description": "変更しない"}]}

        result = self.hourly_asks(question, "toolu_109")

        self.assertIn("どの ask の問いか決まりません",
                      json.loads(result.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(self.claimed(), [])

    def test_a_question_citing_only_an_acknowledged_follow_up_binds_by_its_issue_key(self) -> None:
        later = "c3d5ca83-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [
            {"id": self.ASK, "ts": "2026-12-04T17:49:00+09:00", "kind": "ask", "worktree": "worker",
             "text": "PROJECT-123 を公開しますか？", "questions": [{**self.question, "question": "PROJECT-123 を公開しますか？"}]},
            {"id": later, "ts": "2026-12-04T17:55:00+09:00", "kind": "ask", "worktree": "worker",
             "text": "PROJECT-456 の日付を変更しますか？",
             "questions": [{**self.question, "question": "PROJECT-456 の日付を変更しますか？"}]}])
        question = {"question": f"PROJECT-123 の公開はどうしますか？（後続 {later[:8]} を確認済み）", "header": "公開",
                    "multiSelect": False, "options": [{"label": "回答どおりに書き直す", "description": "書き直す"},
                                                      {"label": "そのまま投稿する", "description": "投稿する"}]}

        result = self.hourly_asks(question, "toolu_110")

        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.claimed(), [(f"{self.ASK}:1", "/w/hourly")])

    def test_a_full_id_acknowledged_as_a_follow_up_does_not_take_the_question_by_its_options(self) -> None:
        later = "c3d5ca83-1234-4567-8888-123456789abc"
        options = [{"label": "回答どおりに書き直す", "description": "書き直す"},
                   {"label": "そのまま投稿する", "description": "投稿する"}]
        self.write_lines(self.inbox, [
            {"id": self.ASK, "ts": "2026-12-04T17:49:00+09:00", "kind": "ask", "worktree": "worker",
             "text": "公開しますか？", "questions": [self.question]},
            {"id": later, "ts": "2026-12-04T17:55:00+09:00", "kind": "ask", "worktree": "worker",
             "text": "日付を変更しますか？", "questions": [{**self.question, "question": "日付を変更しますか？",
                                                          "options": options}]}])
        question = {"question": f"ask {self.ASK[:8]} の公開を進めますか？（後続 {later} を確認済み）", "header": "公開",
                    "multiSelect": False, "options": options}

        result = self.hourly_asks(question, "toolu_111")

        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertEqual(self.claimed(), [(f"{self.ASK}:1", "/w/hourly")])

    def test_a_question_citing_an_answered_ask_is_not_bound_to_another_ask_by_its_issue_key(self) -> None:
        later = "c3d5ca83-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [
            {"id": self.ASK, "ts": "2026-12-04T17:49:00+09:00", "kind": "ask", "worktree": "worker",
             "text": "PROJECT-123 を公開しますか？", "questions": [{**self.question, "question": "PROJECT-123 を公開しますか？"}]},
            {"id": later, "ts": "2026-12-04T17:55:00+09:00", "kind": "ask", "worktree": "other-lane",
             "text": "PROJECT-123 の日付を変更しますか？",
             "questions": [{**self.question, "question": "PROJECT-123 の日付を変更しますか？"}]}])
        self.write_lines(self.answers, [{"id": f"{self.ASK}:1", "ts": self.AT, "how": "send", "note": "公開する"}])
        question = {"question": f"ask {self.ASK[:8]} の PROJECT-123 の公開はどうしますか？", "header": "公開",
                    "multiSelect": False, "options": [{"label": "回答どおりに書き直す", "description": "書き直す"},
                                                      {"label": "そのまま投稿する", "description": "投稿する"}]}

        self.hourly_asks(question, "toolu_112")

        self.assertEqual(self.claimed(), [])

    def backlog_confirmation(self, *later: dict) -> dict:
        """Record backlog-post's confirmation ask, then `later` asks, and return the question as printed."""
        original = {"context": "SAMPLE-1「件名」にコメントを投稿します。\n通知先：利用者\n\n投稿する本文：\n\n本文\n\n",
                    "impact": "このコメントは、課題を閲覧できる全員に表示されます。",
                    "question": f"この内容で投稿を許可しますか？\n確認 {self.ASK[:8]}", "header": "Backlog 投稿",
                    "multiSelect": False, "recommended": "投稿を保留",
                    "options": [{"label": "投稿を保留", "description": "投稿せず、報告を未完了で管理します。"},
                                {"label": "この内容で投稿を許可", "description": "確認した操作を一度だけ実行できます。"}]}
        self.write_lines(self.inbox, [{"id": self.ASK, "ts": self.AT, "kind": "ask", "worktree": "worker",
                                      "text": "確認", "backlog_report": {"phase": "review", "key": "SAMPLE-1"},
                                      "questions": [original]}, *later])
        shown = json.loads(self.run_tool("inbox_read.py", "questions").stdout)["questions"][0]
        return {key: shown[key] for key in ("question", "header", "multiSelect", "options")}

    def test_backlog_confirmation_and_supplement_fit_in_the_same_question_batch(self) -> None:
        self.backlog_confirmation()
        row = json.loads(self.inbox.read_text())
        row["questions"][0]["context"] += "Record 23fc04e7-408e-46c3-9a71-694299ddfaed\n"
        row["questions"].append({**self.question, "question": f"確認 {self.ASK[:8]} の補足はありますか？",
                                 "header": "別件の補足"})
        self.write_lines(self.inbox, [
            {"id": "older", "kind": "ask", "ts": "2026-11-14T08:00:00Z", "worktree": "other",
             "questions": [self.question] * 3},
            row,
        ])

        first = json.loads(self.run_tool("inbox_read.py", "questions").stdout)
        second = json.loads(self.run_tool("inbox_read.py", "questions", "--after", first["next_after"]).stdout)
        self.assertEqual([item["id"] for item in first["items"]], ["older:1", "older:2", "older:3"])
        self.assertEqual([item["id"] for item in second["items"]], [f"{self.ASK}:1", f"{self.ASK}:2"])
        approval = second["questions"][0]
        from_old_cursor = self.run_tool("inbox_read.py", "questions", "--after", f"{self.ASK}:1")
        self.assertEqual(json.loads(from_old_cursor.stdout)["items"], second["items"])

        self.write_lines(self.claims, [{"id": f"{self.ASK}:2", "by": "/w/lead", "ts": self.AT}])
        claimed = json.loads(self.run_tool("inbox_read.py", "questions", "--provider", "codex").stdout)
        self.assertEqual([item["id"] for item in claimed["items"]], ["older:1", "older:2", "older:3"])
        self.assertEqual([item["id"] for item in claimed["claimed"]], [f"{self.ASK}:2"])
        self.assertEqual(claimed["claude_only_backlog_reviews"], [self.ASK])
        self.claims.unlink()
        first_claim = self.run_tool("inbox_read.py", "claim", f"{self.ASK}:1", "--by", "/w/lead")
        self.assertEqual(first_claim.returncode, 0, first_claim.stderr)
        self.assertEqual(json.loads(first_claim.stdout.splitlines()[-1])["questions"], second["questions"])
        args = ["questions", "--id", self.ASK[:8]]
        own = json.loads(self.run_tool("inbox_read.py", *args, "--by", "lead").stdout)
        self.assertEqual(own["questions"], second["questions"])
        self.assertEqual([item["claimed_by_self"] for item in own["items"]], [True, True])
        for flags in ([], ["--by", "another"]):
            other = json.loads(self.run_tool("inbox_read.py", *args, *flags).stdout)
            self.assertEqual(other["questions"], [])
            self.assertEqual([item["id"] for item in other["claimed"]], [f"{self.ASK}:1", f"{self.ASK}:2"])
        self.run_tool("inbox_read.py", "claim", f"{self.ASK}:2", "--by", "/w/another")
        self.assertEqual(self.claimed(), [(self.ASK, "/w/lead")])
        self.claims.unlink()

        renamed = {**second["questions"][1], "header": "追加の指示"}
        changed = self.hourly_asks(approval, "toolu_changed_backlog", renamed)
        self.assertIn("permissionDecisionReason", changed.stdout)
        refused = self.hourly_asks(approval, "toolu_partial_backlog")
        self.assertIn("同じ質問画面", json.loads(refused.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertFalse(self.claimed())
        allowed = self.hourly_asks(approval, "toolu_paired_backlog", second["questions"][1])
        self.assertEqual((allowed.returncode, allowed.stdout), (0, ""), allowed.stderr)
        self.assertEqual(self.claimed(), [(f"{self.ASK}:1", "/w/hourly"), (f"{self.ASK}:2", "/w/hourly")])
        duplicate = self.hourly_asks(approval, "toolu_other_backlog", second["questions"][1])
        self.assertIn("重ねて伺わない", duplicate.stdout)
        self.state.write_text(json.dumps({"version": 1, "left": {}, "handoffs": {}, "questions": {},
                                          "lead": {"worktree": "/w/hourly"}}))
        taken = self.run_tool("inbox_read.py", "claim", self.ASK, "--by", "/w/hourly", "--take-over")
        self.assertEqual(taken.returncode, 0, taken.stderr)
        recovered = self.hourly_asks(approval, "toolu_recovered_backlog", second["questions"][1])
        self.assertEqual((recovered.returncode, recovered.stdout), (0, ""), recovered.stderr)

    def test_withdrawn_or_replaced_backlog_review_leaves_no_pending_question(self) -> None:
        self.backlog_confirmation()
        first = json.loads(self.inbox.read_text())
        first["questions"].append({**self.question, "header": "別件の補足"})
        first["backlog_report"]["report"] = "report-id"
        next_id = "banswertest"
        next_review = {**first, "id": next_id, "worktree": "replacement"}
        for extra, wanted in (
            ({**first, "kind": "info", "withdraws": [f"{self.ASK}:1"]}, []),
            (next_review, [f"{next_id}:1", f"{next_id}:2"]),
        ):
            with self.subTest(wanted=wanted):
                self.write_lines(self.inbox, [first, extra])
                batch = json.loads(self.run_tool("inbox_read.py", "questions").stdout)
                self.assertEqual([item["id"] for item in batch["items"]], wanted)
                claim = self.run_tool("inbox_read.py", "claim", f"{self.ASK}:1", "--by", "/w/lead")
                self.assertEqual(claim.returncode, 1, claim.stdout)
                self.assertIn(next_id if wanted else "受付を終了", claim.stderr)
        continued = self.run_tool("inbox_read.py", "questions", "--after", f"{self.ASK}:2")
        self.assertEqual([item["id"] for item in json.loads(continued.stdout)["items"]], [f"{next_id}:1", f"{next_id}:2"])

    def test_synced_backlog_reviews_wait_for_the_first_receipt_and_a_fresh_draft(self) -> None:
        self.backlog_confirmation()
        first = json.loads(self.inbox.read_text())
        first["questions"].append({**self.question, "header": "別件の補足"})
        first.update(host="first-mac", repo="fixture/harness")
        scope = {"space": "sample.backlog.com", "key": "SAMPLE-1"}
        first["backlog_report"].update(**scope, mode="approval", report="first", snapshot={"after": 10})
        second = {**first, "id": "second-review", "host": "second-mac", "ts": "2026-11-14T09:05:00Z",
                  "backlog_report": {**first["backlog_report"], "report": "second"}}
        receipt = {**first, "id": "receipt", "kind": "info", "ts": "2026-11-14T09:20:00Z",
                   "backlog_report": {**scope, "phase": "posted", "report": "first", "ask": self.ASK, "comment_id": 11}}
        refreshed = {**second, "id": "refreshed-review", "ts": "2026-11-14T09:25:00Z",
                     "backlog_report": {**second["backlog_report"], "snapshot": {"after": 11}}}
        for rows, expected in (
            ([first, second], [f"{self.ASK}:1", f"{self.ASK}:2"]),
            ([first, second, receipt], []),
            ([first, second, receipt, refreshed], ["refreshed-review:1", "refreshed-review:2"]),
        ):
            with self.subTest(expected=expected):
                self.write_lines(self.inbox, rows)
                batch = json.loads(self.run_tool("inbox_read.py", "questions").stdout)
                self.assertEqual([item["id"] for item in batch["items"]], expected)

    def test_backlog_confirmation_records_hold_notes_and_rejects_partial_answers(self) -> None:
        approval = self.backlog_confirmation()
        row = json.loads(self.inbox.read_text())
        row["questions"].append({**self.question, "question": f"確認 {self.ASK[:8]} の補足はありますか？",
                                 "header": "別件の補足"})
        row["backlog_report"]["report"] = "report-id"
        self.write_lines(self.inbox, [row])
        supplement = json.loads(self.run_tool("inbox_read.py", "questions").stdout)["questions"][1]
        call = "toolu_backlog_response"
        allowed = self.hourly_asks(approval, call, supplement)
        self.assertEqual(allowed.stdout, "", allowed.stderr)

        def post(answers: dict, notes: str = "", *, normalize: bool = False, reverse: bool = False) -> dict:
            questions = ([{**approval, "question": approval["question"].replace("\n", " ")}, supplement]
                         if normalize else [approval, supplement])
            hook = {"cwd": "/w/hourly", "session_id": "hourly-session", "tool_use_id": call,
                    "tool_name": "AskUserQuestion", "tool_input": {"questions": questions},
                    "hook_event_name": "PostToolUse", "tool_response": {
                        "questions": questions[::-1] if reverse else questions, "answers": answers,
                        "annotations": {approval["question"]: {"notes": notes}} if notes else {},
                    }}
            result = self.run_tool("stop_check.py", stdin=json.dumps(hook, ensure_ascii=False))
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout) if result.stdout else {}

        choice = "この内容で投稿を許可"
        partial = post({approval["question"]: choice})
        self.assertIn("確認全体を取り下げ", partial["reason"])
        normalized = post({approval["question"].replace("\n", " "): choice}, normalize=True)
        self.assertIn("確認全体を取り下げ", normalized["reason"])
        self.assertFalse(self.answers.exists())
        noted = post({approval["question"]: choice, supplement["question"]: "補足なし"}, "投稿前に確認してください。")
        self.assertIn("メモが付いた答え", noted["reason"])
        self.assertFalse(self.answers.exists())

        replacement = {**row, "id": "new-confirmation", "worktree": "replacement"}
        self.write_lines(self.inbox, [row, replacement])
        complete = {approval["question"]: choice, supplement["question"]: "補足なし"}
        self.assertIn(replacement["id"], post(complete)["reason"])
        self.assertFalse(self.answers.exists())
        self.write_lines(self.inbox, [row])

        prior = {"id": f"{self.ASK}:1", "ts": self.AT, "how": "triage-notify --answered", "note": choice}
        self.write_lines(self.answers, [prior])
        self.assertIn("確認全体を取り下げ", post(complete)["reason"])
        self.assertEqual([json.loads(line) for line in self.answers.read_text().splitlines()], [prior])
        self.answers.unlink()

        hold = approval["options"][0]["label"]
        note = "本文の金額を修正してください。"
        self.assertEqual(post({approval["question"]: hold, supplement["question"]: "補足なし"}, note, reverse=True), {})
        records = [json.loads(line) for line in self.answers.read_text().splitlines()]
        self.assertEqual([(record["id"], record["note"]) for record in records],
                         [(f"{self.ASK}:1", f"{hold}\n{note}"), (f"{self.ASK}:2", "補足なし")])

    def test_a_reworded_backlog_post_confirmation_is_refused_with_the_question_to_ask_as_is(self) -> None:
        # 12/09 11:47: the hourly tab reworded backlog-post's confirmation 061b6d42, the user allowed the post,
        # and backlog-post, which matches the exact question and choice, did not count it.
        exact = self.backlog_confirmation()
        reworded = {**exact, "question": f"ask {self.ASK[:8]}:1 SAMPLE-1 の返信案を直しました。本文\n"
                                         f"この内容で投稿を許可しますか？ 確認 {self.ASK[:8]}",
                    "options": [{"label": "この内容で投稿を許可（推奨）", "description": "投稿します。"},
                                {"label": "投稿を保留", "description": "投稿しません。"}]}

        refused = self.hourly_asks(reworded, "toolu_120")
        several = self.hourly_asks({**exact, "multiSelect": True}, "toolu_121")
        allowed = self.hourly_asks(exact, "toolu_122")

        reason = json.loads(refused.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn(json.dumps(exact["question"], ensure_ascii=False), reason)
        self.assertIn("permissionDecisionReason", several.stdout)
        self.assertEqual((allowed.returncode, allowed.stdout), (0, ""), allowed.stderr)
        self.assertEqual(self.claimed(), [(f"{self.ASK}:1", "/w/hourly")])

    def test_a_backlog_post_confirmation_ignores_an_unrelated_later_ask(self) -> None:
        later = "c3d5ca83-1234-4567-8888-123456789abc"
        approval, supplement = self.backlog_pair_with_followup(later)[:2]

        first = self.hourly_asks(approval, "toolu_123", supplement)

        self.assertEqual((first.returncode, first.stdout), (0, ""), first.stderr)
        self.assertCountEqual(self.claimed(), [(f"{self.ASK}:{part}", "/w/hourly") for part in (1, 2)])
        row, followup = map(json.loads, self.inbox.read_text().splitlines())
        new_id = "bb3d5ca8-1234-4567-8888-123456789abc"
        replacement = {**row, "id": new_id, "ts": followup["ts"],
                       "questions": [{**part, "question": part["question"].replace(self.ASK[:8], new_id[:8])}
                                     for part in row["questions"]],
                       "backlog_report": {**row["backlog_report"], "snapshot": {"body_sha256": "revised"}}}
        self.write_lines(self.inbox, [row, followup, replacement])

        for call in ("toolu_replaced", "toolu_replaced_again"):
            refused = self.hourly_asks(approval, call, supplement)
            reason = json.loads(refused.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
            self.assertIn(replacement["id"], reason)

    def backlog_pair_with_followup(self, later: str | None = None) -> list[dict]:
        self.backlog_confirmation()
        row = json.loads(self.inbox.read_text())
        row["backlog_report"].update(space="sample.backlog.com", report="report-id",
                                     snapshot={"body_sha256": "original"})
        row["questions"].append({**self.question, "question": f"確認 {self.ASK[:8]} の補足はありますか？",
                                 "header": "別件の補足"})
        rows = [row]
        if later:
            rows.append({"id": later, "ts": "2026-11-14T09:05:00Z", "kind": "ask",
                         "worktree": "worker", "text": "別件のメール案を確認しますか？",
                         "questions": [{**self.question, "header": "メール案",
                                        "question": "別件のメール案を確認しますか？"}]})
        self.write_lines(self.inbox, rows)
        return json.loads(self.run_tool("inbox_read.py", "questions").stdout)["questions"]

    def answer_call(self, call: str, questions: list[dict], answers: dict[str, str],
                    annotations: dict[str, dict[str, str]] | None = None) -> subprocess.CompletedProcess[str]:
        hook = {"cwd": "/w/hourly", "session_id": "hourly-session", "tool_use_id": call,
                "tool_name": "AskUserQuestion", "hook_event_name": "PostToolUse",
                "tool_input": {"questions": questions}, "tool_response": {
                    "questions": questions, "answers": answers, "annotations": annotations or {}}}
        return self.run_tool("stop_check.py", stdin=json.dumps(hook, ensure_ascii=False))

    def test_backlog_approval_and_another_ask_can_be_answered_in_one_call(self) -> None:
        other = "c3d5ca83-1234-4567-8888-123456789abc"
        approval, supplement = self.backlog_pair_with_followup(other)[:2]
        row, later = map(json.loads, self.inbox.read_text().splitlines())
        self.write_lines(self.inbox, [{**later, "ts": "2026-11-14T08:00:00Z"}, row])
        batch = json.loads(self.run_tool("inbox_read.py", "questions").stdout)
        question = later["questions"][0]
        call = "toolu_mixed_backlog"
        answers = {approval["question"]: "この内容で投稿を許可", supplement["question"]: "補足なし",
                   question["question"]: "待つ"}

        pre = self.hourly_asks(approval, call, question, supplement)
        self.assertEqual((pre.returncode, pre.stdout), (0, ""), pre.stderr)
        self.assertEqual([item["id"] for item in batch["items"]], [f"{other}:1", f"{self.ASK}:1", f"{self.ASK}:2"])
        post = self.answer_call(call, [approval, question, supplement], answers)
        self.assertEqual((post.returncode, post.stdout), (0, ""), post.stderr)

        records = [json.loads(line) for line in self.answers.read_text().splitlines()]
        self.assertCountEqual([(record["id"], record["note"], record["sender"].get("call")) for record in records],
                              [(f"{self.ASK}:1", "この内容で投稿を許可", call),
                               (f"{self.ASK}:2", "補足なし", call), (f"{other}:1", "待つ", call)])

    def test_an_unrelated_answer_with_a_note_does_not_discard_backlog_receipts(self) -> None:
        other = "c3d5ca83-1234-4567-8888-123456789abc"
        approval, supplement, question = self.backlog_pair_with_followup(other)
        row, later = map(json.loads, self.inbox.read_text().splitlines())
        question["options"][0] = {"label": "送信する", "description": "メールを送信する"}
        self.write_lines(self.inbox, [row, {**later, "worktree": "another-worker", "questions": [question]}])
        call = "toolu_mixed_noted"
        prompt = question["question"]
        choices = {approval["question"]: "この内容で投稿を許可", supplement["question"]: "補足なし",
                   prompt: "送信する"}
        pre = self.hourly_asks(approval, call, supplement, question)
        self.assertEqual((pre.returncode, pre.stdout), (0, ""), pre.stderr)

        post = self.answer_call(call, [approval, supplement, question], choices,
                                {prompt: {"notes": "レビュー後に公開してください。"}})

        self.assertIn("メモが付いた答え", json.loads(post.stdout)["reason"])
        records = [json.loads(line) for line in self.answers.read_text().splitlines()]
        self.assertCountEqual([record["id"] for record in records], [f"{self.ASK}:1", f"{self.ASK}:2"])

    def test_an_answered_backlog_pair_can_be_acknowledged_without_replacing_its_receipts(self) -> None:
        [approval, supplement] = self.backlog_pair_with_followup()
        pending = self.run_tool("inbox_read.py", "answered", self.ASK, "--note", "別のタブで答えた")
        self.assertNotEqual(pending.returncode, 0)
        self.assertFalse(self.answers.exists())

        call = "toolu_completed_backlog"
        pre = self.hourly_asks(approval, call, supplement)
        self.assertEqual((pre.returncode, pre.stdout), (0, ""), pre.stderr)
        answers = {approval["question"]: "この内容で投稿を許可", supplement["question"]: "補足なし"}
        post = self.answer_call(call, [approval, supplement], answers)
        self.assertEqual((post.returncode, post.stdout), (0, ""), post.stderr)
        receipts = self.answers.read_bytes()

        checked = self.run_tool("inbox_read.py", "answered", self.ASK)
        self.assertEqual(checked.returncode, 2, checked.stderr)
        self.assertIn("この内容で投稿を許可", checked.stdout)
        acknowledged = self.run_tool("inbox_read.py", "answered", self.ASK, "--note", "別のタブで答えた")
        self.assertEqual(acknowledged.returncode, 0, acknowledged.stderr)
        self.assertEqual(self.answers.read_bytes(), receipts)
        pending_after = self.run_tool("inbox_read.py", "open-asks", "--json", "--orca", "false")
        self.assertEqual(json.loads(pending_after.stdout), [])

    def test_a_question_bound_by_the_ask_id_alone_is_refused_while_another_tab_asks_it(self) -> None:
        self.ask()
        state = json.loads(self.state.read_text())
        state["lead"] = {"worktree": "/w/lead"}
        self.state.write_text(json.dumps(state))
        reworded = {"question": f"ask {self.ASK[:8]} の返信案はどちらにしますか？", "header": "返信案",
                    "multiSelect": False, "options": [{"label": "回答どおりに書き直す", "description": "書き直す"},
                                                      {"label": "そのまま投稿する", "description": "投稿する"}]}
        hook = {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion", "cwd": "/w/lead",
                "session_id": "lead-session", "tool_use_id": "toolu_113", "tool_input": {"questions": [reworded]}}

        result = self.run_tool("stop_check.py", stdin=json.dumps(hook, ensure_ascii=False))

        self.assertIn("/w/hourly が伺い中です",
                      json.loads(result.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(self.claimed(), [])

    def test_unicode_line_separator_survives_batch_relay_and_decision_readers(self) -> None:
        asked = self.ask()
        answer = "前\u2028後"
        result = self.run_tool("hourly_state.py", "answered-many", stdin=json.dumps(
            {"id": asked["id"], "answer": answer, "answered_at": self.AT}, ensure_ascii=False))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.relay("中継しました", self.AT)
        decided = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "show")
        self.assertEqual(decided.returncode, 0, decided.stderr)
        self.assertEqual(json.loads(decided.stdout)[0]["answer"], answer)
        probe = self.python("import answer_evidence, inbox_read; "
                            "print(len(list(answer_evidence.delivered(inbox_read.answers_path()))))")
        self.assertEqual(probe.stdout.strip(), "1")

    def test_part_correction_changes_the_automatic_whole_key_and_reader_wording(self) -> None:
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "questions": [self.question, self.question]}])
        self.ask()
        first = self.ask(key=f"{self.KEY}:1", covers=[f"{self.KEY}:1"])
        leaf = self.ASK + ":1"
        self.write_lines(self.handed, [{"decision": "publish:whole", "ask_id": self.ASK, "handed_off_at": self.AT},
                                      {"decision": "publish:first", "ask_id": leaf, "handed_off_at": self.AT}])
        self.relay("両方公開する", self.AT)
        corrected = self.run_tool("hourly_state.py", "answered-many", stdin=json.dumps(
            {"id": first["id"], "answer": "第一案は中止", "replace_reason": "本人が訂正した", "answered_at": self.AT}))
        self.assertEqual(corrected.returncode, 0, corrected.stderr)
        decided = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "show")
        self.assertEqual(decided.returncode, 0, decided.stderr)
        keys = {item["decision"]: item["answer"] for item in json.loads(decided.stdout)}
        self.assertEqual(keys[self.KEY], "第一案は中止\n両方公開する")
        probe = self.python("import inbox_read, lead_decisions, scan_sessions, json; "
                            "ask = inbox_read.inbox_entries(inbox_read.paths()[0])[0]; "
                            "path = inbox_read.answers_path(); "
                            "print(json.dumps([scan_sessions.ask_answer(ask, scan_sessions.ask_answers(path, include_sources=True)), "
                            "lead_decisions.ask_answer(ask['id'], lead_decisions.ask_answers(path), {ask['id']: ask}), "
                            "inbox_read.delivered_records(path)]))")
        scanned, handoff, delivered = json.loads(probe.stdout)
        self.assertIn("第一案は中止", scanned["note"])
        self.assertEqual(handoff["answers"][0]["note"], "第一案は中止")
        self.assertEqual(delivered[self.ASK]["note"], "両方公開する")
        pending = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "unanswered",
                                "--handed-off-file", str(self.handed), "--state-file", str(self.state))
        self.assertEqual(pending.returncode, 0, pending.stderr)
        result = json.loads(pending.stdout)
        self.assertEqual(result["unanswered"], [])
        by_key = {item["decision"]: item["answer"] for item in result["settled"]}
        self.assertEqual(by_key["publish:whole"]["delivery"]["note"], "両方公開する")
        self.assertEqual(by_key["publish:first"]["note"], "第一案は中止")
        self.assertEqual(by_key["publish:first"]["delivery"]["id"], self.ASK)

    def test_same_second_part_and_whole_corrections_follow_append_order(self) -> None:
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "questions": [self.question, self.question]}])
        whole = self.ask()
        first = self.ask(key=f"{self.KEY}:1", covers=[f"{self.KEY}:1"])
        self.relay("両方公開する", self.AT)
        initial = {path: path.read_bytes() for path in (self.state, self.answers, self.log)}
        at = "2026-11-14T10:00:00+00:00"
        notes = ((whole["id"], "全体を保留"), (first["id"], "第一案は公開"))
        for ordered, expected in ((notes, "第一案は公開\n全体を保留"), (notes[::-1], "全体を保留")):
            with self.subTest(ordered=ordered):
                for path, content in initial.items():
                    path.write_bytes(content)
                batch = "\n".join(json.dumps({"id": id, "answer": text, "replace_reason": "本人が訂正した",
                                             "answered_at": at}) for id, text in ordered)
                self.python(f"""
import io
import sys
from unittest.mock import patch

import hourly_state

with patch.object(hourly_state, "stamp", return_value={at!r}), patch.object(sys, "stdin", io.StringIO({batch!r})):
    assert hourly_state.main(["answered-many"]) == 0
""")
                decided = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "show")
                self.assertEqual(decided.returncode, 0, decided.stderr)
                keys = {item["decision"]: item["answer"] for item in json.loads(decided.stdout)}
                self.assertEqual(keys[self.KEY], expected)
                probe = self.python("import inbox_read, scan_sessions; "
                                    "ask = inbox_read.inbox_entries(inbox_read.paths()[0])[0]; "
                                    "print(scan_sessions.ask_answer(ask, scan_sessions.ask_answers("
                                    "inbox_read.answers_path(), include_sources=True))['note'])")
                self.assertEqual(probe.stdout.strip(), expected)

    def test_legacy_automatic_decision_needs_delivery_provenance(self) -> None:
        question = self.ask()
        self.relay("公開する", self.AT)
        old = json.loads(self.log.read_text())
        old.pop("from_ask")
        self.write_lines(self.log, [old])
        correction = self.run_tool("hourly_state.py", "answered-many", stdin=json.dumps(
            {"id": question["id"], "answer": "中止する", "replace_reason": "本人が訂正した", "answered_at": self.AT}))
        self.assertEqual(correction.returncode, 0, correction.stderr)
        updated = [json.loads(line) for line in self.log.read_text().split("\n") if line]
        self.assertEqual([(item["answer"], item.get("from_ask")) for item in updated],
                         [("公開する", None), ("中止する", True)])

    def test_returning_to_an_earlier_answer_creates_a_new_delivery(self) -> None:
        question = self.ask()
        self.relay("公開する", self.AT)
        for answer, when in (("中止する", "2026-11-15T09:01:00+00:00"), ("公開する", "2026-11-16T09:01:00+00:00")):
            result = self.run_tool("hourly_state.py", "answered-many", stdin=json.dumps(
                {"id": question["id"], "answer": answer, "replace_reason": "本人が訂正した", "answered_at": when}))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.relay(answer, when)
        journal = [json.loads(line) for line in self.answers.read_text().split("\n") if line]
        self.assertEqual([item["note"] for item in journal if item["how"] == "send"], ["公開する", "中止する", "公開する"])

    def test_parallel_explicit_decision_wins_over_an_automatic_correction(self) -> None:
        asked = self.ask()
        self.relay("公開する", self.AT)
        answer = self.root / "manual.txt"
        answer.write_text("来週まで保留")
        explicit = [sys.executable, str(SCRIPTS / "lead_decisions.py"), "--decisions-file", str(self.log),
                    "record", "--decision", self.KEY, "--answer-file", str(answer)]
        correction = {"id": asked["id"], "answer": "中止する", "replace_reason": "本人が訂正した"}
        self.python(f"""
import io
import subprocess
import sys
from unittest.mock import patch

import hourly_state
import lead_decisions

records = lead_decisions.records
writer = None

def overlapping(path):
    global writer
    snapshot = list(records(path))
    if writer is None:
        writer = subprocess.Popen({explicit!r}, stdout=subprocess.DEVNULL)
        try:
            writer.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
    return iter(snapshot)

with patch.object(lead_decisions, "records", overlapping), patch.object(sys, "stdin", io.StringIO({json.dumps(correction)!r})):
    assert hourly_state.main(["answered-many"]) == 0
assert writer is not None and writer.wait(timeout=10) == 0
""")
        entries = [json.loads(line) for line in self.log.read_text().split("\n") if line]
        self.assertEqual(entries[-1]["answer"], "来週まで保留")
        self.assertIs(entries[-1]["from_ask"], False)

    def test_new_explicit_inbox_decision_validates_its_clock(self) -> None:
        self.ask()
        now = datetime.now(timezone(timedelta(hours=9)))
        stale = (now - timedelta(hours=2)).strftime("%H:%M")
        result = self.run_tool("inbox_read.py", "answered", self.ASK, "--note", "定時で回答",
                               "--decision", f"{self.KEY}={stale} に回答", "--state-file", str(self.state),
                               "--decisions-file", str(self.log), "--handed-off-file", str(self.handed),
                               "--handoffs-dir", str(self.root / "handoffs"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("minutes from answered_at", result.stderr)
        self.assertFalse(self.answers.exists())
        self.assertFalse(self.log.exists())

    def test_waiting_report_and_needs_user_are_visible_without_misclassifying_another_wait(self) -> None:
        rows = [{"path": "/w/worker", "repo": "skills", "class": "stalled",
                 "verdict": {"class": "blocked", "waits_on": "reviewer の報告。三浦さんへは連絡済み",
                             "needs_user": "", "next_step": "報告を読む"},
                 "claude": {"final_text": "待機中", "final_at": "2026-11-14T09:00:00Z"}}]
        scan = self.root / "scan.json"
        scan.write_text(json.dumps(rows))
        self.inbox.write_text("")
        args = ["stale-asks", "--from", str(scan), "--verdicts", str(self.root / "no-verdicts"),
                "--decisions-file", str(self.log), "--handed-off-file", str(self.handed),
                "--handoffs-dir", str(self.root / "handoffs"), "--claude-projects", str(self.root / "projects")]
        result = self.run_tool("hourly_state.py", *args)
        self.assertEqual(json.loads(result.stdout), [], result.stderr)
        self.write_lines(self.inbox, [
            {"id": "old", "ts": "2026-11-14T08:59:00Z", "kind": "done", "worktree": "reviewer"},
            {"id": "wrong", "ts": self.AT, "kind": "info", "worktree": "reviewer-extra"},
            {"id": "fresh", "ts": self.AT, "kind": "info", "worktree": "reviewer", "text": "確認済み"}])
        result = self.run_tool("hourly_state.py", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = json.loads(result.stdout)[0]
        self.assertEqual([item["id"] for item in row["waiting_reports"]], ["fresh"])
        self.assertEqual(row["next_step"], "報告を読む")
        summary = self.run_tool("hourly_state.py", *args, "--summary")
        self.assertIn("待ち先から届いた", summary.stdout)
        self.assertIn("fresh", summary.stdout)
        rows[0]["verdict"].update(needs_user="許可", waits_on="三浦さん")
        scan.write_text(json.dumps(rows))
        self.inbox.write_text("")
        result = self.run_tool("hourly_state.py", *args)
        self.assertEqual(json.loads(result.stdout)[0]["waits_on"], "三浦さん")

    def test_delivered_answer_updates_covering_question_and_all_keys_at_the_same_time(self) -> None:
        question = self.ask()
        self.write_lines(self.handed, [{"decision": self.KEY, "handed_off_at": self.AT, "ask_id": self.ASK}])
        # Call the public delivery boundary with isolated stores, as send does after acceptance.
        command = ("import answer_sync; answer_sync.record(" + repr([self.ASK]) +
                   ", '公開する', 'send', at=" + repr(self.AT) + ")")
        result = subprocess.run([sys.executable, "-c", command], cwd=SCRIPTS, env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(self.state.read_text())["questions"][question["id"]]
        recorded = json.loads(self.answers.read_text())
        decision = json.loads(self.log.read_text())
        self.assertEqual((state["answer"], recorded["note"], decision["answer"]), ("公開する",) * 3)
        self.assertEqual((state["answered_at"], recorded["ts"], decision["decided_at"]), (self.AT,) * 3)

    def test_explicit_answers_close_only_bound_parts_and_can_be_relayed_from_the_same_session(self) -> None:
        self.env["ORCA_TERMINAL_HANDLE"] = "term_fixture"
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "questions": [self.question, self.question]}])
        part = f"{self.ASK}:1"
        first = self.ask(key=f"answer:worker::{part}", covers=[f"answer:worker::{part}"])
        second = self.ask(key=f"answer:worker::{self.ASK}:2", covers=[f"answer:worker::{self.ASK}:2"])
        answer = self.root / "answer.txt"
        answer.write_text("公開する（23:00 の定時のタブで回答）")
        recorded = self.run_tool("hourly_state.py", "answered", "--id", first["id"],
                                 "--answer-file", str(answer), "--answered-at", self.AT)
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.assertEqual(json.loads(self.answers.read_text())["id"], part)

        command = f"import answer_sync; answer_sync.record([{part!r}], '公開する', 'send', at={self.AT!r})"
        other = subprocess.run([sys.executable, "-c", command], cwd=SCRIPTS,
                               env={**self.env, "CLAUDE_CODE_SESSION_ID": "another-session"},
                               capture_output=True, text=True, timeout=30)
        self.assertNotEqual(other.returncode, 0)
        self.assertIn("answer already recorded", other.stderr)
        relay = subprocess.run([sys.executable, "-c", command], cwd=SCRIPTS,
                               env={key: value for key, value in self.env.items() if key != "ORCA_TERMINAL_HANDLE"},
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(relay.returncode, 0, relay.stderr)
        self.assertEqual(json.loads(self.log.read_text())["answer"], answer.read_text())
        self.assertEqual(json.loads(self.answers.read_text().splitlines()[-1])["how"], "send")

        batch = self.run_tool("hourly_state.py", "answered-many", "--skip-recorded", stdin="\n".join(
            json.dumps({"id": question["id"], "answer": "待つ", "answered_at": self.AT})
            for question in (first, second)))
        self.assertEqual(batch.returncode, 0, batch.stderr)
        self.assertIn("行 1 は回答済み", batch.stderr)
        self.assertEqual([item["answer"] for item in json.loads(batch.stdout)], [answer.read_text(), "待つ"])
        self.assertEqual(json.loads(self.answers.read_text().splitlines()[-1])["id"], f"{self.ASK}:2")

    def test_cross_session_receipt_matches_numbered_answers_before_recording(self) -> None:
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "questions": [self.question, self.question]}])
        ids = [f"{self.ASK}:1", f"{self.ASK}:2"]
        notes = ["待つ", "先に確認する\n\n  10: 対象項目"]
        self.write_lines(self.answers, [{"id": ref, "how": "hourly_state.py answered", "note": note,
                                         "ts": self.AT, "sender": {"worktree": "/w/other", "session": "other"}}
                                        for ref, note in zip(ids, notes, strict=True)])
        call = f"import answer_sync; answer_sync.record({ids!r}, body, 'send')"
        self.python("body = '1: 待つ\\n2: 公開する'\ntry:\n    " + call +
                    "\nexcept ValueError:\n    pass\nelse:\n    raise AssertionError(body)")
        self.assertEqual(len(self.answers.read_text().splitlines()), 2)
        body = f"1: {notes[0]}\n2: {notes[1]}"
        self.python(f"body = {body!r}\n" + call)
        receipts = [r for r in map(json.loads, self.answers.read_text().splitlines()) if r["how"] == "send"]
        self.assertEqual([(r["id"], r["note"]) for r in receipts], list(zip(ids, notes, strict=True)))

    def test_whole_answer_yields_only_the_delivered_part(self) -> None:
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "questions": [self.question, self.question]}])
        self.write_lines(self.answers, [{"id": self.ASK, "how": "hourly_state.py answered",
                                         "note": "1:待つ\n\n  10: 項目\n2:確認する", "ts": self.AT,
                                         "sender": {"worktree": "/w/other", "session": "other"}}])
        ids = [f"{self.ASK}:1", f"{self.ASK}:2"]
        body = "1: 待つ\n\n  10: 項目\n2: 確認する"
        self.python(f"import answer_sync; answer_sync.record({ids!r}, {body!r}, 'send')")
        receipts = [r for r in map(json.loads, self.answers.read_text().splitlines()) if r["how"] == "send"]
        self.assertEqual([r["note"] for r in receipts], ["待つ\n\n  10: 項目", "確認する"])

    def test_extra_question_at_the_same_indent_holds_delivery(self) -> None:
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "worktree": "worker",
                                       "questions": [self.question, self.question]}])
        question = self.ask()
        answer = self.root / "answer.txt"
        answer.write_text("  1: 待つ\n  3: 取り消す\n  2: 確認する")
        result = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                               "--answer-file", str(answer), "--answered-at", self.AT, "--send", "/bin/echo")
        self.assertIn("自動配達を保留", result.stderr)
        self.assertFalse((self.root / "answer-deliveries").exists())

    def test_numbered_deliveries_leave_other_questions_open_and_complete_a_whole_ask(self) -> None:
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "questions": [self.question, self.question]}])
        whole = self.ask()
        first = self.ask(key=f"ask:worker::{self.ASK}:1", covers=[f"answer:worker::{self.ASK}:1"])
        self.write_lines(self.answers, [{"id": f"{self.ASK}:1", "how": "inbox_read.py answered", "note": "読んだ", "ts": self.AT}])
        def deliver(number: int, text: str) -> None:
            command = f"import answer_sync; answer_sync.record([{self.ASK + ':' + str(number)!r}], {text!r}, 'send', at={self.AT!r})"
            result = subprocess.run([sys.executable, "-c", command], cwd=SCRIPTS, env=self.env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        deliver(1, "公開する（{answered_at}）")
        questions = json.loads(self.state.read_text())["questions"]
        self.assertEqual(questions[first["id"]]["answer"], "公開する（18:01）")
        self.assertIsNone(questions[whole["id"]]["answer"])
        deliver(2, "待つ")
        questions = json.loads(self.state.read_text())["questions"]
        self.assertEqual(questions[whole["id"]]["answer"], "公開する（18:01）\n待つ")
        decisions = {item["decision"]: item for item in map(json.loads, self.log.read_text().splitlines())}
        self.assertEqual(decisions[self.KEY]["answer"], "公開する（18:01）\n待つ")

    def test_an_isolated_state_file_leaves_the_shared_ask_open(self) -> None:
        question = self.ask()
        copy = self.root / "copy.json"
        copy.write_bytes(self.state.read_bytes())
        answer = self.root / "answer.txt"
        answer.write_text("公開する")
        result = self.run_tool("hourly_state.py", "--state-file", str(copy), "answered",
                               "--id", question["id"], "--answer-file", str(answer), "--answered-at", self.AT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(copy.read_text())["questions"][question["id"]]["answer"], "公開する")
        self.assertIsNone(json.loads(self.state.read_text())["questions"][question["id"]]["answer"])
        self.assertFalse(self.answers.exists())

    def test_a_mistyped_ask_id_names_the_ask_sharing_its_first_eight_characters(self) -> None:
        mistyped = self.ASK[:-4] + "0000"
        result = self.run_tool("inbox_read.py", "answered", mistyped)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"no ask in the inbox has id {mistyped}", result.stderr)
        self.assertIn(self.ASK, result.stderr)
        self.assertFalse(self.answers.exists())

    def test_a_harness_inbox_subcommand_names_the_inbox_command_to_run(self) -> None:
        result = self.run_tool("inbox_read.py", "unanswered-handoffs", "--summary")
        self.assertEqual(result.returncode, 2)
        self.assertIn("inbox unanswered-handoffs --summary", result.stderr)

    def test_an_invalid_inbox_binding_rejects_the_batch_before_either_store_changes(self) -> None:
        keys = [f"answer:worker::{self.ASK}:{number}" for number in (1, 2)]
        questions = [self.ask(key=key, covers=[key]) for key in keys]
        before = self.state.read_bytes()
        result = self.run_tool("hourly_state.py", "answered-many", stdin="\n".join(
            json.dumps({"id": question["id"], "answer": "公開する", "answered_at": self.AT})
            for question in questions))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"no ask in the inbox has id {self.ASK}:2", result.stderr)
        self.assertIn("line 2", result.stderr)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertFalse(self.answers.exists())

    def test_a_corrected_hourly_answer_counts_when_a_delivery_completes_the_ask(self) -> None:
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "questions": [self.question, self.question]}])
        whole = self.ask()
        first = self.ask(key=f"answer:worker::{self.ASK}:1", covers=[f"answer:worker::{self.ASK}:1"])
        args = ("answered-many", "--skip-recorded")
        for note, extra in [("公開する", {}), ("待つ（{answered_at}）", {"replace_reason": "本人が訂正した"})]:
            record = self.run_tool("hourly_state.py", *args, stdin=json.dumps(
                {"id": first["id"], "answer": note, "answered_at": self.AT, **extra}))
            self.assertEqual(record.returncode, 0, record.stderr)
        self.assertEqual([item["note"] for item in map(json.loads, self.answers.read_text().splitlines())],
                         ["公開する", "待つ（18:01）"])
        command = ("import answer_sync; "
                   f"answer_sync.record([{self.ASK + ':2'!r}], '戻す', 'send', at='2026-11-14T11:01:00+00:00')")
        delivery = subprocess.run([sys.executable, "-c", command], cwd=SCRIPTS, env=self.env,
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(delivery.returncode, 0, delivery.stderr)
        self.assertEqual(json.loads(self.state.read_text())["questions"][whole["id"]]["answer"], "待つ（18:01）\n戻す")

    def test_relay_retry_keeps_the_correction_and_existing_delivery(self) -> None:
        question = self.ask()
        command = f"import answer_sync; answer_sync.record([{self.ASK!r}], '公開する', 'send', at={self.AT!r})"
        for replay in (False, True):
            result = subprocess.run([sys.executable, "-c", command], cwd=SCRIPTS, env=self.env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            if not replay:
                self.assertEqual(self.run_tool("hourly_state.py", "answered-many", stdin=json.dumps(
                    {"id": question["id"], "answer": "公開しない", "replace_reason": "本人が訂正した",
                     "answered_at": "2026-11-14T11:01:00+00:00"})).returncode, 0)
        probe = ("import inbox_read, lead_decisions, json; path = inbox_read.answers_path(); "
                 "print(json.dumps([inbox_read.answer_records(path), lead_decisions.ask_answers(path)]))")
        result = subprocess.run([sys.executable, "-c", probe], cwd=SCRIPTS, env=self.env,
                                capture_output=True, text=True, timeout=30, check=True)
        answers, deliveries = json.loads(result.stdout)
        self.assertEqual(answers[self.ASK]["note"], "公開しない")
        self.assertEqual(deliveries[self.ASK]["note"], "公開しない")
        self.assertEqual(deliveries[self.ASK]["delivery"]["note"], "公開する")
        self.assertEqual(len(self.answers.read_text().splitlines()), 2)
        self.assertEqual(json.loads(self.log.read_text().splitlines()[-1])["answer"], "公開しない")
        for text in ("公開しません", "公開しない", "公開する"):
            relay = (f"import answer_sync; answer_sync.record([{self.ASK!r}], {text!r}, 'send', "
                     "at='2026-11-14T12:01:00+00:00')")
            result = subprocess.run([sys.executable, "-c", relay], cwd=SCRIPTS, env=self.env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.answers.read_text().splitlines()), 3)
        self.assertEqual(json.loads(self.log.read_text().splitlines()[-1])["answer"], "公開しない")

    def test_a_whole_ask_relay_keeps_numbered_answers_under_their_own_keys(self) -> None:
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "questions": [self.question, self.question]}])
        self.ask()
        answers = {f"{self.KEY}:1": "第一案を公開する", f"{self.KEY}:2": "第二案は見送る"}
        items = [{"id": self.ask(key=key, covers=[key])["id"], "answer": text, "answered_at": self.AT}
                 for key, text in answers.items()]
        recorded = self.run_tool("hourly_state.py", "answered-many", stdin="\n".join(map(json.dumps, items)))
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        command = f"import answer_sync; answer_sync.record([{self.ASK!r}], '第一案だけ公開してください。', 'send', at={self.AT!r})"
        result = subprocess.run([sys.executable, "-c", command], cwd=SCRIPTS, env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        decisions = {item["decision"]: item["answer"] for item in map(json.loads, self.log.read_text().splitlines())}
        self.assertEqual(decisions, {**answers, self.KEY: "\n".join(answers.values())})

    def test_an_inbox_append_retry_keeps_the_original_answering_session(self) -> None:
        question = self.ask()
        line = json.dumps({"id": question["id"], "answer": "公開する", "answered_at": self.AT})
        failure = ("import sys, hourly_state, inbox_read; from unittest.mock import patch; "
                   "patch.object(inbox_read, 'record_answers', side_effect=OSError('fixture append error')).start(); "
                   "sys.exit(hourly_state.main(['answered-many']))")
        result = subprocess.run([sys.executable, "-c", failure], cwd=SCRIPTS, env=self.env, input=line,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertIn("行 1、質問 ID " + question["id"], result.stderr)
        origin = self.env["CLAUDE_CODE_SESSION_ID"]
        self.env["CLAUDE_CODE_SESSION_ID"] = "other-session"
        result = self.run_tool("hourly_state.py", "answered-many", "--skip-recorded", stdin=line)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.answers.read_text())["sender"]["session"], origin)

    def test_a_direct_ask_and_separate_cover_have_evidence_for_stale_asks(self) -> None:
        another = "b1234567-1234-4567-8888-123456789abc"
        with self.inbox.open("a") as stream:
            stream.write(json.dumps({"id": another, "kind": "ask"}) + "\n")
        scan = self.root / "scan.json"
        scan.write_text(json.dumps([{"path": "/w/worker", "repo": "", "class": "waiting",
                                     "claude": {"final_text": "公開しますか？", "final_at": "2026-11-14T09:00:00Z"}}]))
        asked = self.run_tool("hourly_state.py", "asked-many", "--no-comment", "--from", str(scan),
                              stdin=json.dumps({"ask": self.ASK, "decision": "publish", "question": "公開しますか？",
                                                "covers": [f"answer:other::{another}"], "asked_at": self.AT}))
        self.assertEqual(asked.returncode, 0, asked.stderr)
        recorded = self.run_tool("hourly_state.py", "answered-many", stdin=json.dumps(
            {"id": json.loads(asked.stdout)[0]["id"], "answer": "待つ", "answered_at": self.AT}))
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.assertEqual({item["id"] for item in map(json.loads, self.answers.read_text().splitlines())},
                         {self.ASK, another})
        result = self.run_tool("hourly_state.py", "stale-asks", "--from", str(scan),
                               "--verdicts", str(self.root / "no-verdicts"), "--claude-projects", str(self.root / "projects"))
        self.assertEqual(result.returncode, 0, result.stderr)
        row = json.loads(result.stdout)[0]
        self.assertEqual((row["state"], row["answer"]["text"]), ("stopped_after_answer", "待つ"))

    def test_lane_answers_settle_only_the_corresponding_hourly_questions_and_handoffs(self) -> None:
        questions = [self.question, {**self.question, "header": "宛先", "question": "宛先を選びますか？"}]
        ask = json.loads(self.inbox.read_text())
        self.write_lines(self.inbox, [{**ask, "questions": questions}])
        state_questions = [self.ask(key=f"{self.KEY}:{number}", covers=[f"{self.KEY}:{number}"])
                           for number in (1, 2)]
        scan = self.root / "scan.json"
        scan.write_text(json.dumps([{"path": "/w/worker", "repo": "", "class": "waiting",
                                     "claude": {"final_text": "公開しますか？", "final_at": ask["ts"]}}]))
        for answered in (1, 2):
            how = "triage-notify --answered" if answered == 1 else "send"
            with self.answers.open("a") as stream:
                stream.write(json.dumps({"id": f"{self.ASK}:{answered}", "ts": "2026-11-14T09:02:00Z",
                                         "how": how, "note": "回答確認"}) + "\n")
            pending = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "unanswered",
                                    "--handed-off-file", str(self.handed), "--state-file", str(self.state))
            self.assertEqual(pending.returncode, 0, pending.stderr)
            self.assertEqual([item["decision"] for item in json.loads(pending.stdout)["unanswered"]],
                             [f"{self.KEY}:2"] if answered == 1 else [])
            self.write_lines(self.handed, [
                {"decision": f"{self.KEY}:1", "ask_id": self.ASK, "handed_off_at": self.AT},
                {"decision": f"{self.KEY}:2", "handed_off_at": self.AT},
            ])
            stale = self.run_tool("hourly_state.py", "stale-asks", "--from", str(scan),
                                  "--verdicts", str(self.root / "no-verdicts"), "--claude-projects",
                                  str(self.root / "projects"), "--handed-off-file", str(self.handed))
            self.assertEqual(stale.returncode, 0, stale.stderr)
            row = json.loads(stale.stdout)[0]
            if answered == 1:
                self.assertEqual(row["state"], "unanswered")
                self.assertEqual(row["decisions"], [f"{self.KEY}:2"])
                self.assertNotIn(state_questions[0]["id"], [item["id"] for item in row["asking"]])
                self.assertIn(questions[1]["question"], row["question"])
                self.assertNotIn(questions[0]["question"], row["question"])
                asking = self.run_tool("hourly_state.py", "asking")
                self.assertEqual(asking.returncode, 0, asking.stderr)
                self.assertEqual([item["id"] for item in json.loads(asking.stdout)], [state_questions[1]["id"]])
                registered = self.run_tool("hourly_state.py", "pending")
                self.assertEqual(registered.returncode, 0, registered.stderr)
                self.assertEqual([item["id"] for item in json.loads(registered.stdout)["questions"]],
                                 [state_questions[1]["id"]])
            else:
                self.assertEqual(row["state"], "stopped_after_answer")

    def test_relay_waits_for_the_other_ask_in_the_same_hourly_question(self) -> None:
        original = json.loads(self.inbox.read_text())
        second = "b1234567-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [original, {**original, "id": second, "worktree": "worker-b"}])
        first_part, second_part = f"{self.ASK}:1", f"{second}:1"
        registered = self.ask(key="publish", covers=["publish", "notify"])
        state = json.loads(self.state.read_text())
        state["questions"][registered["id"]]["ask_id"] = first_part
        self.state.write_text(json.dumps(state))
        self.write_lines(self.handed, [
            {"decision": "publish", "ask_id": first_part, "handed_off_at": self.AT},
            {"decision": "notify", "ask_id": second_part, "handed_off_at": self.AT},
        ])

        self.relay("公開する", "2026-11-14T09:02:00Z", ask=first_part)
        state = json.loads(self.state.read_text())
        self.assertIsNone(state["questions"][registered["id"]]["answer"])
        self.assertEqual([item["id"] for item in json.loads(self.run_tool("hourly_state.py", "asking").stdout)],
                         [registered["id"]])

        self.relay("通知する", "2026-11-14T09:03:00Z", ask=second_part)
        state = json.loads(self.state.read_text())
        answer = state["questions"][registered["id"]]["answer"]
        self.assertIn("公開する", answer)
        self.assertIn("通知する", answer)
        self.assertEqual(json.loads(self.run_tool("hourly_state.py", "asking").stdout), [])

    def test_lane_answer_does_not_settle_an_unrelated_decision_key(self) -> None:
        unrelated = "remove:/w/other"
        registered = self.ask(covers=[self.KEY, unrelated])
        state = json.loads(self.state.read_text())
        state["questions"][registered["id"]]["ask_id"] = self.ASK
        self.state.write_text(json.dumps(state))
        self.write_lines(self.handed, [{"decision": f"{self.KEY}:1", "ask_id": self.ASK, "handed_off_at": self.AT}])
        self.write_lines(self.answers, [
            {"id": f"{self.ASK}:1", "ts": self.AT, "how": "inbox_read.py answered", "note": "読んだ"},
            {"id": self.ASK, "ts": self.AT, "how": "triage-notify --answered", "note": "待つ"},
        ])
        observed = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "unanswered",
                                 "--handed-off-file", str(self.handed), "--state-file", str(self.state))
        self.assertEqual(observed.returncode, 0, observed.stderr)
        result = json.loads(observed.stdout)
        self.assertIn(unrelated, [item["decision"] for item in result["unanswered"]])
        self.assertIn(f"{self.KEY}:1", [item["decision"] for item in result["settled"]])

    def test_an_ambiguous_handoff_stays_pending_until_its_selected_ask_is_answered(self) -> None:
        original = json.loads(self.inbox.read_text())
        new = {**original, "id": "b1234567-1234-4567-8888-123456789abc", "worktree": "new-worker"}
        self.write_lines(self.inbox, [original, new])
        key = "publish-notify"
        scan = self.root / "scan.json"
        rows = [{"path": f"/w/{report['worktree']}", "repo": "", "class": "waiting",
                 "claude": {"final_text": report["text"], "final_at": report["ts"]}} for report in (original, new)]
        scan.write_text(json.dumps(rows))
        registrations = []
        for report in (original, new):
            registered = self.run_tool("hourly_state.py", "asked-many", "--no-comment", "--from", str(scan),
                                       stdin=json.dumps({"ask": report["id"], "decision": key, "question": report["text"],
                                                         "asked_at": self.AT}))
            self.assertEqual(registered.returncode, 0, registered.stderr)
            registrations.append(json.loads(registered.stdout)[0]["id"])
        old_answer = {"id": self.ASK, "ts": self.AT, "how": "triage-notify --answered", "note": "待つ"}
        self.write_lines(self.answers, [old_answer])
        handoff = {"decision": key, "handed_off_at": self.AT}
        self.write_lines(self.handed, [handoff])
        decision = ("lead_decisions.py", "--decisions-file", str(self.log), "unanswered")
        pending = self.run_tool(*decision)
        self.assertEqual(pending.returncode, 0, pending.stderr)
        self.assertEqual([item["decision"] for item in json.loads(pending.stdout)["unanswered"]], [key])

        recorded = self.run_tool("hourly_state.py", "answered-many", stdin=json.dumps(
            {"id": registrations[0], "answer": "待つ", "answered_at": self.AT}))
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.write_lines(self.handed, [handoff, {**handoff, "ask_id": new["id"]}])
        scan.write_text(json.dumps(rows[:1]))
        stale = ("hourly_state.py", "stale-asks", "--from", str(scan), "--verdicts", str(self.root / "no-verdicts"))
        rescan = self.run_tool(*stale)
        self.assertEqual(rescan.returncode, 0, rescan.stderr)
        pending_rows = [item for item in json.loads(rescan.stdout) if item["state"] == "unanswered"]
        self.assertEqual([(item["name"], item["decisions"]) for item in pending_rows], [("new-worker", [key])])
        self.assertEqual(pending_rows[0]["ask"]["question_numbers"], [1])
        self.assertEqual([item["row"] for item in pending_rows[0]["asking"]], ["/w/new-worker"])
        display = self.run_tool("hourly_state.py", "asking")
        self.assertEqual(display.returncode, 0, display.stderr)
        self.assertEqual([item["row"] for item in json.loads(display.stdout)], ["/w/new-worker"])

        self.write_lines(self.answers, [old_answer, {**old_answer, "id": new["id"], "note": "公開する"}])
        self.assertEqual([item["state"] for item in json.loads(self.run_tool(*stale).stdout)], ["stopped_after_answer"])
        self.assertEqual(json.loads(self.run_tool(*decision).stdout)["unanswered"], [])

    def test_relaying_an_old_answer_cannot_close_the_reassigned_question(self) -> None:
        old = json.loads(self.inbox.read_text())
        new = {**old, "id": "b1234567-1234-4567-8888-123456789abc", "worktree": "new-worker"}
        self.write_lines(self.inbox, [old, new])
        scan = self.root / "scan.json"
        scan.write_text(json.dumps([{"path": f"/w/{report['worktree']}", "repo": ""} for report in (old, new)]))
        old_ref, new_ref = f"{self.ASK}:1", f"{new['id']}:1"
        key = f"{self.KEY}:1"
        items = [{"ask": old_ref, "decision": key, "question": old["text"], "asked_at": self.AT},
                 {"ask": new_ref, "decision": "new-question", "covers": [key], "question": new["text"], "asked_at": self.AT}]
        registered = self.run_tool("hourly_state.py", "asked-many", "--no-comment", "--from", str(scan),
                                   stdin="\n".join(map(json.dumps, items)))
        self.assertEqual(registered.returncode, 0, registered.stderr)
        handoff = {"decision": key, "handed_off_at": self.AT}
        self.write_lines(self.handed, [{**handoff, "ask_id": ref} for ref in (old_ref, new_ref)])
        original, selected = [item["id"] for item in json.loads(registered.stdout)]
        self.python(f"import answer_sync; answer_sync.record([{old_ref!r}], '待つ', 'send', at={self.AT!r})")
        questions = json.loads(self.state.read_text())["questions"]
        self.assertEqual(questions[original]["answer"], "待つ")
        self.assertIsNone(questions[selected]["answer"])

        self.python(f"import answer_sync; answer_sync.record([{new_ref!r}], '公開する', 'send', at={self.AT!r})")
        questions = json.loads(self.state.read_text())["questions"]
        self.assertEqual(questions[selected]["answer"], "公開する")
        for registration, correction, expected in ((original, "公開を見送る", "公開する"),
                                                    (selected, "公開を延期する", "公開を延期する")):
            corrected = self.run_tool("hourly_state.py", "answered-many", stdin=json.dumps(
                {"id": registration, "answer": correction, "replace_reason": "本人が訂正した",
                 "answered_at": "2026-11-14T09:05:00Z"}))
            self.assertEqual(corrected.returncode, 0, corrected.stderr)
            decisions = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "show")
            self.assertEqual(decisions.returncode, 0, decisions.stderr)
            self.assertEqual(next(item["answer"] for item in json.loads(decisions.stdout) if item["decision"] == key), expected)

    def test_stale_asks_keeps_only_questions_that_were_not_withdrawn(self) -> None:
        second = {**self.question, "header": "宛先", "question": "宛先を選びますか？"}
        ask = json.loads(self.inbox.read_text())
        withdrawal = {**ask, "id": "b1234567-1234-4567-8888-123456789abc", "ts": self.AT,
                      "kind": "info", "questions": [], "text": "第一問を取り下げます", "withdraws": [f"{self.ASK}:1"]}
        self.write_lines(self.inbox, [{**ask, "questions": [self.question, second]}, withdrawal])
        scan = self.root / "scan.json"
        scan.write_text(json.dumps([{"path": "/w/worker", "repo": "", "class": "waiting",
                                     "claude": {"final_text": ask["text"], "final_at": ask["ts"]}}]))
        args = ("hourly_state.py", "stale-asks", "--from", str(scan),
                "--verdicts", str(self.root / "no-verdicts"), "--claude-projects", str(self.root / "projects"))
        pending = self.run_tool(*args)
        self.assertEqual(pending.returncode, 0, pending.stderr)
        self.assertEqual(json.loads(pending.stdout)[0]["ask"]["question_numbers"], [2])
        self.write_lines(self.answers, [{"id": f"{self.ASK}:1", "ts": self.AT,
                                        "how": "inbox_read.py answered", "note": "確認済み"},
                                       {"id": f"{self.ASK}:1", "ts": self.AT,
                                        "how": "triage-notify --withdraws", "note": "第一問を取り下げます"},
                                       {"id": f"{self.ASK}:2", "ts": self.AT,
                                        "how": "triage-notify --answered", "note": "本社"}])
        resolved = self.run_tool(*args)
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        self.assertEqual([row["state"] for row in json.loads(resolved.stdout)], ["stopped_after_answer"])
        self.write_lines(self.handed, [{"decision": self.KEY, "ask_id": self.ASK, "handed_off_at": self.AT},
                                      {"decision": f"{self.KEY}:1", "ask_id": f"{self.ASK}:1", "handed_off_at": self.AT}])
        handoff = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "unanswered",
                                "--handed-off-file", str(self.handed), "--state-file", str(self.state))
        self.assertEqual(handoff.returncode, 0, handoff.stderr)
        self.assertEqual({row["decision"] for row in json.loads(handoff.stdout)["settled"]}, {self.KEY, f"{self.KEY}:1"})
        self.write_lines(self.log, [{"id": "old-answer", "decision": self.KEY, "answer": "本社へ中継済み",
                                     "decided_at": "2026-11-14T09:03:00+00:00", "from_ask": True}])
        new = {**ask, "id": "c1234567-1234-4567-8888-123456789abc", "ts": "2026-11-14T09:02:00+00:00"}
        with self.handed.open("a") as stream:
            stream.write(json.dumps({"decision": self.KEY, "ask_id": new["id"], "handed_off_at": new["ts"]}) + "\n")
        still_answered = self.run_tool(*args)
        self.assertEqual(still_answered.returncode, 0, still_answered.stderr)
        self.assertNotIn("unanswered", [row["state"] for row in json.loads(still_answered.stdout)])
        for imported in (False, True):
            with self.subTest(imported=imported):
                if imported:
                    with self.inbox.open("a") as stream:
                        stream.write(json.dumps(new) + "\n")
                reopened = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "unanswered",
                                         "--handed-off-file", str(self.handed), "--state-file", str(self.state))
                self.assertEqual(reopened.returncode, 0, reopened.stderr)
                self.assertEqual([row["decision"] for row in json.loads(reopened.stdout)["unanswered"]], [self.KEY])

    def test_a_withdrawal_settles_the_part_with_an_undelivered_lead_answer(self) -> None:
        ask = json.loads(self.inbox.read_text())
        self.write_lines(self.inbox, [{**ask, "questions": [self.question, self.question]}])
        self.write_lines(self.handed, [{"decision": f"{self.KEY}:1", "handed_off_at": self.AT},
                                      {"decision": f"{self.KEY}:2", "handed_off_at": self.AT}])
        part = {"id": f"{self.ASK}:1", "ts": self.AT}
        for withdrawal, pending in ((part["id"], [f"{self.KEY}:2"]), (self.ASK, [])):
            with self.subTest(withdrawal=withdrawal):
                self.write_lines(self.answers, [{**part, "how": "hourly_state.py answered", "note": "公開する"},
                                                {**part, "id": withdrawal, "how": "triage-notify --withdraws", "note": "取り下げ"}])
                output = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "unanswered")
                self.assertEqual(output.returncode, 0, output.stderr)
                result = json.loads(output.stdout)
                self.assertEqual([item["decision"] for item in result["unanswered"]], pending)
                self.assertEqual(result["settled"][0]["answer"]["how"], "triage-notify --withdraws")

    def test_a_partial_relay_preserves_the_hourly_answer_and_records_an_explicit_key(self) -> None:
        self.env["ORCA_TERMINAL_HANDLE"] = "term_fixture"
        other = "b1234567-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [{"id": ask_id, "kind": "ask"} for ask_id in (self.ASK, other)])
        key = "keep:/w/current"
        question = self.ask(covers=[self.KEY, f"answer:worker::{other}", key])
        answer = "両方とも公開する"
        self.assertEqual(self.run_tool("hourly_state.py", "answered-many", stdin=json.dumps(
            {"id": question["id"], "answer": answer, "answered_at": self.AT})).returncode, 0)
        command = ("import answer_sync; "
                   f"answer_sync.record([{other!r}], '公開する', 'send', at={self.AT!r}, "
                   f"decisions={ {key: '維持する'}!r})")
        delivery = subprocess.run([sys.executable, "-c", command], cwd=SCRIPTS, env=self.env,
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(delivery.returncode, 0, delivery.stderr)
        self.assertEqual(json.loads(self.state.read_text())["questions"][question["id"]]["answer"], answer)
        self.assertEqual({item["decision"]: item["answer"] for item in map(json.loads, self.log.read_text().splitlines())}
                         [key], "維持する")

    def test_mixed_decisions_wait_for_every_cover_and_a_replay_preserves_a_newer_correction(self) -> None:
        question = self.ask(covers=[self.KEY, "remove:/w/other"])
        def deliver() -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-c", f"import answer_sync; answer_sync.record([{self.ASK!r}], '公開する', 'send', at={self.AT!r})"],
                                  cwd=SCRIPTS, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(deliver().returncode, 0)
        self.assertIsNone(json.loads(self.state.read_text())["questions"][question["id"]]["answer"])
        with self.log.open("a") as stream:
            stream.write(json.dumps({"id": "correction", "decision": self.KEY, "answer": "止める",
                                     "decided_at": "2026-11-14T09:05:00+00:00"}) + "\n")
        before = self.log.read_text()
        replay = deliver()
        self.assertNotEqual(replay.returncode, 0)
        self.assertIn("newer lead decision", replay.stderr)
        self.assertEqual(self.log.read_text(), before)

    def test_an_existing_explicit_decision_is_used_for_the_linked_hourly_answer(self) -> None:
        question = self.ask()
        self.write_lines(self.log, [{"id": "decision", "decision": self.KEY, "answer": "待つ", "decided_at": self.AT}])
        command = (f"import answer_sync; answer_sync.record([{self.ASK!r}], '公開する', 'send', "
                   "at='2026-11-14T10:01:00+00:00')")
        result = subprocess.run([sys.executable, "-c", command], cwd=SCRIPTS, env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.state.read_text())["questions"][question["id"]]["answer"], "待つ")
        self.assertEqual(json.loads(self.log.read_text())["answer"], "待つ")

    def test_keyed_handoff_requires_each_answer_and_writes_nothing_on_missing_key(self) -> None:
        self.env["TMPDIR"] = str(self.root)
        text = "merge:repo#1\nkeep:/w/a\n—— 送る直前に道具が足した事実 ——"
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "text": text}])
        self.write_lines(self.handed, [{"decision": key, "handed_off_at": self.AT} for key in ("merge:repo#1", "keep:/w/a")])
        args = ["answered", self.ASK, "--note", "別のタブで答えた", "--state-file", str(self.state),
                "--decisions-file", str(self.log), "--handed-off-file", str(self.handed),
                "--handoffs-dir", str(self.root / "handoffs")]
        first = self.root / "first.jsonl"
        self.write_lines(first, [{"decision": "merge:repo#1", "answer": "merge する"}])
        refused = self.run_tool("inbox_read.py", *args, "--decision-file", str(first))
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("keep:/w/a", refused.stderr)
        self.assertFalse(self.answers.exists())
        self.assertFalse(self.log.exists())
        retry = shlex.split(next(line for line in refused.stderr.splitlines() if "--decision-file" in line))
        self.write_lines(Path(retry[-1]), [{"decision": "keep:/w/a", "answer": "残す"}])
        result = self.run_tool("inbox_read.py", *retry[2:])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["answer"] for item in map(json.loads, self.log.read_text().splitlines())], ["merge する", "残す"])

    def handoff_args(self, *keys: str) -> list[str]:
        self.env["TMPDIR"] = str(self.root)
        text = "\n".join((*keys, "—— 送る直前に道具が足した事実 ——"))
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "text": text, "ts": self.AT}])
        self.write_lines(self.handed, [{"decision": key, "handed_off_at": self.AT} for key in keys])
        return ["answered", self.ASK, "--note", "別のタブで答えた", "--decisions-file", str(self.log),
                "--handed-off-file", str(self.handed),
                "--state-file", str(self.state), "--handoffs-dir", str(self.root / "handoffs")]

    def test_decision_file_syncs_at_the_decision_time_only_to_earlier_questions(self) -> None:
        first, second = "keep:/w/a", "keep:/w/b"
        args = self.handoff_args(first, second)
        earlier = self.ask(covers=[first])
        later = self.ask(key="review", covers=[second])
        data = json.loads(self.state.read_text())
        data["questions"][later["id"]]["asked_at"] = "2026-11-14T09:05:00+00:00"
        self.state.write_text(json.dumps(data))
        file = self.root / "decisions.jsonl"
        when = "2026-11-14T09:03:00+00:00"
        self.write_lines(file, [{"decision": key, "answer": "残す", "decided_at": when} for key in (first, second)])
        result = self.run_tool("inbox_read.py", *args, "--decision-file", str(file))
        self.assertEqual(result.returncode, 0, result.stderr)
        questions = json.loads(self.state.read_text())["questions"]
        self.assertIsNone(questions[later["id"]]["answer"])
        self.assertEqual(questions[earlier["id"]]["answered_at"], when)
        self.assertEqual(json.loads(self.answers.read_text())["ts"], when)

    def test_batch_keeps_each_handoff_time_separate_from_an_ordinary_ask(self) -> None:
        first, second = "keep:/w/a", "keep:/w/b"
        args = self.handoff_args(first, second)
        other = "b1234567-1234-4567-8888-123456789abc"
        ordinary = "c1234567-1234-4567-8888-123456789abc"
        args[1] = ",".join([self.ASK, other, ordinary])
        report = json.loads(self.inbox.read_text())
        self.write_lines(self.inbox, [
            {**report, "text": report["text"].replace(second, "")},
            {**report, "id": other, "text": report["text"].replace(first, "")},
            {"id": ordinary, "ts": "2026-11-14T09:04:00Z", "kind": "ask", "text": "公開しますか？"}])
        file = self.root / "decisions.jsonl"
        times = ["2026-11-14T09:03:00+00:00", "2026-11-14T09:05:00+00:00"]
        self.write_lines(file, [{"decision": key, "answer": "残す", "decided_at": stamp}
                                for key, stamp in zip((first, second), times, strict=True)])
        start = datetime.now(timezone.utc).replace(microsecond=0)
        for extra in (["--decision-file", str(file)], []):
            result = self.run_tool("inbox_read.py", *args, *extra)
            self.assertEqual(result.returncode, 0, result.stderr)
        a, b, c = map(json.loads, self.answers.read_text().splitlines())
        self.assertEqual([(row["id"], row["ts"]) for row in (a, b)], [(self.ASK, times[0]), (other, times[1])])
        self.assertEqual(c["id"], ordinary)
        self.assertGreaterEqual(datetime.fromisoformat(c["ts"]), start)

    def test_combining_stamped_decisions_keeps_the_time_of_each_answer(self) -> None:
        first, second = "keep:/w/a", "keep:/w/b"
        args = self.handoff_args(first, second)
        question = self.ask(covers=[first, second])
        file = self.root / "decisions.jsonl"
        self.write_lines(file, [
            {"decision": first, "answer": "{answered_at} 残す", "decided_at": "2026-11-14T09:03:00Z"},
            {"decision": second, "answer": "{answered_at} 保留", "decided_at": "2026-11-14T09:15:00Z"}])
        state_before = self.state.read_bytes()
        queried = self.run_tool("inbox_read.py", *args[:2], *args[4:])
        self.assertEqual(queried.returncode, 2, queried.stderr)
        self.assertEqual(self.state.read_bytes(), state_before)
        self.assertFalse(self.log.exists())
        for extra in (["--decision-file", str(file)], []):
            result = self.run_tool("inbox_read.py", *args, *extra)
            self.assertEqual(result.returncode, 0, result.stderr)
        saved = json.loads(self.state.read_text())["questions"][question["id"]]
        self.assertEqual(saved["answer"], "18:03 残す\n18:15 保留")
        self.assertEqual(saved["answered_at"], "2026-11-14T09:15:00+00:00")
        self.assertEqual(json.loads(self.answers.read_text())["ts"], saved["answered_at"])

    def test_a_question_combines_decisions_across_separate_handoffs_by_their_own_times(self) -> None:
        first, second = "keep:/w/a", "keep:/w/b"
        args = self.handoff_args(first, second)
        other = "b1234567-1234-4567-8888-123456789abc"
        report = json.loads(self.inbox.read_text())
        self.write_lines(self.inbox, [
            {**report, "text": report["text"].replace(second, "")},
            {**report, "id": other, "text": report["text"].replace(first, "")}])
        question = self.ask(covers=[first, second])
        file = self.root / "decisions.jsonl"
        for ask_id, key, text, at in [(self.ASK, first, "残す", "2026-11-14T09:03:00Z"),
                                      (other, second, "保留", "2026-11-14T09:15:00Z")]:
            args[1] = ask_id
            self.write_lines(file, [{"decision": key, "answer": "{answered_at} " + text, "decided_at": at}])
            result = self.run_tool("inbox_read.py", *args, "--decision-file", str(file))
            self.assertEqual(result.returncode, 0, result.stderr)
            saved = json.loads(self.state.read_text())["questions"][question["id"]]
            if ask_id == self.ASK:
                self.assertIsNone(saved["answer"])
            else:
                self.assertEqual(saved["answer"], "18:03 残す\n18:15 保留")
                self.assertEqual(saved["answered_at"], "2026-11-14T09:15:00+00:00")

    def test_a_later_question_does_not_invalidate_an_answer_to_the_original_handoff(self) -> None:
        key = "keep:/w/a"
        args = self.handoff_args(key)
        question = self.ask(covers=[key])
        data = json.loads(self.state.read_text())
        data["questions"][question["id"]]["asked_at"] = "2026-11-14T09:04:00Z"
        self.state.write_text(json.dumps(data))
        when = "2026-11-14T09:03:00+00:00"
        self.write_lines(self.log, [{"id": "old", "decision": key, "answer": "残す", "decided_at": when}])
        before = self.log.read_bytes()
        for _ in range(2):
            result = self.run_tool("inbox_read.py", *args)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.answers.read_text())["ts"], when)
        self.assertIsNone(json.loads(self.state.read_text())["questions"][question["id"]]["answer"])
        self.assertEqual(self.log.read_bytes(), before)

    def test_replaying_an_untimed_file_does_not_answer_a_later_handoff(self) -> None:
        key = "keep:/w/a"
        args = self.handoff_args(key)
        original = json.loads(self.inbox.read_text())
        later = "b1234567-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [original, {**original, "id": later, "ts": "2026-11-14T09:04:00Z"}])
        file = self.root / "decisions.jsonl"
        for stamp in ({"decided_at": "2026-11-14T09:03:00Z"}, {}):
            self.write_lines(file, [{"decision": key, "answer": "{answered_at} 残す", **stamp}])
            result = self.run_tool("inbox_read.py", *args, "--decision-file", str(file))
            self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_tool("inbox_read.py", "answered", later, *args[2:])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("未回答", result.stderr)
        self.assertEqual(json.loads(self.log.read_text())["answer"], "18:03 残す")
        self.assertEqual(json.loads(self.answers.read_text())["id"], self.ASK)

        result = self.run_tool("inbox_read.py", "answered", later, *args[2:], "--decision", f"{key}=保留")
        self.assertEqual(result.returncode, 0, result.stderr)
        before = self.log.read_bytes(), self.answers.read_bytes()
        replay = self.run_tool("inbox_read.py", *args, "--decision-file", str(file))
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual((self.log.read_bytes(), self.answers.read_bytes()), before)

    def test_retry_command_with_inline_and_file_answers_preserves_each_handoff(self) -> None:
        first, second = "keep:/w/a", "keep:/w/b"
        args = self.handoff_args(first, second)
        original = json.loads(self.inbox.read_text())
        regular = {**original, "id": "c1234567-1234-4567-8888-123456789abc", "text": "次に進めますか"}
        self.write_lines(self.inbox, [original, regular])
        batch = [args[0], f"{self.ASK},{regular['id']}", *args[2:]]
        refused = self.run_tool("inbox_read.py", *batch, "--decision", f"{second}=継続", "--note", "初回")
        retry = shlex.split(refused.stderr.splitlines()[-1])
        self.write_lines(Path(retry[-1]), [{"decision": first, "answer": "残す"}])
        later = "b1234567-1234-4567-8888-123456789abc"
        for command in [retry[2:], [*args, "--decision", f"{first}=調査", "--note", "訂正"]]:
            result = self.run_tool("inbox_read.py", *command)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.write_lines(self.inbox, [original, regular, {**original, "id": later, "ts": "2026-11-14T09:04:00Z"}])
        result = self.run_tool("inbox_read.py", "answered", later, *args[2:], "--decision", f"{first}=保留",
                               "--decision", f"{second}=中止")
        self.assertEqual(result.returncode, 0, result.stderr)
        before = self.log.read_bytes(), self.answers.read_bytes()
        replay = self.run_tool("inbox_read.py", *retry[2:])
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual((self.log.read_bytes(), self.answers.read_bytes()), before)

    def test_an_untimed_replay_keeps_a_correction_even_when_another_key_determines_the_mark_time(self) -> None:
        key, second = "keep:/w/a", "keep:/w/b"
        args = self.handoff_args(key, second)
        file = self.root / "decisions.jsonl"
        for answer, stamp in (("{answered_at} 残す", "2026-11-14T09:03:00Z"), ("保留", "2026-11-14T09:04:00Z")):
            self.write_lines(file, [{"decision": key, "answer": answer, "decided_at": stamp},
                                    {"decision": second, "answer": "削除しない", "decided_at": "2026-11-14T09:05:00Z"}])
            result = self.run_tool("inbox_read.py", *args, "--decision-file", str(file))
            self.assertEqual(result.returncode, 0, result.stderr)
        before = self.log.read_bytes(), self.answers.read_bytes()
        original = json.loads(self.inbox.read_text())
        later = "b1234567-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [original, {**original, "id": later, "ts": "2026-11-14T09:06:00Z",
                                               "text": original["text"].replace(second, "")}])
        self.write_lines(file, [{"decision": key, "answer": "{answered_at} 残す"}])
        replay = self.run_tool("inbox_read.py", *args, "--decision-file", str(file))
        self.assertEqual(replay.returncode, 0, replay.stderr)
        pending = self.run_tool("inbox_read.py", "answered", later, *args[2:])
        self.assertEqual(pending.returncode, 1, pending.stderr)
        self.assertEqual((self.log.read_bytes(), self.answers.read_bytes()), before)

    def test_an_undated_handoff_needs_its_own_first_answer_before_reusing_the_template(self) -> None:
        key = "keep:/w/a"
        args = self.handoff_args(key)
        report = json.loads(self.inbox.read_text())
        del report["ts"]
        self.write_lines(self.inbox, [report])
        question = self.ask(covers=[key])
        old = {"id": "old", "decision": key, "answer": "残す", "decided_at": "2026-11-14T09:00:00Z"}
        self.write_lines(self.log, [old])
        refused = self.run_tool("inbox_read.py", *args)
        self.assertEqual(refused.returncode, 1)
        retry = shlex.split(refused.stderr.splitlines()[-1])
        self.write_lines(Path(retry[-1]), [{"decision": key, "answer": "残す"}])
        for _ in range(2):
            result = self.run_tool("inbox_read.py", *retry[2:])
            self.assertEqual(result.returncode, 0, result.stderr)
        saved = json.loads(self.state.read_text())["questions"][question["id"]]
        self.assertEqual(saved["answer"], "残す")
        self.assertEqual(json.loads(self.answers.read_text())["ts"], saved["answered_at"])
        self.assertEqual([json.loads(line)["decided_at"] for line in self.log.read_text().splitlines()],
                         [old["decided_at"], saved["answered_at"]])

    def test_explicit_time_is_preserved_on_an_undated_handoff_even_if_the_answer_matches(self) -> None:
        key = "keep:/w/a"
        args = self.handoff_args(key)
        report = json.loads(self.inbox.read_text())
        del report["ts"]
        self.write_lines(self.inbox, [report])
        old = {"id": "old", "decision": key, "answer": "残す", "decided_at": "2026-11-14T09:00:00Z"}
        self.write_lines(self.log, [old])
        file = self.root / "decisions.jsonl"
        when = "2026-11-14T09:05:00+00:00"
        self.write_lines(file, [{"decision": key, "answer": "残す", "decided_at": when}])
        for _ in range(2):
            result = self.run_tool("inbox_read.py", *args, "--decision-file", str(file))
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([json.loads(line)["decided_at"] for line in self.log.read_text().splitlines()],
                         [old["decided_at"], when])
        self.assertEqual(json.loads(self.answers.read_text())["ts"], when)

    def test_repeated_answer_after_a_new_question_supersedes_the_earlier_decision(self) -> None:
        key = "keep:/w/a"
        args = self.handoff_args(key)
        question = self.ask(covers=[key])
        data = json.loads(self.state.read_text())
        data["questions"][question["id"]]["asked_at"] = "2026-11-14T09:04:00Z"
        self.state.write_text(json.dumps(data))
        old = {"id": "old", "decision": key, "answer": "残す", "decided_at": "2026-11-14T09:03:00Z"}
        self.write_lines(self.log, [old])
        file = self.root / "decisions.jsonl"
        when = "2026-11-14T09:05:00+00:00"
        self.write_lines(file, [{"decision": key, "answer": "残す", "decided_at": when}])
        for extra in (["--decision-file", str(file)], []):
            result = self.run_tool("inbox_read.py", *args, *extra)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([json.loads(line)["decided_at"] for line in self.log.read_text().splitlines()],
                         [old["decided_at"], when])
        self.assertEqual(json.loads(self.state.read_text())["questions"][question["id"]]["answered_at"], when)
        self.assertEqual(json.loads(self.answers.read_text())["ts"], when)

    def test_handoff_retry_validates_all_decisions_before_recording_any(self) -> None:
        first, second = "keep:/w/a", "keep:/w/b"
        args = self.handoff_args(first, second)
        refused = self.run_tool("inbox_read.py", *args)
        self.assertEqual(refused.returncode, 1)
        commands = [shlex.split(line) for line in refused.stderr.splitlines() if " --decisions-file " in line]
        template = next(self.root.glob("decisions-*.jsonl"))
        self.write_lines(template, [{"decision": first, "answer": "残す"},
                                    {"decision": second, "answer": "残す", "decided_at": self.AT}])
        results = [self.run_tool(command[1], *command[2:]) for command in commands]
        result = results[-1]
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.answers.exists())
        self.assertIn("decided_at", result.stderr)

    def test_repeated_answer_after_a_new_handoff_is_recorded_once_and_reusable(self) -> None:
        key = "keep:/w/a"
        args = self.handoff_args(key)
        old = {"id": "old", "decision": key, "answer": "残す", "decided_at": "2026-11-14T09:00:00Z"}
        self.write_lines(self.log, [old])
        file = self.root / "decisions.jsonl"
        when = "2026-11-14T09:04:00+00:00"
        self.write_lines(file, [{"decision": key, "answer": "残す", "decided_at": when}])
        for extra in (["--decision-file", str(file)], ["--decision-file", str(file)], []):
            result = self.run_tool("inbox_read.py", *args, *extra)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([json.loads(line)["decided_at"] for line in self.log.read_text().splitlines()],
                         [old["decided_at"], when])
        self.assertEqual(json.loads(self.answers.read_text())["ts"], when)

    def test_handoff_does_not_reuse_an_automatic_send_without_provenance(self) -> None:
        key = "keep:/w/a"
        args = self.handoff_args(key)
        self.write_lines(self.handed, [{"decision": key, "handed_off_at": self.AT, "ask_id": self.ASK}])
        at = "2026-11-14T09:04:00+00:00"
        self.write_lines(self.log, [{"id": "old", "decision": key, "answer": "残す", "decided_at": at}])
        self.write_lines(self.answers, [{"id": self.ASK, "note": "残す", "ts": at, "how": "send"}])
        before = self.answers.read_bytes()
        refused = self.run_tool("inbox_read.py", *args)
        self.assertEqual(refused.returncode, 1)
        self.assertIn(key, refused.stderr)
        self.assertEqual(self.answers.read_bytes(), before)

    def test_handoff_retry_only_needs_unanswered_keys_and_preserves_the_decision_record(self) -> None:
        first, second = "keep:/w/a", "remove:/w/b"
        args = self.handoff_args(first, second)
        self.write_lines(self.log, [
            {"id": "a", "decision": first, "answer": "残す", "decided_at": "2026-11-14T09:03:00Z"},
            {"id": "b", "decision": second, "answer": "保留", "decided_at": "2026-11-14T09:00:00Z"}])
        refused = self.run_tool("inbox_read.py", *args)
        self.assertEqual(refused.returncode, 1)
        self.assertIn(f"記録済み: {first}（18:03）", refused.stderr)
        template = Path(shlex.split(refused.stderr.splitlines()[-1])[-1])
        self.assertEqual(json.loads(template.read_text()), {"decision": second, "answer": ""})
        self.assertFalse(self.answers.exists())
        answer = {"decision": second, "answer": "削除を許可", "decided_at": "2026-11-14T09:04:00Z", "approve": True}
        before = self.log.read_bytes()
        for invalid in ([answer, answer], [answer, {"decision": first, "answer": ""}],
                        [{**answer, "decided_at": self.AT}]):
            self.write_lines(template, invalid)
            result = self.run_tool("inbox_read.py", *args, "--decision-file", str(template))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.log.read_bytes(), before)
            self.assertFalse(self.answers.exists())
        self.write_lines(template, [answer])
        result = self.run_tool("inbox_read.py", *args, "--decision-file", str(template))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.answers.read_text())["id"], self.ASK)
        saved = self.log.read_bytes()
        first_row, old, latest = map(json.loads, saved.splitlines())
        self.assertEqual((first_row["id"], old["id"]), ("a", "b"))
        self.assertTrue(latest["removal"]["approve"])
        self.assertEqual(latest["decided_at"], "2026-11-14T09:04:00+00:00")
        retry = self.run_tool("inbox_read.py", *args)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.log.read_bytes(), saved)

    def test_saved_handoff_decisions_override_incidental_keys_and_its_note_does_not_become_the_answer(self) -> None:
        text = "残す判断を伺う\n—— 送る直前に道具が足した事実 ——\n報告: merge:repo#1 は回答済み"
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "text": text}])
        saved = self.root / "handoffs"
        saved.mkdir()
        (saved / "saved.json").write_text(json.dumps({"text": text, "decisions": ["keep:/w/current"]}))
        self.write_lines(self.handed, [{"decision": key, "handed_off_at": self.AT}
                                      for key in ("keep:/w/current", "merge:repo#1")])
        question = self.ask(covers=["keep:/w/current"])
        state = json.loads(self.state.read_text())
        state["questions"][question["id"]]["ask_id"] = self.ASK
        self.state.write_text(json.dumps(state))
        result = self.run_tool("inbox_read.py", "answered", self.ASK, "--note", "別のタブで答えた",
                               "--decision", "keep:/w/current=残す", "--state-file", str(self.state),
                               "--decisions-file", str(self.log), "--handed-off-file", str(self.handed),
                               "--handoffs-dir", str(saved))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.state.read_text())["questions"][question["id"]]["answer"], "残す")
        self.assertEqual(json.loads(self.log.read_text())["decision"], "keep:/w/current")

    def test_note_only_answer_is_a_candidate_and_asked_keys_show_the_asking_workspace(self) -> None:
        self.ask()
        self.write_lines(self.handed, [{"decision": self.KEY, "handed_off_at": self.AT, "ask_id": self.ASK}])
        self.write_lines(self.answers, [{"id": self.ASK, "ts": self.AT, "how": "inbox_read.py answered", "note": "読んだ"}])
        result = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "unanswered",
                               "--handed-off-file", str(self.handed), "--state-file", str(self.state))
        self.assertEqual(result.returncode, 0, result.stderr)
        row = next(item for item in json.loads(result.stdout)["unanswered"] if item["decision"] == self.KEY)
        self.assertEqual(row["candidates"][0]["note"], "読んだ")
        self.assertEqual((row["asking"][0]["by"], row["asking"][0]["at"]), ("/w/hourly", self.AT))
        watching = self.run_tool("hourly_state.py", "asking", "--summary")
        self.assertIn("伺い中 /w/hourly", watching.stdout)
        self.assertIn(self.KEY, watching.stdout)

    def hook(self) -> subprocess.CompletedProcess[str]:
        state = json.loads(self.state.read_text()) if self.state.exists() else {"version": 1, "questions": {}}
        state["lead"] = {"worktree": "/w/lead"}
        self.state.write_text(json.dumps(state))
        return self.run_tool("stop_check.py", stdin=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion",
                             "cwd": "/w/lead", "session_id": "lead-session", "tool_input": {"questions": [self.question]}}))

    def test_guard_names_an_answered_or_claimed_ask_and_another_tabs_asking_record(self) -> None:
        self.ask()
        guarded = self.hook()
        self.assertIn("伺い中", json.loads(guarded.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        state = json.loads(self.state.read_text())
        state["questions"] = {}
        self.state.write_text(json.dumps(state))
        self.write_lines(self.claims, [{"id": self.ASK + ":1", "by": "/w/hourly", "ts": self.AT}])
        guarded = self.hook()
        self.assertIn("claim 中", guarded.stdout)
        self.claims.write_text("")
        self.write_lines(self.answers, [{"id": self.ASK, "ts": self.AT, "how": "send", "note": "公開する"}])
        guarded = self.hook()
        self.assertIn("回答済み", guarded.stdout)
        self.assertIn(self.ASK, guarded.stdout)
        self.answers.write_text("")
        self.assertEqual(self.hook().stdout, "")

    def test_guard_flags_input_in_the_asking_lane_once_and_ignores_sent_text(self) -> None:
        status = self.root / "last-status.db"
        transcript = self.root / "worker.jsonl"
        events = self.root / "events.jsonl"
        self.env.update(TRIAGE_HOST="mac-a", TRIAGE_AGENT_STATUS_FILE=str(status), ORCA_BOARD_EVENTS=str(events),
                        ORCA_CLI_COMMAND="false")
        second = {**self.question, "question": "公開の宛先はどちらですか？", "header": "宛先"}
        ask = {"id": self.ASK, "ts": "2026-11-14T09:00:00Z", "kind": "ask",
               "host": "mac-a", "worktree": "worker", "handle": "term_worker", "questions": [self.question, second]}
        self.write_lines(self.inbox, [ask])
        recorded = self.ask()
        state = json.loads(self.state.read_text())
        state["questions"][recorded["id"]].update(asked_in="/w/lead", session="lead-session")
        self.state.write_text(json.dumps(state))
        self.answers.write_text("")
        self.claims.write_text("")
        events.write_text("")
        with closing(sqlite3.connect(status)) as db, db:
            db.execute("CREATE TABLE rows(key TEXT PRIMARY KEY, seq INTEGER NOT NULL, value TEXT NOT NULL)")
            db.execute("INSERT INTO rows VALUES (?, ?, ?)", ("entry\0worker:leaf", 1, json.dumps({
                "worktreeId": "repo::/w/worker", "providerSession": {"transcriptPath": str(transcript)},
            })))
        prompt = "公開は明日まで待ってください。"
        typed = {"type": "user", "timestamp": self.AT, "message": {"role": "user", "content": prompt}}
        output = {"type": "user", "timestamp": "2026-11-14T09:01:30Z", "message": {
            "role": "user", "content": "<local-command-stdout>Compacted</local-command-stdout>"}}
        self.write_lines(transcript, [typed, output])
        self.write_lines(events, [
            {"type": "send", "ts": "2026-11-13T09:01:00Z", "to": "term_worker", "text": prompt},
            {"type": "send", "ts": self.AT, "to": "term_other", "lane": "worker", "text": prompt},
        ])

        guarded = self.hook()
        self.assertEqual(guarded.returncode, 0, guarded.stderr)
        self.assertTrue(guarded.stdout, "Expected a denial for input in the asking lane")
        decision = json.loads(guarded.stdout)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn(prompt, decision["permissionDecisionReason"])
        self.assertIn(f"triage-notify --answered {self.ASK}:<質問番号>", decision["permissionDecisionReason"])
        self.assertEqual(self.hook().stdout, "")
        first = self.question
        self.question = second
        self.assertIn(f"triage-notify --answered {self.ASK}:<質問番号>", self.hook().stdout)
        self.question = first

        sent = {"type": "user", "timestamp": "2026-11-14T09:02:00Z",
                "message": {"role": "user", "content": "状況を確認して\n  報告してください。"}}
        state = json.loads(self.state.read_text())
        self.state.write_text(json.dumps({**state, "questions": {}}))
        self.write_lines(self.inbox, [{**ask, "id": "b1234567-1234-4567-8888-123456789abc"}])
        self.write_lines(transcript, [sent])
        self.write_lines(events, [{"type": "send", "ts": "2026-11-14T08:58:00Z", "to": "term_worker",
                                   "delivery": ["input_accepted"],
                                   "text": "状況を確認して 報告してください。"}])
        self.assertEqual(self.hook().stdout, "")
        self.write_lines(transcript, [sent, {**sent, "timestamp": "2026-11-14T09:02:40Z"},
                        {**typed, "timestamp": "2026-11-14T09:03:00Z"}])
        guarded = self.hook()
        self.assertIn("状況を確認して 報告してください。", guarded.stdout)
        self.assertIn(prompt, guarded.stdout)
        self.assertEqual(self.hook().stdout, "")

    def test_guard_matches_a_reworded_question_by_its_cover_and_allows_an_unrelated_reused_header(self) -> None:
        self.ask()
        state = json.loads(self.state.read_text())
        state["questions"]["lead-question"] = {
            "row": "/w/worker", "decision": "publish-copy", "covers": [self.KEY],
            "question": "公開の準備ができました。進めますか？", "header": "実施", "answer": None,
            "asked_in": "/w/lead", "session": "lead-session", "asked_at": self.AT}
        self.state.write_text(json.dumps(state))
        self.question = {**self.question, "question": "準備済みです。進めますか？", "header": "実施"}
        guarded = self.hook()
        self.assertIn("/w/hourly", guarded.stdout)
        self.assertIn(self.KEY, guarded.stdout)
        state["questions"] = {}
        self.state.write_text(json.dumps(state))
        self.write_lines(self.answers, [{"id": self.ASK, "ts": self.AT, "how": "send", "note": "公開する"}])
        self.question = {**self.question, "question": "別の公開を進めますか？", "header": "公開"}
        self.assertEqual(self.hook().stdout, "")

    def test_guard_allows_another_pr_with_the_same_registered_question_header(self) -> None:
        original = {**self.question, "question": "公開しますか？ https://github.com/Eotel/skills/pull/237",
                    "context": "関連課題 https://github.com/Eotel/skills/issues/238 手順 https://sites.google.com/view/release"}
        self.write_lines(self.inbox, [
            {"id": self.ASK, "ts": self.AT, "kind": "ask", "worktree": "worker",
             "text": original["question"], "questions": [original]},
        ])
        scan = self.root / "scan.json"
        scan.write_text(json.dumps([{"path": "/w/worker", "repo": ""}]))
        self.write_lines(self.answers, [{"id": f"{self.ASK}:1", "ts": "2026-11-14T09:03:00Z",
                                         "how": "triage-notify --answered", "note": "公開する"}])
        for part in ("", ":1"):
            with self.subTest(part=part):
                self.state.unlink(missing_ok=True)
                register = self.run_tool("hourly_state.py", "asked-many", "--no-comment", "--from", str(scan),
                                         stdin=json.dumps({"ask": self.ASK + part, "decision": self.KEY + part,
                                                           "covers": [self.KEY + part], "header": original["header"],
                                                           "question": original["question"], "asked_at": self.AT}))
                self.assertEqual(register.returncode, 0, register.stderr)
                self.question = {**original, "question": "公開しますか？ https://github.com/Eotel/skills/pull/241"}
                self.assertEqual(self.hourly_asks(self.question, "toolu_pr").stdout, "")
        self.question = {**original,
                         "question": f"ask {self.ASK}:1 公開しますか？ https://github.com/Eotel/skills/pull/237/files",
                         "context": "比較表 https://sites.google.com/view/project-reference"}
        reason = json.loads(self.hourly_asks(self.question, "toolu_pr").stdout)["hookSpecificOutput"]
        self.assertEqual(reason["permissionDecision"], "deny")
        self.assertIn("worker の回答「公開する」", reason["permissionDecisionReason"])

    def test_lane_choice_closes_the_ask_and_blocks_the_reworded_question(self) -> None:
        status = self.root / "last-status.db"
        transcript = self.root / "worker.jsonl"
        events = self.root / "events.jsonl"
        orca = self.root / "orca"
        orca.write_text("#!/bin/sh\nprintf '%s\\n' '" + json.dumps({"ok": True, "result": {
            "truncated": False, "terminals": [{"handle": "term_worker", "tabId": "worker", "leafId": "leaf"}]}}) + "'\n")
        orca.chmod(0o700)
        self.env.update(TRIAGE_HOST="mac-a", TRIAGE_AGENT_STATUS_FILE=str(status), ORCA_BOARD_EVENTS=str(events),
                        ORCA_CLI_COMMAND=str(orca), ORCA_BOARD_DB=str(self.root / "board.sqlite3"))
        events.touch()
        original = {**self.question, "header": "音声欄の配置", "question": "「音声」欄は、どの配置で実装しますか？",
                    "context": "比較資料 https://example.test/voice-options",
                    "options": [{"label": label, "description": label} for label in "ABCD"], "recommended": "A"}
        self.question = {**original, "question": "管理画面で「音声」欄の配置をどれにしますか？",
                         "options": [{**option, "label": f"{option['label']}: 配置案"}
                                     for option in original["options"]]}
        ask = {"id": self.ASK, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "host": "mac-a",
               "worktree": "worker", "handle": "term_worker", "questions": [original]}
        with closing(sqlite3.connect(status)) as db, db:
            db.execute("CREATE TABLE rows(key TEXT PRIMARY KEY, seq INTEGER NOT NULL, value TEXT NOT NULL)")
            db.execute("INSERT INTO rows VALUES (?, ?, ?)", ("entry\0worker:leaf", 1, json.dumps({
                "worktreeId": "repo::/w/worker", "providerSession": {"transcriptPath": str(transcript)},
            })))
        for provider, row in (
                ("claude", {"type": "user", "message": {"role": "user", "content":
                  "<command-message>ship</command-message>\n<command-name>/ship</command-name>\n<command-args>A</command-args>"}}),
                ("codex", {"type": "event_msg", "payload": {"type": "user_message", "message": "A"}})):
            with self.subTest(provider=provider):
                self.answers.write_text("")
                self.answers.with_name(self.answers.name + ".lane-candidates.json").unlink(missing_ok=True)
                self.write_lines(self.inbox, [ask])
                rows = [{**row, "timestamp": self.AT}]
                if provider == "codex":
                    rows.append({"type": "response_item", "timestamp": self.AT, "payload": {
                        "type": "message", "role": "user", "content": [{"type": "input_text", "text": "A"}],
                        "internal_chat_message_metadata_passthrough": {"content_item_metadata": [
                            {"provenance": {"type": "user"}},
                        ]},
                    }})
                self.write_lines(transcript, rows)
                self.write_lines(events, [{"type": "send", "ts": self.AT, "to": "term_worker",
                                           "text": "/ship A" if provider == "claude" else "A"}])
                delivered = self.run_tool("inbox_read.py", "open-asks", "--json")
                self.assertEqual(delivered.returncode, 0, delivered.stderr)
                self.assertEqual(len(json.loads(delivered.stdout)), 1)
                self.write_lines(events, [{"type": "send", "ts": "2026-11-14T08:45:00Z", "to": "term_worker",
                                           "delivery": ["input_accepted"],
                                           "text": "/ship A" if provider == "claude" else "A"}])
                queued = self.run_tool("inbox_read.py", "open-asks", "--json")
                self.assertEqual(queued.returncode, 0, queued.stderr)
                self.assertEqual(len(json.loads(queued.stdout)), 1)
                self.write_lines(events, [{"id": "fixture-intent", "type": "send-intent", "ts": self.AT,
                                           "to": "term_worker", "text": "/ship A" if provider == "claude" else "A"}])
                sending = self.run_tool("inbox_read.py", "open-asks", "--json")
                self.assertEqual(sending.returncode, 0, sending.stderr)
                self.assertEqual(len(json.loads(sending.stdout)), 1)
                with events.open("a") as stream:
                    stream.write(json.dumps({"type": "send-refused", "intent_id": "fixture-intent"}) + "\n")
                guarded = self.hook()
                reason = json.loads(guarded.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
                self.assertIn("worker の回答「A」", reason)
                self.assertFalse(self.answers.read_text().strip())
                self.write_lines(self.answers, [
                    {"id": self.ASK, "ts": "2026-11-14T09:01:00Z", "how": "inbox_read.py answered"},
                    {"id": self.ASK, "ts": "2026-11-14T09:02:00Z", "how": "inbox_read.py undo-answered"},
                ])
                undone_history = self.answers.read_bytes()
                first_export = self.run_tool("inbox_read.py", "lane-answers", self.ASK, "--candidates")
                self.assertEqual(first_export.returncode, 0, first_export.stderr)
                self.assertEqual(json.loads(first_export.stdout)[f"{self.ASK}:1"][0]["note"], "A")
                self.assertEqual(self.answers.read_bytes(), undone_history)
                transcript.write_text("")
                self.write_lines(self.inbox, [ask, {"kind": "done", "id": "another-worktree-report",
                                                    "worktree": "another-worktree", "ts": self.AT}])
                repeat_export = self.run_tool("inbox_read.py", "lane-answers", self.ASK, "--candidates")
                self.assertEqual(repeat_export.returncode, 0, repeat_export.stderr)
                self.assertEqual(json.loads(repeat_export.stdout), json.loads(first_export.stdout))
                self.write_lines(transcript, rows)
                opened = self.run_tool("inbox_read.py", "open-asks", "--json")
                self.assertEqual(opened.returncode, 0, opened.stderr)
                self.assertEqual(json.loads(opened.stdout), [])
                guarded = self.hook()
                reason = json.loads(guarded.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
                self.assertIn("worker の回答「A」", reason)
                self.assertEqual(json.loads(self.answers.read_text().splitlines()[-1])["how"], "lane transcript")
                transcript.write_text("")
                relayed = self.run_tool("inbox_read.py", "lane-answers", self.ASK, "--candidates")
                self.assertEqual(relayed.returncode, 0, relayed.stderr)
                sample = json.loads(relayed.stdout)[f"{self.ASK}:1"][0]
                self.assertEqual((sample["note"], sample["input"]), ("A", "/ship A" if provider == "claude" else "A"))
                self.write_lines(transcript, rows)
        state = json.loads(self.state.read_text())
        state["questions"]["voice-placement"] = {
            "row": "/w/worker", "decision": "voice-placement", "covers": [],
            "question": self.question["question"], "header": self.question["header"],
            "asked_in": "/w/lead", "session": "lead-session", "asked_at": self.AT,
        }
        self.state.write_text(json.dumps(state))
        self.assertIn("worker の回答「A」", self.hook().stdout)
        state["questions"]["voice-placement"]["row"] = "/w/different-worker"
        self.state.write_text(json.dumps(state))
        self.assertEqual(self.hook().stdout, "")
        old = {**ask, "id": "b1234567-1234-4567-8888-123456789abc"}
        self.write_lines(self.inbox, [old, {**ask, "questions": [original, original]}])
        state["questions"] = {}
        self.state.write_text(json.dumps(state))
        unnamed = self.question
        self.question = {**unnamed, "question": f"{unnamed['question']}（ask {self.ASK}:1）"}
        self.assertIn("worker の回答「A」", self.hook().stdout)
        self.question = unnamed
        distinct = {**original, "options": [{**option, "label": f"{option['label']}: 公開案"}
                                            for option in original["options"]]}
        self.write_lines(self.inbox, [{**ask, "questions": [distinct]}])
        self.assertEqual(self.hook().stdout, "")
        second = {**original, "header": "別の配置", "question": "別の欄は、どの配置で実装しますか？"}
        self.write_lines(self.inbox, [{**ask, "questions": [original, second]}])
        opened = self.run_tool("inbox_read.py", "open-asks", "--json")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual([item["number"] for item in json.loads(opened.stdout)[0]["open_questions"]], [2])
        another = "b1234567-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [ask, {**ask, "id": another, "questions": [second]}])
        self.write_lines(self.answers, [{"id": self.ASK, "ts": "2026-11-14T09:02:00Z",
                                         "how": "triage-notify --answered", "note": "A"}])
        opened = self.run_tool("inbox_read.py", "open-asks", "--json")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual([item["id"] for item in json.loads(opened.stdout)], [another])
        early = {"id": self.ASK, "ts": "2026-11-14T09:00:30Z", "how": "send", "note": "A"}
        self.write_lines(self.answers, [early, {**early, "ts": "2026-11-14T09:02:00Z",
                                               "how": "hourly_state.py corrected", "note": "B"}])
        opened = self.run_tool("inbox_read.py", "open-asks", "--json")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual(json.loads(opened.stdout), [])
        replacement = {**ask, "id": another, "ts": "2026-11-14T09:00:30Z", "withdraws": [f"{self.ASK}:1"]}
        self.write_lines(self.inbox, [ask, replacement])
        self.answers.write_text("")
        evidence = self.run_tool("inbox_read.py", "lane-answers", another)
        self.assertEqual(evidence.returncode, 0, evidence.stderr)
        self.assertEqual(list(json.loads(evidence.stdout)), [f"{another}:1"])
        self.write_lines(self.inbox, [{**ask, "questions": [original, {**second, "multiSelect": True}]}])
        opened = self.run_tool("inbox_read.py", "open-asks", "--json")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual([item["number"] for item in json.loads(opened.stdout)[0]["open_questions"]], [1, 2])

        self.write_lines(self.inbox, [ask])
        incoming = self.root / "incoming.jsonl"
        self.write_lines(incoming, [{**ask, "id": another, "questions": [second]}])
        fake = orca.read_text()
        self.env.update(INCOMING_ASK=str(incoming))
        orca.write_text(fake.replace("#!/bin/sh\n", '#!/bin/sh\ncat "$INCOMING_ASK" >> "$TRIAGE_INBOX"\n'))
        opened = self.run_tool("inbox_read.py", "open-asks", "--json")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual([item["id"] for item in json.loads(opened.stdout)], [self.ASK, another])
        self.assertFalse(self.answers.read_text().strip())

    def test_correction_keeps_the_evidence_that_a_numbered_answer_was_delivered(self) -> None:
        second = {**self.question, "header": "宛先", "question": "宛先を選びますか？"}
        ask = json.loads(self.inbox.read_text())
        self.write_lines(self.inbox, [{**ask, "questions": [self.question, second]}])
        number = f"{self.ASK}:1"
        originals = [
            {"id": number, "ts": self.AT, "how": "lane transcript", "note": "公開する"},
            {"id": f"{self.ASK}:2", "ts": self.AT, "how": "send", "note": "本社"},
        ]
        key = f"{self.KEY}:1"
        self.write_lines(self.handed, [{"decision": key, "ask_id": number, "handed_off_at": self.AT},
                                      {"decision": self.KEY, "ask_id": self.ASK, "handed_off_at": self.AT}])
        for target in (number, self.ASK):
            with self.subTest(target=target):
                self.write_lines(self.answers, [*originals, {"id": target, "ts": "2026-11-14T09:02:00+00:00",
                                                           "how": "hourly_state.py corrected", "note": "待つ"}])
                result = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "unanswered",
                                       "--handed-off-file", str(self.handed), "--state-file", str(self.state))
                self.assertEqual(result.returncode, 0, result.stderr)
                settled = {item["decision"]: item for item in json.loads(result.stdout)["settled"]}
                self.assertIn(key, settled)
                self.assertIn(self.KEY, settled)
                self.assertIn("待つ", json.dumps(settled, ensure_ascii=False))
        reason = json.loads(self.hook().stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("回答「待つ」", reason)
        self.assertNotIn("回答「公開する」", reason)

    def test_descriptive_handoff_key_keeps_its_numbered_question_scope(self) -> None:
        key = "publish-first"
        second = {**self.question, "header": "宛先", "question": "宛先を選びますか？"}
        ask = json.loads(self.inbox.read_text())
        third = {**self.question, "header": "通知", "question": "通知方法を選びますか？"}
        self.write_lines(self.inbox, [{**ask, "questions": [self.question, second, third]}])
        self.ask(key=key, covers=[f"{self.KEY}:1", f"{self.KEY}:2"])
        self.write_lines(self.handed, [{"decision": key, "ask_id": self.ASK, "handed_off_at": self.AT}])
        self.write_lines(self.answers, [{"id": f"{self.ASK}:1", "ts": self.AT, "how": "lane transcript", "note": "公開する"},
                                        {"id": f"{self.ASK}:2", "ts": self.AT, "how": "send", "note": "本社"}])
        result = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "unanswered",
                               "--handed-off-file", str(self.handed), "--state-file", str(self.state))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(key, [item["decision"] for item in json.loads(result.stdout)["settled"]])
        state = json.loads(self.state.read_text())
        registered = next(iter(state["questions"].values()))
        registered.update(decision="combined-question", ask_id=f"{self.ASK}:1", covers=[key])
        self.state.write_text(json.dumps(state))
        covered = self.run_tool("lead_decisions.py", "--decisions-file", str(self.log), "unanswered",
                                "--handed-off-file", str(self.handed), "--state-file", str(self.state))
        self.assertEqual(covered.returncode, 0, covered.stderr)
        self.assertIn(key, [item["decision"] for item in json.loads(covered.stdout)["settled"]])
        opened = self.run_tool("inbox_read.py", "open-asks", "--json")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual([item["number"] for item in json.loads(opened.stdout)[0]["open_questions"]], [3])

    def test_guard_allows_different_numbered_questions_from_the_same_worker(self) -> None:
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "questions": [
            self.question, {**self.question, "question": "次の公開を進めますか？", "header": "次の公開"}]}])
        self.ask(key=f"ask:worker::{self.ASK}:1", covers=[f"answer:worker::{self.ASK}:1"])
        state = json.loads(self.state.read_text())
        state["questions"]["lead-question"] = {
            "row": "/w/worker", "decision": f"ask:worker::{self.ASK}:2", "covers": [f"answer:worker::{self.ASK}:2"],
            "question": "次の公開を進めますか？", "header": "次の公開", "answer": None,
            "asked_in": "/w/lead", "session": "lead-session", "asked_at": self.AT}
        self.state.write_text(json.dumps(state))
        self.question = {**self.question, "question": "次の公開を進めますか？", "header": "次の公開"}
        self.assertEqual(self.hook().stdout, "")

    def test_guard_rejects_a_paraphrase_but_allows_a_changed_deployment_target(self) -> None:
        question = {**self.question, "context": "比較 https://example.test/options"}
        answer = {"id": f"{self.ASK}:1", "ts": self.AT, "how": "lane transcript"}
        prefix = "PR と CI を確認してから担当の端末でデプロイ条件を確認し、"
        for old, current, blocked in (
                ({"label": "A: 設定を追加", "description": "既存の管理画面の配置を維持し、音声入力の設定だけを追加します。"},
                 {"label": "A: 設定を追加", "description": "管理画面の配置はそのままで、音声入力の設定のみを追加します。"}, True),
                ({"label": "A", "description": prefix + "staging にデプロイする"},
                 {"label": "A: デプロイ", "description": prefix + "production にデプロイする"}, False),
        ):
            with self.subTest(label=old["label"]):
                pause = {"label": "B", "description": "保留する"}
                self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "worktree": "worker",
                                               "questions": [{**question, "options": [old, pause]}]}])
                self.write_lines(self.answers, [{**answer, "note": old["label"]}])
                self.question = {**question, "question": "このまま進めますか？", "options": [current, pause]}
                guarded = self.hook()
                self.assertEqual(guarded.returncode, 0, guarded.stderr)
                self.assertEqual("worker の回答" in guarded.stdout, blocked)

    def test_guard_allows_changed_dates_and_approval_conditions(self) -> None:
        question = {**self.question, "context": "比較 https://example.test/options"}
        approval = "監査の承認がある場合のみデプロイする"
        for old, current, updated_approval, blocked in (
                ("今週金曜にデプロイしますか？", "来週金曜にデプロイしますか？", approval, False),
                ("今日中にデプロイしますか？", "本日中にデプロイを進めますか？", approval, True),
                ("17:00 にデプロイしますか？", "18:00 にデプロイしますか？", approval, False),
                ("staging を再起動しますか？", "production を再起動しますか？", approval, False),
                ("デプロイしますか？", "デプロイを進めますか？", "監査の承認がない場合のみデプロイする", False),
        ):
            with self.subTest(question=current):
                pause = {"label": "B", "description": "調整する"}
                self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "worktree": "worker", "questions": [
                    {**question, "question": old, "options": [{"label": "A", "description": approval}, pause]}]}])
                self.write_lines(self.answers, [{"id": f"{self.ASK}:1", "ts": self.AT, "how": "lane transcript", "note": "A"}])
                self.question = {**question, "question": current,
                                 "options": [{"label": "A", "description": updated_approval}, pause]}
                for citation in ("", f"（ask {self.ASK}）", f"（{self.ASK}:1）", "（b1234567-1234-4567-8888-123456789abc）"):
                    self.question["question"] = current + citation
                    result = self.hook()
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual("worker の回答" in result.stdout,
                                     blocked and (not citation or self.ASK in citation))
        original = {**question, "context": "17:00 までに決定します。 https://example.test/options"}
        self.write_lines(self.inbox, [{"id": self.ASK, "kind": "ask", "worktree": "worker", "questions": [original]}])
        rendered = self.python("import json, inbox_read; print(json.dumps(inbox_read.ask_user_question("
                               "inbox_read.inbox_entries(inbox_read.paths()[0])[0]['questions'][0])))")
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.question = json.loads(rendered.stdout)
        self.assertIn("worker の回答「A」", self.hook().stdout)

    def test_current_binding_does_not_inherit_an_unrelated_answer_with_identical_wording(self) -> None:
        self.ask(key="remove:/w/old", covers=[])
        state = json.loads(self.state.read_text())
        old = next(iter(state["questions"].values()))
        old.update(answer="残す", answered_at=self.AT)
        state["questions"]["lead-current"] = {
            **old, "row": "/w/new", "decision": "remove:/w/new", "answer": None,
            "asked_in": "/w/lead", "session": "lead-session"}
        self.state.write_text(json.dumps(state))
        self.assertEqual(self.hook().stdout, "")

    def test_numbered_claim_takeover_overrides_another_workspaces_whole_ask_claim(self) -> None:
        self.write_lines(self.claims, [{"id": self.ASK, "by": "/w/hourly", "ts": self.AT},
                                       {"id": self.ASK + ":1", "by": "/w/lead", "ts": self.AT}])
        self.assertEqual(self.hook().stdout, "")

    def test_answer_waits_for_in_flight_delivery_before_recording(self) -> None:
        question = self.ask()
        answer = self.root / "answer.txt"
        answer.write_text("待つ")
        lock = self.root / "inbox.jsonl.auto-proceed" / "answer.lock"
        lock.parent.mkdir(exist_ok=True)
        sender = self.root / "send"
        sender.write_text(f"#!{sys.executable}\nimport fcntl\n"
                          f"with open({str(lock)!r}) as handle:\n"
                          "    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)\nprint('sent: ok')\n")
        sender.chmod(0o755)
        args = [sys.executable, str(SCRIPTS / "hourly_state.py"), "answered", "--id", question["id"],
                "--answer-file", str(answer), "--answered-at", self.AT, "--send", str(sender)]
        with lock.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            with subprocess.Popen(args, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        proc.wait(timeout=1)
                    self.assertFalse(self.answers.exists())
                finally:
                    fcntl.flock(stream, fcntl.LOCK_UN)
                _, error = proc.communicate(timeout=15)
                self.assertIn("sent: ok", error)

    def test_conflicting_answer_blocks_manual_delivery(self) -> None:
        ask = json.loads(self.inbox.read_text())
        self.write_lines(self.inbox, [{**ask, "questions": [self.question, self.question]}])
        self.write_lines(self.answers, [{
            "id": f"{self.ASK}:1", "ts": self.AT, "how": "hourly_state.py answered", "note": "待つ",
            "sender": {"worktree": "/w/hourly", "session": "hourly-session"},
        }, {"id": f"{self.ASK}:1", "ts": self.AT, "how": "send", "note": "待つ"}])
        question = self.ask()
        answer = self.root / "answer.txt"
        answer.write_text("1: 公開する\n2: 通知する", encoding="utf-8")
        held = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                             "--answer-file", str(answer), "--answered-at", self.AT, "--send", "/bin/false")
        self.assertIn("一致しないため自動配達を保留", held.stderr)
        hook = {"hook_event_name": "Stop", "cwd": "/w/hourly", "session_id": "hourly-session"}
        reason = json.loads(self.run_tool("stop_check.py", stdin=json.dumps(hook)).stdout)["reason"]
        self.assertNotIn("--answer-file", reason)
        self.assertIn("待つ", reason)
        self.assertIn("--replace-reason-file", reason)

    def test_retry_uses_part_correction_after_unsent_whole_answer(self) -> None:
        ask = json.loads(self.inbox.read_text())
        self.write_lines(self.inbox, [{**ask, "questions": [self.question, self.question]}])
        answer, why = self.root / "answer.txt", self.root / "reason.txt"
        why.write_text("訂正", encoding="utf-8")
        for key, body, flags in [(self.KEY, "1: 公開する\n2: 通知する", []),
                                 (f"{self.KEY}:1", "待つ", ["--replace-reason-file", str(why)])]:
            question = self.ask(key=key, covers=[key])
            answer.write_text(body, encoding="utf-8")
            failed = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                                   "--answer-file", str(answer), "--answered-at", self.AT, "--send", "/bin/false", *flags)
            self.assertIn("配達に失敗", failed.stderr)
        hook = {"hook_event_name": "Stop", "cwd": "/w/hourly", "session_id": "hourly-session"}
        reason = json.loads(self.run_tool("stop_check.py", stdin=json.dumps(hook)).stdout)["reason"]
        self.assertNotIn("--replace-reason-file", reason)
        self.assertIn(f"{self.ASK}:1", reason.split("--ask ")[1])
        path = Path(shlex.split(reason.split("--file ", 1)[1])[0])
        self.assertEqual(path.read_text().strip(), "1: 待つ\n2: 通知する")

    def test_answered_delivers_lane_ask_and_stop_hook_blocks_until_delivered(self) -> None:
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        send_log = self.root / "send-calls.jsonl"
        send_mode = self.root / "send-mode.txt"
        fake_send = fake_bin / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "import answer_sync\n"
            f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            f"mode = Path({str(send_mode)!r}).read_text(encoding='utf-8').strip()\n"
            "if mode == 'fail':\n"
            "    print('FAILED: lane busy')\n"
            "    sys.exit(1)\n"
            "args = sys.argv[1:]\n"
            "ask_ids = args[args.index('--ask') + 1].split(',')\n"
            "answer = Path(args[args.index('--answer-file') + 1]).read_text(encoding='utf-8').strip()\n"
            "answer_sync.record(ask_ids, answer, 'send')\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        self.env["ORCA_BRIEFS_BIN"] = str(fake_bin)

        question = self.ask()
        answer_file = self.root / "answer.txt"
        answer_file.write_text("公開する", encoding="utf-8")

        send_mode.write_text("fail", encoding="utf-8")
        failed = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                               "--answer-file", str(answer_file), "--answered-at", self.AT)
        self.assertEqual(failed.returncode, 0, failed.stderr)
        self.assertIn("/w/worker", failed.stderr)
        self.assertIn(f"{self.ASK}:1", failed.stderr)
        self.assertIn(str(fake_send), failed.stderr)
        delivered = [row for row in map(json.loads, self.answers.read_text(encoding="utf-8").splitlines())
                     if row.get("how") == "send"]
        self.assertEqual(delivered, [])

        stop_hook = {"hook_event_name": "Stop", "cwd": "/w/hourly", "session_id": "hourly-session"}
        blocked = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        self.assertEqual(json.loads(blocked.stdout)["decision"], "block")
        self.assertIn(self.ASK, json.loads(blocked.stdout)["reason"])

        send_mode.write_text("ok", encoding="utf-8")
        succeeded = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                                  "--answer-file", str(answer_file), "--answered-at", self.AT)
        self.assertEqual(succeeded.returncode, 0, succeeded.stderr)
        self.assertIn("sent: turn_started", succeeded.stderr)
        delivered = [row for row in map(json.loads, self.answers.read_text(encoding="utf-8").splitlines())
                     if row.get("how") == "send"]
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]["id"], f"{self.ASK}:1")

        # Re-running answered does not double-send once delivered.
        before_count = len(send_log.read_text(encoding="utf-8").splitlines())
        repeat = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                               "--answer-file", str(answer_file), "--answered-at", self.AT)
        self.assertEqual(repeat.returncode, 0, repeat.stderr)
        self.assertEqual(len(send_log.read_text(encoding="utf-8").splitlines()), before_count)

        allowed = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(allowed.stdout.strip(), "")

    def test_answered_preserves_backlog_pair_restriction_and_sends_both_parts(self) -> None:
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        send_log = self.root / "send-calls.jsonl"
        fake_send = fake_bin / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "import answer_sync\n"
            f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            "args = sys.argv[1:]\n"
            "ask_ids = args[args.index('--ask') + 1].split(',')\n"
            "answer = Path(args[args.index('--answer-file') + 1]).read_text(encoding='utf-8').strip()\n"
            "answer_sync.record(ask_ids, answer, 'send')\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        self.env["ORCA_BRIEFS_BIN"] = str(fake_bin)

        pair_ask = "b1234567-1234-4567-8888-123456789abc"
        supplement = {"question": "補足はありますか？", "header": "補足", "multiSelect": False,
                      "options": [{"label": "補足なし", "description": "そのまま投稿"}]}
        self.write_lines(self.inbox, [{
            "id": pair_ask, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "Backlog 投稿確認",
            "backlog_report": {"phase": "review", "space": "spindd.backlog.com", "key": "PROJ-1", "report": "r1"},
            "questions": [self.question, supplement],
        }])
        question = self.ask(key=f"answer:worker::{pair_ask}", covers=[f"answer:worker::{pair_ask}"])
        answer_file = self.root / "pair-answer.txt"
        answer_file.write_text("公開する\n補足なし", encoding="utf-8")

        # Without a paired AskUserQuestion receipt in ask-answers, approval restriction prevents auto-send.
        blocked = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                                "--answer-file", str(answer_file), "--answered-at", self.AT)
        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        self.assertFalse(send_log.exists())

        # Once the paired receipt exists, answered delivers both :1 and :2 together.
        sender = {"worktree": "/w/hourly", "session": "hourly-session", "call": "toolu_pair"}
        self.write_lines(self.answers, [
            {"id": f"{pair_ask}:1", "ts": self.AT, "how": "hourly_state.py answered", "note": "公開する", "sender": sender},
            {"id": f"{pair_ask}:2", "ts": self.AT, "how": "hourly_state.py answered", "note": "補足なし", "sender": sender},
        ])
        delivered = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                                  "--answer-file", str(answer_file), "--answered-at", self.AT)
        self.assertEqual(delivered.returncode, 0, delivered.stderr)
        calls = [json.loads(row) for row in send_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)
        self.assertIn(f"{pair_ask}:1,{pair_ask}:2", calls[0])
        records = [row for row in map(json.loads, self.answers.read_text(encoding="utf-8").splitlines())
                   if row.get("how") == "send"]
        self.assertEqual([row["id"] for row in records], [f"{pair_ask}:1", f"{pair_ask}:2"])

    def test_answered_treats_limited_exit_3_as_delivered_without_prompting_resend(self) -> None:
        fake_bin = self.root / "bin-limited"
        fake_bin.mkdir()
        send_log = self.root / "limited-send.jsonl"
        fake_send = fake_bin / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "import answer_sync\n"
            f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            "args = sys.argv[1:]\n"
            "ask_ids = args[args.index('--ask') + 1].split(',')\n"
            "answer = Path(args[args.index('--answer-file') + 1]).read_text(encoding='utf-8').strip()\n"
            "answer_sync.record(ask_ids, answer, 'send')\n"
            "print(\"LIMITED: You've hit your weekly limit · resets 14:00; 利用上限により turn は停止中\")\n"
            "sys.exit(3)\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        self.env["ORCA_BRIEFS_BIN"] = str(fake_bin)

        question = self.ask()
        answer_file = self.root / "answer-limited.txt"
        answer_file.write_text("公開する", encoding="utf-8")

        first = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                              "--answer-file", str(answer_file), "--answered-at", self.AT)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("利用上限で処理停止中", first.stderr)
        self.assertIn("再送不要", first.stderr)
        self.assertNotIn("配達に失敗しました", first.stderr)
        self.assertNotIn("再実行:", first.stderr)
        self.assertEqual(len(send_log.read_text(encoding="utf-8").splitlines()), 1)

        repeat = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                               "--answer-file", str(answer_file), "--answered-at", self.AT)
        self.assertEqual(repeat.returncode, 0, repeat.stderr)
        self.assertEqual(len(send_log.read_text(encoding="utf-8").splitlines()), 1)

        stop_hook = {"hook_event_name": "Stop", "cwd": "/w/hourly", "session_id": "hourly-session"}
        allowed = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(allowed.stdout.strip(), "")

    def test_backlog_pair_delivers_authoritative_approval_notes_even_when_input_differs(self) -> None:
        fake_bin = self.root / "bin-pair-auth"
        fake_bin.mkdir()
        delivered_texts = self.root / "pair-delivered.jsonl"
        fake_send = fake_bin / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "import answer_sync\n"
            "args = sys.argv[1:]\n"
            "sent_body = Path(args[args.index('--file') + 1]).read_text(encoding='utf-8').strip()\n"
            "ask_ids = args[args.index('--ask') + 1].split(',')\n"
            f"with Path({str(delivered_texts)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps({'ask_ids': ask_ids, 'body': sent_body}, ensure_ascii=False) + '\\n')\n"
            "answer_sync.record(ask_ids, sent_body, 'send')\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        self.env["ORCA_BRIEFS_BIN"] = str(fake_bin)

        pair_ask = "c1234567-1234-4567-8888-123456789abc"
        supplement = {"question": "補足はありますか？", "header": "補足", "multiSelect": False,
                      "options": [{"label": "補足なし", "description": "そのまま"}]}
        self.write_lines(self.inbox, [{
            "id": pair_ask, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "Backlog 投稿確認",
            "backlog_report": {"phase": "review", "space": "sample.backlog.com", "key": "PROJ-9", "report": "r9"},
            "questions": [self.question, supplement],
        }])
        sender = {"worktree": "/w/hourly", "session": "hourly-session", "call": "toolu_pair_auth"}
        self.write_lines(self.answers, [
            {"id": f"{pair_ask}:1", "ts": self.AT, "how": "hourly_state.py answered", "note": "待つ", "sender": sender},
            {"id": f"{pair_ask}:2", "ts": self.AT, "how": "hourly_state.py answered", "note": "補足なし", "sender": sender},
        ])
        question = self.ask(key=f"answer:worker::{pair_ask}", covers=[f"answer:worker::{pair_ask}"])
        mismatched = self.root / "mismatched.txt"
        mismatched.write_text("公開する\n補足なし", encoding="utf-8")

        result = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                               "--answer-file", str(mismatched), "--answered-at", self.AT)
        self.assertEqual(result.returncode, 0, result.stderr)
        sent = json.loads(delivered_texts.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(sent["ask_ids"], [f"{pair_ask}:1", f"{pair_ask}:2"])
        self.assertIn("待つ", sent["body"])
        self.assertIn("補足なし", sent["body"])
        self.assertNotIn("公開する", sent["body"])

    def test_reissued_ask_skips_auto_delivery_and_unblocks_stop_hook(self) -> None:
        fake_bin = self.root / "bin-reissued"
        fake_bin.mkdir()
        send_log = self.root / "reissued-send.jsonl"
        fake_send = fake_bin / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        self.env["ORCA_BRIEFS_BIN"] = str(fake_bin)

        newer_ask = "d1234567-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [
            {"id": self.ASK, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
             "text": "公開しますか？", "questions": [self.question]},
            {"id": newer_ask, "ts": "2026-11-14T09:00:30Z", "kind": "ask", "worktree": "worker",
             "text": f"前提が変わりました（前の ask {self.ASK[:8]} は中止候補）", "questions": [self.question]},
        ])
        question = self.ask()
        answer_file = self.root / "reissued-answer.txt"
        answer_file.write_text("公開する", encoding="utf-8")

        result = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                               "--answer-file", str(answer_file), "--answered-at", self.AT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(send_log.exists())
        self.assertIn(newer_ask[:8], result.stderr)

        stop_hook = {"hook_event_name": "Stop", "cwd": "/w/hourly", "session_id": "hourly-session"}
        stopped = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        payload = json.loads(stopped.stdout) if stopped.stdout.strip() else {}
        self.assertNotEqual(payload.get("decision"), "block")
        self.assertIn(newer_ask, payload.get("systemMessage", ""))

    def test_same_second_correction_delivers_and_blocks_stop_hook_until_sent(self) -> None:
        fake_bin = self.root / "bin-same-sec"
        fake_bin.mkdir()
        send_log = self.root / "same-sec-send.jsonl"
        send_mode = self.root / "same-sec-mode.txt"
        fake_send = fake_bin / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "import answer_sync\n"
            f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            f"if Path({str(send_mode)!r}).read_text(encoding='utf-8').strip() == 'fail':\n"
            "    print('FAILED: busy')\n"
            "    sys.exit(1)\n"
            "args = sys.argv[1:]\n"
            "ask_ids = args[args.index('--ask') + 1].split(',')\n"
            "answer = Path(args[args.index('--answer-file') + 1]).read_text(encoding='utf-8').strip()\n"
            f"answer_sync.record(ask_ids, answer, 'send', at={self.AT!r})\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        self.env["ORCA_BRIEFS_BIN"] = str(fake_bin)

        question = self.ask()
        first_answer = self.root / "first.txt"
        first_answer.write_text("公開する", encoding="utf-8")
        send_mode.write_text("ok", encoding="utf-8")
        res1 = self.run_tool("hourly_state.py", "answered", "--id", question["id"],
                             "--answer-file", str(first_answer), "--answered-at", self.AT)
        self.assertEqual(res1.returncode, 0, res1.stderr)
        self.assertEqual(len(send_log.read_text(encoding="utf-8").splitlines()), 1)

        # Simulate same-second correction in ask-answers & hourly-state while send fails.
        second_answer = self.root / "second.txt"
        second_answer.write_text("中止する", encoding="utf-8")
        reason_file = self.root / "reason.txt"
        reason_file.write_text("訂正", encoding="utf-8")
        send_mode.write_text("fail", encoding="utf-8")
        # Pin stamp() to self.AT so correction shares exact same second as the earlier delivery.
        probe = self.python(
            "from unittest.mock import patch\n"
            "import hourly_state\n"
            f"with patch.object(hourly_state, 'stamp', return_value={self.AT!r}):\n"
            f"    rc = hourly_state.main(['answered', '--id', {question['id']!r}, "
            f"'--answer-file', {str(second_answer)!r}, '--answered-at', {self.AT!r}, "
            f"'--replace-reason-file', {str(reason_file)!r}])\n"
            "assert rc == 0, rc\n"
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(len(send_log.read_text(encoding="utf-8").splitlines()), 2)

        stop_hook = {"hook_event_name": "Stop", "cwd": "/w/hourly", "session_id": "hourly-session"}
        blocked = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        self.assertEqual(json.loads(blocked.stdout)["decision"], "block")

    def test_answered_many_sends_only_undelivered_parts_numbered_and_handles_record_only_failure(self) -> None:
        fake_bin = self.root / "bin-multi"
        fake_bin.mkdir()
        sent_records = self.root / "multi-sent.jsonl"
        send_mode = self.root / "multi-mode.txt"
        fake_send = fake_bin / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "import answer_sync\n"
            "args = sys.argv[1:]\n"
            "ask_ids = args[args.index('--ask') + 1].split(',')\n"
            "body = Path(args[args.index('--file') + 1]).read_text(encoding='utf-8').strip()\n"
            f"with Path({str(sent_records)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps({'ask_ids': ask_ids, 'body': body}, ensure_ascii=False) + '\\n')\n"
            f"mode = Path({str(send_mode)!r}).read_text(encoding='utf-8').strip()\n"
            "if mode == 'record_failed':\n"
            "    print('FAILED: 本文は送信済みですが、回答を記録できませんでした（ask x）: lock error')\n"
            "    print('回答の記録だけを再試行するコマンド: inbox record-sent-answer --ask x')\n"
            "    sys.exit(1)\n"
            "answer_sync.record(ask_ids, body, 'send')\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        self.env["ORCA_BRIEFS_BIN"] = str(fake_bin)

        self.write_lines(self.inbox, [{
            "id": self.ASK, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "2問あります", "questions": [self.question, self.question],
        }])
        q1 = self.ask(key=f"answer:worker::{self.ASK}:1", covers=[f"answer:worker::{self.ASK}:1"])
        q2 = self.ask(key=f"answer:worker::{self.ASK}:2", covers=[f"answer:worker::{self.ASK}:2"])
        self.write_lines(self.answers, [
            {"id": f"{self.ASK}:1", "ts": self.AT, "how": "send", "note": "一問目の答え"},
        ])
        send_mode.write_text("ok", encoding="utf-8")
        batch = "\n".join([
            json.dumps({"id": q2["id"], "answer": "二問目の答え", "answered_at": self.AT}, ensure_ascii=False),
            json.dumps({"id": q1["id"], "answer": "一問目の答え", "answered_at": self.AT}, ensure_ascii=False),
        ])
        res = self.run_tool("hourly_state.py", "answered-many", stdin=batch)
        self.assertEqual(res.returncode, 0, res.stderr)
        sent = [json.loads(row) for row in sent_records.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["ask_ids"], [f"{self.ASK}:2"])
        self.assertEqual(sent[0]["body"], "2: 二問目の答え")

        # Record-only failure after body was sent must NOT prompt resending the body via send.
        other_ask = "e1234567-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [{
            "id": other_ask, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "確認", "questions": [self.question],
        }])
        q3 = self.ask(key=f"answer:worker::{other_ask}", covers=[f"answer:worker::{other_ask}"])
        ans3 = self.root / "ans3.txt"
        ans3.write_text("承認する", encoding="utf-8")
        send_mode.write_text("record_failed", encoding="utf-8")
        rec_fail = self.run_tool("hourly_state.py", "answered", "--id", q3["id"],
                                 "--answer-file", str(ans3), "--answered-at", self.AT)
        self.assertEqual(rec_fail.returncode, 0, rec_fail.stderr)
        self.assertIn("再送不要", rec_fail.stderr)
        self.assertIn("inbox record-sent-answer", rec_fail.stderr)
        self.assertNotIn("再実行:", rec_fail.stderr)
        stop_hook = {"hook_event_name": "Stop", "cwd": "/w/hourly", "session_id": "hourly-session"}
        rec_stop = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        self.assertEqual(rec_stop.returncode, 0, rec_stop.stderr)
        reason = json.loads(rec_stop.stdout)["reason"]
        self.assertIn("inbox record-sent-answer", reason)
        self.assertIn("再送せず記録を再試行", reason)

    def test_backlog_pair_corrections_and_latest_superseding_correction_unblock_stop(self) -> None:
        fake_bin = self.root / "bin-r2"
        fake_bin.mkdir()
        sent_log = self.root / "r2-sent.jsonl"
        send_mode = self.root / "r2-mode.txt"
        fake_send = fake_bin / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "import answer_sync\n"
            "args = sys.argv[1:]\n"
            "ask_ids = args[args.index('--ask') + 1].split(',')\n"
            "body = Path(args[args.index('--file') + 1]).read_text(encoding='utf-8').strip()\n"
            f"with Path({str(sent_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps({'ask_ids': ask_ids, 'body': body}, ensure_ascii=False) + '\\n')\n"
            f"if Path({str(send_mode)!r}).read_text(encoding='utf-8').strip() == 'fail':\n"
            "    print('FAILED: busy')\n"
            "    sys.exit(1)\n"
            "answer_sync.record(ask_ids, body, 'send')\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        self.env["ORCA_BRIEFS_BIN"] = str(fake_bin)
        send_mode.write_text("ok", encoding="utf-8")

        # 1. Backlog pair: whole-ask correction delivers new approval (not stale one).
        pair_ask = "f1234567-1234-4567-8888-123456789abc"
        supplement = {"question": "補足はありますか？", "header": "補足", "multiSelect": False,
                      "options": [{"label": "補足なし", "description": "そのまま"}]}
        self.write_lines(self.inbox, [{
            "id": pair_ask, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "Backlog 投稿確認",
            "backlog_report": {"phase": "review", "space": "sample.backlog.com", "key": "PROJ-10", "report": "r10"},
            "questions": [self.question, supplement],
        }])
        sender = {"worktree": "/w/hourly", "session": "hourly-session", "call": "toolu_r2"}
        self.write_lines(self.answers, [
            {"id": f"{pair_ask}:1", "ts": self.AT, "how": "hourly_state.py answered", "note": "公開する", "sender": sender},
            {"id": f"{pair_ask}:2", "ts": self.AT, "how": "hourly_state.py answered", "note": "補足なし", "sender": sender},
        ])
        q_whole = self.ask(key=f"answer:worker::{pair_ask}", covers=[f"answer:worker::{pair_ask}"])
        q_part1 = self.ask(key=f"answer:worker::{pair_ask}:1", covers=[f"answer:worker::{pair_ask}:1"])
        ans1 = self.root / "p1.txt"
        ans1.write_text("公開する\n補足なし", encoding="utf-8")
        self.assertEqual(self.run_tool("hourly_state.py", "answered", "--id", q_whole["id"],
                                       "--answer-file", str(ans1), "--answered-at", self.AT).returncode, 0)
        # Whole-ask correction -> delivers 待つ / 補足なし.
        ans2 = self.root / "p2.txt"
        ans2.write_text("待つ\n補足なし", encoding="utf-8")
        reason = self.root / "r2-reason.txt"
        reason.write_text("訂正", encoding="utf-8")
        corr = self.run_tool("hourly_state.py", "answered", "--id", q_whole["id"],
                             "--answer-file", str(ans2), "--answered-at", self.AT,
                             "--replace-reason-file", str(reason))
        self.assertEqual(corr.returncode, 0, corr.stderr)
        sends = [json.loads(row) for row in sent_log.read_text(encoding="utf-8").splitlines()]
        self.assertIn("待つ", sends[-1]["body"])
        self.assertNotIn("公開する", sends[-1]["body"])

        # Part-1-only correction after delivery succeeds cleanly without failing on unchanged part-2.
        ans3 = self.root / "p3.txt"
        ans3.write_text("保留する", encoding="utf-8")
        part_corr = self.run_tool("hourly_state.py", "answered", "--id", q_part1["id"],
                                  "--answer-file", str(ans3), "--answered-at", self.AT,
                                  "--replace-reason-file", str(reason))
        self.assertEqual(part_corr.returncode, 0, part_corr.stderr)
        self.assertIn("sent: turn_started", part_corr.stderr)
        sends = [json.loads(row) for row in sent_log.read_text(encoding="utf-8").splitlines()]
        self.assertIn("保留する", sends[-1]["body"])

        # 2. Intermediate undelivered correction superseded by a later delivered correction allows Stop hook.
        normal_ask = "a9999999-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [{
            "id": normal_ask, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "確認", "questions": [self.question],
        }])
        q_norm = self.ask(key=f"answer:worker::{normal_ask}", covers=[f"answer:worker::{normal_ask}"])
        f_prep = self.root / "prep.txt"
        f_prep.write_text("準備する", encoding="utf-8")
        self.assertEqual(self.run_tool("hourly_state.py", "answered", "--id", q_norm["id"],
                                       "--answer-file", str(f_prep), "--answered-at", self.AT).returncode, 0)
        send_mode.write_text("fail", encoding="utf-8")
        f_pub = self.root / "pub.txt"
        f_pub.write_text("公開する", encoding="utf-8")
        self.assertEqual(self.run_tool("hourly_state.py", "answered", "--id", q_norm["id"],
                                       "--answer-file", str(f_pub), "--answered-at", self.AT,
                                       "--replace-reason-file", str(reason)).returncode, 0)
        send_mode.write_text("ok", encoding="utf-8")
        f_stop = self.root / "stop.txt"
        f_stop.write_text("中止する", encoding="utf-8")
        self.assertEqual(self.run_tool("hourly_state.py", "answered", "--id", q_norm["id"],
                                       "--answer-file", str(f_stop), "--answered-at", self.AT,
                                       "--replace-reason-file", str(reason)).returncode, 0)
        stop_hook = {"hook_event_name": "Stop", "cwd": "/w/hourly", "session_id": "hourly-session"}
        allowed = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(allowed.stdout.strip(), "")

    def test_follow_up_edge_cases_mismatch_hold_record_failure_dedup_and_part1_stop_unblock(self) -> None:
        import shlex

        fake_bin = self.root / "bin-edge"
        fake_bin.mkdir()
        sent_log = self.root / "edge-sent.jsonl"
        send_mode = self.root / "edge-mode.txt"
        send_at = self.root / "edge-at.txt"
        send_at.write_text(self.AT, encoding="utf-8")
        fake_send = fake_bin / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, shlex, sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "import answer_sync\n"
            "args = sys.argv[1:]\n"
            "ask_ids = args[args.index('--ask') + 1].split(',')\n"
            "body = Path(args[args.index('--file') + 1]).read_text(encoding='utf-8').strip()\n"
            f"with Path({str(sent_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps({'ask_ids': ask_ids, 'body': body}, ensure_ascii=False) + '\\n')\n"
            f"mode = Path({str(send_mode)!r}).read_text(encoding='utf-8').strip()\n"
            "if mode == 'fail':\n"
            "    print('FAILED: busy')\n"
            "    sys.exit(1)\n"
            "if mode == 'record_failed':\n"
            "    retry = ['/bin/inbox', 'record-sent-answer', *(f'--ask={a}' for a in ask_ids), "
            f"'--at={self.AT}', f'--answer={{body}}', '--terminal=t1']\n"
            "    print('FAILED: 本文は送信済みですが、回答を記録できませんでした: lock error')\n"
            "    print(f'回答の記録だけを再試行するコマンド: {shlex.join(retry)}')\n"
            "    sys.exit(1)\n"
            f"at_val = Path({str(send_at)!r}).read_text(encoding='utf-8').strip() or None\n"
            "answer_sync.record(ask_ids, body, 'send', at=at_val)\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        self.env["ORCA_BRIEFS_BIN"] = str(fake_bin)

        # 1. Multi-question normal ask: whole-ask record mismatch holds delivery without --replace-reason-file.
        ask_mis = "b1111111-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [{
            "id": ask_mis, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "2問確認", "questions": [self.question, self.question],
        }])
        self.write_lines(self.answers, [{
            "id": ask_mis, "ts": self.AT, "how": "hourly_state.py answered", "note": "1: 待つ\n2: 補足なし",
            "sender": {"worktree": "/w/hourly", "session": "hourly-session"},
        }])
        q_mis = self.ask(key=f"answer:worker::{ask_mis}", covers=[f"answer:worker::{ask_mis}"])
        ans_mis = self.root / "mis.txt"
        ans_mis.write_text("1: 公開する\n2: 補足なし", encoding="utf-8")
        send_mode.write_text("ok", encoding="utf-8")
        res_mis = self.run_tool("hourly_state.py", "answered", "--id", q_mis["id"],
                                "--answer-file", str(ans_mis), "--answered-at", self.AT)
        self.assertEqual(res_mis.returncode, 0, res_mis.stderr)
        self.assertIn("一致しないため自動配達を保留", res_mis.stderr)
        self.assertFalse(sent_log.exists())

        # 2. Record-only failure: (a) batch send -> single-part retry suppresses resend & keeps valid multi-line recovery;
        # (b) revert-to-same-text correction (公開する -> 待つ -> 公開する) is NOT suppressed by stale failure;
        # (c) legacy record-failures.json without digest/answer_index still suppresses resend.
        ask_multi = "b2222222-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [{
            "id": ask_multi, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "2問再試行", "questions": [self.question, self.question],
        }])
        self.answers.write_text("", encoding="utf-8")
        self.state.unlink()
        qm1 = self.ask(key=f"answer:worker::{ask_multi}:1", covers=[f"answer:worker::{ask_multi}:1"])
        qm2 = self.ask(key=f"answer:worker::{ask_multi}:2", covers=[f"answer:worker::{ask_multi}:2"])
        send_mode.write_text("record_failed", encoding="utf-8")
        batch = "\n".join([
            json.dumps({"id": qm1["id"], "answer": "一問目の答え", "answered_at": self.AT}, ensure_ascii=False),
            json.dumps({"id": qm2["id"], "answer": "二問目の答え", "answered_at": self.AT}, ensure_ascii=False),
        ])
        res_batch = self.run_tool("hourly_state.py", "answered-many", stdin=batch)
        self.assertEqual(res_batch.returncode, 0, res_batch.stderr)
        self.assertEqual(len(sent_log.read_text(encoding="utf-8").splitlines()), 1)
        # Saved recovery command must remain valid shlex even with multi-line --answer.
        failures_file = self.state.parent / "answer-deliveries" / "record-failures.json"
        saved_failures = json.loads(failures_file.read_text(encoding="utf-8"))
        rec_cmd = saved_failures[f"{ask_multi}:1"]["recovery"]
        parsed_argv = shlex.split(rec_cmd)
        self.assertIn("--answer=1: 一問目の答え\n2: 二問目の答え", parsed_argv)
        # Re-running single part qm1 must NOT resend.
        ans_m1 = self.root / "ans-m1.txt"
        ans_m1.write_text("一問目の答え", encoding="utf-8")
        res_m1 = self.run_tool("hourly_state.py", "answered", "--id", qm1["id"],
                               "--answer-file", str(ans_m1), "--answered-at", self.AT)
        self.assertEqual(res_m1.returncode, 0, res_m1.stderr)
        self.assertIn("再送不要", res_m1.stderr)
        self.assertEqual(len(sent_log.read_text(encoding="utf-8").splitlines()), 1)
        # Stop hook also outputs the complete multi-line recovery command.
        stop_hook = {"hook_event_name": "Stop", "cwd": "/w/hourly", "session_id": "hourly-session"}
        rec_stop = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        self.assertIn("2: 二問目の答え", json.loads(rec_stop.stdout)["reason"])

        # (b) 公開する (record_failed) -> 待つ (ok) -> 公開する (must send 3rd time, not suppressed by 1st failure).
        ask_rev = "b2222223-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [{
            "id": ask_rev, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "往復訂正", "questions": [self.question],
        }])
        self.answers.write_text("", encoding="utf-8")
        self.state.unlink()
        sent_log.write_text("", encoding="utf-8")
        q_rev = self.ask(key=f"answer:worker::{ask_rev}", covers=[f"answer:worker::{ask_rev}"])
        f_pub = self.root / "rev-pub.txt"
        f_pub.write_text("公開する", encoding="utf-8")
        f_wait = self.root / "rev-wait.txt"
        f_wait.write_text("待つ", encoding="utf-8")
        f_reason = self.root / "rev-reason.txt"
        f_reason.write_text("訂正", encoding="utf-8")
        send_mode.write_text("record_failed", encoding="utf-8")
        self.assertEqual(self.run_tool("hourly_state.py", "answered", "--id", q_rev["id"],
                                       "--answer-file", str(f_pub), "--answered-at", self.AT).returncode, 0)
        send_mode.write_text("ok", encoding="utf-8")
        self.assertEqual(self.run_tool("hourly_state.py", "answered", "--id", q_rev["id"],
                                       "--answer-file", str(f_wait), "--answered-at", self.AT,
                                       "--replace-reason-file", str(f_reason)).returncode, 0)
        send_mode.write_text("fail", encoding="utf-8")
        res_back = self.run_tool("hourly_state.py", "answered", "--id", q_rev["id"],
                                 "--answer-file", str(f_pub), "--answered-at", self.AT,
                                 "--replace-reason-file", str(f_reason))
        self.assertEqual(res_back.returncode, 0, res_back.stderr)
        self.assertEqual(len(sent_log.read_text(encoding="utf-8").splitlines()), 3)
        self.assertIn("再実行:", res_back.stderr)
        stop_after_back = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        stop_reason = json.loads(stop_after_back.stdout)["reason"]
        self.assertNotIn("record-sent-answer", stop_reason)

        # (c) Legacy record-failures.json (no digest/answer_index/part_text) still suppresses resend.
        ask_leg = "b2222224-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [{
            "id": ask_leg, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "旧履歴", "questions": [self.question],
        }])
        self.answers.write_text("", encoding="utf-8")
        self.state.unlink()
        sent_log.write_text("", encoding="utf-8")
        q_leg = self.ask(key=f"answer:worker::{ask_leg}", covers=[f"answer:worker::{ask_leg}"])
        failures_file.write_text(json.dumps({
            f"{ask_leg}:1": {
                "session": "hourly-session",
                "recovery": f"/bin/inbox record-sent-answer --ask={ask_leg}:1 --answer=承認する",
                "output": f"回答の記録だけを再試行するコマンド: /bin/inbox record-sent-answer --ask={ask_leg}:1 --answer=承認する",
                "at": self.AT,
            },
        }, ensure_ascii=False), encoding="utf-8")
        f_ok = self.root / "leg-ok.txt"
        f_ok.write_text("承認する", encoding="utf-8")
        send_mode.write_text("ok", encoding="utf-8")
        res_leg = self.run_tool("hourly_state.py", "answered", "--id", q_leg["id"],
                                "--answer-file", str(f_ok), "--answered-at", self.AT)
        self.assertEqual(res_leg.returncode, 0, res_leg.stderr)
        self.assertIn("再送不要", res_leg.stderr)
        self.assertEqual(sent_log.read_text(encoding="utf-8").strip(), "")

        # 3. Backlog pair: whole-ask correction followed by part-1-only correction delivers latest pair & unblocks Stop hook.
        pair_ask = "b3333333-1234-4567-8888-123456789abc"
        supplement = {"question": "補足はありますか？", "header": "補足", "multiSelect": False,
                      "options": [{"label": "補足なし", "description": "そのまま"}]}
        self.write_lines(self.inbox, [{
            "id": pair_ask, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "Backlog 投稿確認",
            "backlog_report": {"phase": "review", "space": "sample.backlog.com", "key": "PROJ-30", "report": "r30"},
            "questions": [self.question, supplement],
        }])
        sender = {"worktree": "/w/hourly", "session": "hourly-session", "call": "toolu_pair"}
        self.write_lines(self.answers, [
            {"id": f"{pair_ask}:1", "ts": self.AT, "how": "hourly_state.py answered", "note": "公開する", "sender": sender},
            {"id": f"{pair_ask}:2", "ts": self.AT, "how": "hourly_state.py answered", "note": "補足なし", "sender": sender},
        ])
        self.state.unlink()
        sent_log.write_text("", encoding="utf-8")
        q_whole = self.ask(key=f"answer:worker::{pair_ask}", covers=[f"answer:worker::{pair_ask}"])
        q1 = self.ask(key=f"answer:worker::{pair_ask}:1", covers=[f"answer:worker::{pair_ask}:1"])
        send_mode.write_text("ok", encoding="utf-8")
        t2 = "2026-11-14T09:05:00+00:00"
        t3 = "2026-11-14T09:10:00+00:00"
        f_init = self.root / "pair-init.txt"
        f_init.write_text("公開する\n補足なし", encoding="utf-8")
        self.assertEqual(self.run_tool("hourly_state.py", "answered", "--id", q_whole["id"],
                                       "--answer-file", str(f_init), "--answered-at", self.AT).returncode, 0)
        # Whole-ask correction at t2.
        send_at.write_text(t2, encoding="utf-8")
        f_wcorr = self.root / "pair-wcorr.txt"
        f_wcorr.write_text("待つ\n補足なし", encoding="utf-8")
        corr_w = self.python(
            "from unittest.mock import patch\n"
            "import hourly_state\n"
            f"with patch.object(hourly_state, 'stamp', return_value={t2!r}):\n"
            f"    rc = hourly_state.main(['answered', '--id', {q_whole['id']!r}, "
            f"'--answer-file', {str(f_wcorr)!r}, '--answered-at', {self.AT!r}, "
            f"'--replace-reason-file', {str(f_reason)!r}])\n"
            "assert rc == 0, rc\n"
        )
        self.assertEqual(corr_w.returncode, 0, corr_w.stderr)
        # Part-1-only correction at t3 after whole-ask correction.
        send_at.write_text(t3, encoding="utf-8")
        f_p1 = self.root / "pair-p1.txt"
        f_p1.write_text("中止する", encoding="utf-8")
        corr_p1 = self.python(
            "from unittest.mock import patch\n"
            "import hourly_state\n"
            f"with patch.object(hourly_state, 'stamp', return_value={t3!r}):\n"
            f"    rc = hourly_state.main(['answered', '--id', {q1['id']!r}, "
            f"'--answer-file', {str(f_p1)!r}, '--answered-at', {self.AT!r}, "
            f"'--replace-reason-file', {str(f_reason)!r}])\n"
            "assert rc == 0, rc\n"
        )
        self.assertEqual(corr_p1.returncode, 0, corr_p1.stderr)
        sends = [json.loads(row) for row in sent_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(sends), 3, sends)
        self.assertEqual(sends[-1]["body"], "1: 中止する\n2: 補足なし")
        allowed = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(allowed.stdout.strip(), "", allowed.stdout)

        # 4. Backlog pair: (a) part-1 correction record-only failure does NOT resend on retry despite earlier part-2 delivery;
        # (b) numbered multiline supplement delivers & unblocks, while ambiguous unnumbered 3-line correction blocks Stop.
        t4 = "2026-11-14T09:15:00+00:00"
        f_p1_fail = self.root / "pair-p1-fail.txt"
        f_p1_fail.write_text("保留する", encoding="utf-8")
        send_mode.write_text("record_failed", encoding="utf-8")
        send_at.write_text(t4, encoding="utf-8")
        corr_p1_fail = self.python(
            "from unittest.mock import patch\n"
            "import hourly_state\n"
            f"with patch.object(hourly_state, 'stamp', return_value={t4!r}):\n"
            f"    rc = hourly_state.main(['answered', '--id', {q1['id']!r}, "
            f"'--answer-file', {str(f_p1_fail)!r}, '--answered-at', {self.AT!r}, "
            f"'--replace-reason-file', {str(f_reason)!r}])\n"
            "assert rc == 0, rc\n"
        )
        self.assertEqual(corr_p1_fail.returncode, 0, corr_p1_fail.stderr)
        count_after_fail = len(sent_log.read_text(encoding="utf-8").splitlines())
        retry_p1 = self.run_tool("hourly_state.py", "answered", "--id", q1["id"],
                                 "--answer-file", str(f_p1_fail), "--answered-at", self.AT)
        self.assertEqual(retry_p1.returncode, 0, retry_p1.stderr)
        self.assertIn("再送不要", retry_p1.stderr)
        self.assertEqual(len(sent_log.read_text(encoding="utf-8").splitlines()), count_after_fail)

        t5 = "2026-11-14T09:20:00+00:00"
        f_multi_sup = self.root / "pair-multi-sup.txt"
        f_multi_sup.write_text("1: 待つ\n2: 補足1行目\n補足2行目", encoding="utf-8")
        send_mode.write_text("ok", encoding="utf-8")
        send_at.write_text(t5, encoding="utf-8")
        corr_ms = self.python(
            "from unittest.mock import patch\n"
            "import hourly_state\n"
            f"with patch.object(hourly_state, 'stamp', return_value={t5!r}):\n"
            f"    rc = hourly_state.main(['answered', '--id', {q_whole['id']!r}, "
            f"'--answer-file', {str(f_multi_sup)!r}, '--answered-at', {self.AT!r}, "
            f"'--replace-reason-file', {str(f_reason)!r}])\n"
            "assert rc == 0, rc\n"
        )
        self.assertEqual(corr_ms.returncode, 0, corr_ms.stderr)
        self.assertEqual(self.run_tool("stop_check.py", stdin=json.dumps(stop_hook)).stdout.strip(), "")

        t6 = "2026-11-14T09:25:00+00:00"
        f_ambig = self.root / "pair-ambig.txt"
        f_ambig.write_text("待つ\n補足1\n補足2", encoding="utf-8")
        corr_amb = self.python(
            "from unittest.mock import patch\n"
            "import hourly_state\n"
            f"with patch.object(hourly_state, 'stamp', return_value={t6!r}):\n"
            f"    rc = hourly_state.main(['answered', '--id', {q_whole['id']!r}, "
            f"'--answer-file', {str(f_ambig)!r}, '--answered-at', {self.AT!r}, "
            f"'--replace-reason-file', {str(f_reason)!r}])\n"
            "assert rc == 0, rc\n"
        )
        self.assertEqual(corr_amb.returncode, 0, corr_amb.stderr)
        blocked_amb = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        self.assertEqual(json.loads(blocked_amb.stdout)["decision"], "block")

        # 5. Normal multi-question ask: whole-ask record failure guides recovery in Stop hook; mixed batch doesn't double
        # numbers or resend already-recorded-failed part 1; legacy doubled-number recovery suppresses resend.
        ask_norm2 = "b4444444-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [{
            "id": ask_norm2, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "通常2問", "questions": [self.question, self.question],
        }])
        self.answers.write_text("", encoding="utf-8")
        self.state.unlink()
        sent_log.write_text("", encoding="utf-8")
        qn_whole = self.ask(key=f"answer:worker::{ask_norm2}", covers=[f"answer:worker::{ask_norm2}"])
        f_nw = self.root / "norm2-whole.txt"
        f_nw.write_text("1: 待つ\n2: 補足なし", encoding="utf-8")
        send_mode.write_text("record_failed", encoding="utf-8")
        self.assertEqual(self.run_tool("hourly_state.py", "answered", "--id", qn_whole["id"],
                                       "--answer-file", str(f_nw), "--answered-at", self.AT).returncode, 0)
        stop_nw = self.run_tool("stop_check.py", stdin=json.dumps(stop_hook))
        self.assertIn("record-sent-answer", json.loads(stop_nw.stdout)["reason"])

        # Mixed batch with part-1 already record-failed sends only part-2 without doubling numbers.
        ask_mix = "b5555555-1234-4567-8888-123456789abc"
        self.write_lines(self.inbox, [{
            "id": ask_mix, "ts": "2026-11-14T09:00:00Z", "kind": "ask", "worktree": "worker",
            "text": "混在2問", "questions": [self.question, self.question],
        }])
        self.answers.write_text("", encoding="utf-8")
        self.state.unlink()
        sent_log.write_text("", encoding="utf-8")
        qx_whole = self.ask(key=f"answer:worker::{ask_mix}", covers=[f"answer:worker::{ask_mix}"])
        qx1 = self.ask(key=f"answer:worker::{ask_mix}:1", covers=[f"answer:worker::{ask_mix}:1"])
        send_mode.write_text("record_failed", encoding="utf-8")
        f_x1 = self.root / "mix-1.txt"
        f_x1.write_text("待つ", encoding="utf-8")
        self.assertEqual(self.run_tool("hourly_state.py", "answered", "--id", qx1["id"],
                                       "--answer-file", str(f_x1), "--answered-at", self.AT).returncode, 0)
        send_mode.write_text("ok", encoding="utf-8")
        mix_batch = "\n".join([
            json.dumps({"id": qx1["id"], "answer": "待つ", "answered_at": self.AT}, ensure_ascii=False),
            json.dumps({"id": qx_whole["id"], "answer": "1: 待つ\n2: 補足なし", "answered_at": self.AT}, ensure_ascii=False),
        ])
        res_mix = self.run_tool("hourly_state.py", "answered-many", stdin=mix_batch)
        self.assertEqual(res_mix.returncode, 0, res_mix.stderr)
        mix_sends = [json.loads(row) for row in sent_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(mix_sends), 2, mix_sends)
        self.assertEqual(mix_sends[1]["ask_ids"], [f"{ask_mix}:2"])
        self.assertEqual(mix_sends[1]["body"], "2: 補足なし")


if __name__ == "__main__":
    unittest.main()
