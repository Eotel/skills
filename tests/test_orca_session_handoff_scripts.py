"""Offline behavior tests for the hourly handoff that adds what changed after the scan."""

import importlib.util
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

NO_BOARD_COMPONENT = tempfile.TemporaryDirectory(prefix="triage-tests-bin-")
os.environ["ORCA_BRIEFS_BIN"] = NO_BOARD_COMPONENT.name



SCRIPT = Path(__file__).resolve().parents[1] / "orca-session-triage" / "scripts" / "handoff.py"
sys.path.insert(0, str(SCRIPT.parent))
spec = importlib.util.spec_from_file_location("lead_decisions", SCRIPT.with_name("lead_decisions.py"))
assert spec is not None and spec.loader is not None
lead_decisions = importlib.util.module_from_spec(spec)
# dataclasses resolve string annotations through sys.modules.
sys.modules[spec.name] = lead_decisions
spec.loader.exec_module(lead_decisions)


class HandoffTests(unittest.TestCase):
    def test_send_checks_a_worktree_named_only_in_the_body_until_it_speaks_again(self) -> None:
        self.inbox.touch()
        self.decisions.write_text(json.dumps({"id": "decision", "decision": "no-handoff:other-mac::/w/lane",
                                              "answer": "この作業場の質問は引き継がない。",
                                              "decided_at": "2026-12-29T02:00:00Z"}) + "\n")
        orca, clock = self.root / "orca", self.root / "last-message.txt"
        local_path = self.root / "home" / "lane"
        orca.write_text(
            f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
            "command = sys.argv[1:3]\n"
            "if command == ['worktree', 'ps']:\n"
            f"    ts = int(Path({str(clock)!r}).read_text())\n"
            f"    path = '/w/lane' if '--environment' in sys.argv else {str(local_path)!r}\n"
            "    rows = [{'path': path, 'worktreeId': f'repo::{path}', 'repo': 'repo', 'agents': "
            "[{'agentType': 'claude', 'state': 'idle', 'updatedAt': ts, 'lastAssistantMessage': 'Question'}]}]\n"
            "    if os.environ.get('AMBIGUOUS_WORKTREES'):\n"
            "        rows.append({'path': '/other/lane'})\n"
            "    print(json.dumps({'worktrees': rows, 'truncated': False}))\n"
            "elif command == ['terminal', 'list']:\n"
            "    print(json.dumps({'terminals': [], 'truncated': False}))\n"
            "else:\n"
            "    sys.exit(2)\n"
        )
        orca.chmod(0o755)
        def report() -> str:
            return json.dumps({"id": "abcdefabcd12", "kind": "ask", "ts": "2026-12-29T03:00:00Z",
                               "repo": "repo", "worktree": "lane", "host": "other-mac", "text": "New question"}) + "\n"

        for body, hour, allow, ask in (("other-mac::lane", 1, False, ""), ("lane", 1, True, ""),
                                       ("other-mac::lane", 1, True, report()), ("other-mac::lane", 3, True, "")):
            with self.subTest(body=body, hour=hour, ask=bool(ask)):
                self.body.write_text(f"`{body}` の質問を引き継ぎます。\n")
                self.inbox.write_text(ask)
                self.sent.unlink(missing_ok=True)
                at = datetime(2026, 12, 29, hour, tzinfo=timezone.utc)
                clock.write_text(str(int(at.timestamp() * 1000)))
                result = self.run_tool("--since", "0", "--force", "--orca", str(orca))
                if not allow:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("handoff: 未送信", result.stderr)
                    self.assertIn("この作業場の質問は引き継がない。", result.stderr)
                    self.assertIn("2026-12-29T02:00:00Z", result.stderr)
                    self.assertIn("--handoff other-mac::/w/lane", result.stderr)
                    self.assertFalse(self.sent.exists())
                    self.assertFalse(self.handed_off.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(self.sent.exists())

        self.sent.unlink()
        clock.write_text(str(int(datetime(2026, 12, 29, 1, tzinfo=timezone.utc).timestamp() * 1000)))
        self.decisions.write_text(json.dumps({"id": "local", "decision": f"no-handoff:{local_path}",
                                              "answer": "Exclude local questions", "decided_at": "2026-12-29T02:00:00Z"}) + "\n")
        self.body.write_text("`~/lane` の質問を引き継ぎます。\n")
        result = self.run_tool("--since", "0", "--force", "--orca", str(orca))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Exclude local questions", result.stderr)
        self.assertFalse(self.sent.exists())

        self.body.write_text("lane の質問を引き継ぎます。\n")
        result = self.run_tool("--since", "0", "--force", "--orca", str(orca), env={"AMBIGUOUS_WORKTREES": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("同名の作業場が複数", result.stderr)
        self.assertTrue(self.sent.exists())

    def test_send_refuses_fused_decision_keys_without_sending_or_recording(self) -> None:
        self.inbox.touch()
        result = self.run_tool("--since", "0", "--decision", "send:first send:second", "--force")
        self.assertEqual(result.returncode, 1)
        self.assertIn("zsh", result.stderr)
        self.assertFalse(self.sent.exists())
        self.assertFalse(self.handed_off.exists())

    def test_send_lists_recent_pr_answers_and_sends_the_handoff(self) -> None:
        self.body.write_text("https://github.com/example/one/pull/12 と example/two#12 を確認する。\n")
        asked = {"kind": "ask", "worktree": "triage", "ts": "2026-12-01T02:00:00Z"}
        answer = {"ts": "2026-12-01T12:00:00+09:00", "how": "inbox_read.py answered",
                  "sender": {"worktree": "/fixture/orca/custom-lead"}}
        texts = {"qualified": "example/one#12 は確認済み。", "ambiguous": "#12 は保留。",
                 "different-number": "#123 は確認済み。"}
        self.inbox.write_text("".join(json.dumps({**asked, "id": key}) + "\n" for key in texts))
        records = [{**answer, "id": "qualified", "how": []},
                   {**answer, "id": "qualified"},
                   {**answer, "id": "qualified", "note": "訂正前の回答 example/one#12"},
                   *({**answer, "id": key, "note": note} for key, note in texts.items())]
        (self.root / "ask-answers.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records))
        gh = self.root / "gh"
        gh.write_text(
            f"#!{sys.executable}\nimport json, re, sys\n"
            "repo = re.search(r'name: \"(.*?)\"', sys.argv[-1])[1]\n"
            "at = '2026-12-01T02:30:00Z' if repo == 'one' else '2026-12-01T03:30:00Z'\n"
            "print(json.dumps({'data': {'repository': {'pr_12': {'updatedAt': at}}}}))\n")
        gh.chmod(0o755)
        (self.root / "hourly-state.json").write_text(json.dumps({
            "version": 1, "left": {}, "questions": {}, "handoffs": {},
            "lead": {"worktree": "/fixture/orca/custom-lead"},
        }))
        for lead_option in (("--lead-worktree", "/fixture/orca/custom-lead"), ()):
            with self.subTest(lead_option=lead_option):
                result = self.run_tool("--since", "0", "--force", *lead_option,
                                       env={"PATH": f"{self.root}:{os.environ['PATH']}", "ORCA_TRIAGE_ROLES": ""})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.sent.exists())
                self.assertIn("ask qualified", result.stderr)
                self.assertIn("asana:<項目>:example/one#12", result.stderr)
                self.assertIn("--value '<値>'", result.stderr)
                self.assertNotIn("訂正前の回答", result.stderr)
                self.assertIn("回答候補（", result.stderr)
                self.assertIn("ask ambiguous", result.stderr)
                self.assertNotIn("example/two#12", result.stderr)
                self.assertNotIn("different-number", result.stderr)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "Application Support"
        self.root.mkdir()
        self.inbox = self.root / "inbox.jsonl"
        self.decisions = self.root / "lead-decisions.jsonl"
        self.handed_off = self.root / "handed-off.jsonl"
        self.projects = self.root / "projects"
        self.sent = self.root / "sent.json"
        self.given = self.root / "given.json"
        self.refusal = self.root / "refusal.txt"
        # triage-notify is outside this repository: refuse a check when refusal.txt exists, record the body and
        # the appendix it was given, and record the arguments with the report as triage-notify composes it.
        self.notify = self.root / "triage-notify"
        self.notify.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            f"refusal = Path({str(self.refusal)!r})\n"
            "if '--check-only' in args:\n"
            "    sys.exit(refusal.read_text() if refusal.exists() else 0)\n"
            "appendix = ''\n"
            "if '--appendix-file' in args:\n"
            "    at = args.index('--appendix-file')\n"
            "    appendix = Path(args[at + 1]).read_text().rstrip('\\n')\n"
            "    del args[at:at + 2]\n"
            f"open({str(self.given)!r}, 'w').write(json.dumps({{'text': args[-1], 'appendix': appendix}}))\n"
            "args[-1] = args[-1].strip() + ('\\n\\n' + appendix if appendix else '')\n"
            f"open({str(self.sent)!r}, 'w').write(json.dumps(args))\n")
        self.notify.chmod(0o755)
        self.body = self.root / "body.txt"
        self.body.write_text("定時の引き継ぎ: A を消してよいか\n")
        self.handoffs = self.root / "handoffs"
        self.board = self.root / "events.jsonl"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_tool(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), "send", "--inbox", str(self.inbox),
                               "--decisions-file", str(self.decisions), "--handed-off-file", str(self.handed_off),
                               "--state-file", str(self.root / "hourly-state.json"),
                               "--claude-projects", str(self.projects), "--handoffs-dir", str(self.handoffs),
                               "--board-events", str(self.board),
                               "--notify", str(self.notify), "--body-file", str(self.body), *args],
                              capture_output=True, text=True,
                              env={**os.environ, "ORCA_WORKTREE_ID": "repo1::/w/triage", "TRIAGE_HOST": "mac-a",
                                   "ORCA_TERMINAL_HANDLE": "term_me", "ORCA_PANE_KEY": "",
                                   "TRIAGE_ASK_ANSWERS": str(self.root / "ask-answers.jsonl"),
                                   "CLAUDE_CONFIG_DIR": str(self.root), "CLAUDE_PID": "86520",
                                   "HOME": str(self.root / "home"), **(env or {})})

    def last(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), "last", "--handoffs-dir", str(self.handoffs)],
                              capture_output=True, text=True)

    def test_send_without_since_uses_only_the_recorded_offset_for_this_pane_and_inbox(self) -> None:
        first = json.dumps({"id": "seen", "kind": "info", "text": "before"}) + "\n"
        later = json.dumps({"id": "new", "kind": "info", "text": "after", "worktree": "lane"}) + "\n"
        self.inbox.write_text(first + later)
        reads = self.root / "reads"
        for directory, pane, inbox, offset in (
            ("20261125T010000Z-matching", "tab:leaf", self.inbox, len(first.encode())),
            ("20261125T020000Z-other", "tab:another", self.inbox, 0),
            ("20261125T030000Z-other-inbox", "tab:leaf", self.root / "other.jsonl", 0),
        ):
            path = reads / directory / "inbox.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"pane": pane, "inbox": str(inbox.resolve()), "next_offset": offset}))
        result = self.run_tool("--reads-dir", str(reads), "--force", env={"ORCA_PANE_KEY": "tab:leaf"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("id=new", self.sent.read_text())
        self.assertNotIn("id=seen", self.sent.read_text())

    def notify_appending(self, *before: dict[str, str]) -> None:
        """A triage-notify that appends `before`, then the report it was given, as triage-notify records it."""
        self.notify.write_text(
            f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
            "if '--check-only' in sys.argv: sys.exit(0)\n"
            "appendix = Path(sys.argv[sys.argv.index('--appendix-file') + 1]).read_text().rstrip('\\n')\n"
            f"lines = [json.dumps(item) for item in {list(before)!r}]\n"
            "lines.append(json.dumps({'id': 'own', 'host': os.environ['TRIAGE_HOST'], 'kind': sys.argv[2],"
            " 'worktree': os.path.basename(os.environ['ORCA_WORKTREE_ID'].partition('::')[2]),"
            " 'text': sys.argv[-1].strip() + '\\n\\n' + appendix}))\n"
            f"open({str(self.inbox)!r}, 'a').write(''.join(line + '\\n' for line in lines))\n")

    def test_adds_reports_that_arrived_after_the_scan_and_the_lead_s_current_state(self) -> None:
        seen = json.dumps({"id": "s1", "ts": "t0", "kind": "ask", "worktree": "a", "text": "走査の前の質問"}) + "\n"
        late = [{"id": "l1", "ts": "t1", "kind": "ask", "repo": "app", "worktree": "b", "text": "後の質問\n二行目"},
                {"id": "l2", "ts": "t2", "kind": "info", "repo": "app", "worktree": "c", "text": "経" * 200}]
        self.inbox.write_text(seen + "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in late))
        lead = self.projects / "-w-triage-lead" / "s.jsonl"
        lead.parent.mkdir(parents=True)
        lead.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in [
            {"type": "user", "message": {"role": "user", "content": "三浦さんの答え: merge してよい"}},
            {"type": "assistant", "timestamp": "2026-10-27T03:04:00Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "merge を始めました"}]}}]))

        result = self.run_tool("--since", str(len(seen.encode())), "--decision", "remove:/w/a",
                               "--lead-worktree", "/w/triage-lead")

        self.assertEqual(result.returncode, 0, result.stderr)
        sent = json.loads(self.sent.read_text())
        self.assertEqual(sent[:4], ["--kind", "ask", "--waits-on", "指揮"])
        body = sent[-1]
        self.assertTrue(body.startswith("定時の引き継ぎ: A を消してよいか"))
        self.assertIn("走査の開始後に届いた報告: 2 件", body)
        self.assertIn("t1 ask app/b id=l1\n後の質問\n二行目", body)
        self.assertIn("t2 info app/c id=l2  " + "経" * 160 + "…", body)
        self.assertNotIn("走査の前の質問", body)
        self.assertIn("未回答の質問 0 件。最後の発言 2026-10-27T12:04:00+09:00: merge を始めました", body)
        self.assertEqual(result.stdout.strip(), f"NEXT_OFFSET={self.inbox.stat().st_size}")

    def test_refuses_to_hand_off_a_question_the_lead_already_answered(self) -> None:
        self.inbox.write_text("")
        self.decisions.write_text(json.dumps({"id": "x", "decision": "remove:/w/a", "answer": "消してよい",
                                              "decided_at": "2026-10-27T03:04:00+09:00"}, ensure_ascii=False) + "\n")

        result = self.run_tool("--since", "0", "--decision", "remove:/w/a", "--decision", "merge:PR#9")

        self.assertEqual(result.returncode, 1)
        self.assertIn("remove:/w/a", result.stderr)
        self.assertIn("消してよい", result.stderr)
        self.assertFalse(self.sent.exists())
        self.assertFalse(self.handed_off.exists())

    def test_refusal_includes_settled_keys_late_events_and_the_leads_current_state(self) -> None:
        report = {"id": "eeeeeeee-ask", "kind": "ask", "ts": "2026-11-10T09:00:00+09:00",
                  "worktree": "lane", "handle": "term_lane", "text": "どちらで進めますか？"}
        self.inbox.write_text(seen := json.dumps(report) + "\n")
        self.body.write_text("lane の ask eeeeeeee を確認してください。")
        self.decisions.write_text(json.dumps({"id": "decision", "decision": "remove:/w/a", "answer": "保留",
                                              "decided_at": "2026-11-10T09:01:00+09:00"}) + "\n")
        (self.root / "ask-answers.jsonl").write_text(json.dumps({"id": report["id"], "how": "send",
                                                               "note": "先に修正",
                                                               "ts": "2026-11-10T09:02:00+09:00"}) + "\n")
        self.board.write_text(json.dumps({"id": "aaaaaaaa-send", "type": "send", "source": "send", "to": "term_lane",
                                          "from": "term_lead", "worktree": "triage-lead", "text": "修正を開始",
                                          "ts": "2026-11-10T09:03:00+09:00"}) + "\n")
        start = int(datetime.fromisoformat("2026-11-10T09:02:30+09:00").timestamp() * 1000)
        orca = self.root / "orca"
        records = {"worktrees": [{"path": "/w/triage-lead", "worktreeId": "lead",
                                  "agents": [{"agentType": "claude", "state": "working", "stateStartedAt": start}]}],
                   "truncated": False, "terminals": []}
        orca.write_text(f"#!{sys.executable}\nimport json\nprint(json.dumps({records!r}))\n")
        orca.chmod(0o755)

        result = self.run_tool("--since", str(len(seen.encode())), "--decision", "remove:/w/a",
                               "--lead-worktree", "/w/triage-lead", "--orca", str(orca))

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("remove:/w/a: 保留", result.stderr)
        self.assertIn("--seen eeeeeeee-ask --seen aaaaaaaa-send", result.stderr)
        self.assertIn("2026-11-10T09:02:30+09:00", result.stderr)
        self.assertIn("working", result.stderr)
        self.assertFalse(self.sent.exists())

    def test_send_prints_pending_question_details_and_confirms_delivery_without_changing_the_offset_format(self) -> None:
        self.inbox.write_text("")
        lead = self.projects / "-w-triage-lead" / "s.jsonl"
        lead.parent.mkdir(parents=True)
        asked = "2026-11-24T15:18:00Z"
        lead.write_text(json.dumps({"type": "assistant", "timestamp": asked, "message": {"role": "assistant",
                                   "content": [{"type": "tool_use", "name": "AskUserQuestion", "id": "pending",
                                                "input": {"questions": [{"header": "依存更新",
                                                                         "question": "進めますか？"}]}}]}}) + "\n")

        result = self.run_tool("--since", "0", "--lead-worktree", "/w/triage-lead")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "NEXT_OFFSET=0")
        sent = json.loads(self.sent.read_text())[-1]
        for shown in (sent, result.stderr):
            self.assertIn("依存更新", shown)
            self.assertIn("2026-11-25T00:18:00+09:00", shown)
            self.assertIn("分経過", shown)
        self.assertIn("送信済み", result.stderr)

    def test_commitment_lock_is_retried_without_resending_the_handoff(self) -> None:
        self.inbox.write_text("")
        binary = self.root / "bin"
        binary.mkdir()
        fail_for = binary / "fail-for"
        counter = binary / "counter"
        (binary / "orca_board_commitments.py").write_text(
            "from contextlib import contextmanager\nfrom pathlib import Path\n"
            "class CommitmentWriteError(RuntimeError): pass\n"
            "def read_lines(path): return path.read_text().splitlines(keepends=True) if path.exists() else []\n"
            "def read_document(path): return path.read_text() if path.exists() else None\n"
            "@contextmanager\ndef writing(path, *, lines=None, document=None):\n"
            f"    counter = Path({str(counter)!r})\n"
            "    attempt = (int(counter.read_text()) if counter.exists() else 0) + 1\n"
            "    counter.write_text(str(attempt))\n"
            f"    if attempt <= int(Path({str(fail_for)!r}).read_text()):\n"
            "        raise CommitmentWriteError('database is locked')\n"
            "    yield True\n")
        args = ("--since", "0", "--decision", "remove:/w/a")
        env = {"ORCA_BRIEFS_BIN": str(binary)}
        fail_for.write_text("4")

        failed = self.run_tool(*args, env=env)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("未送信", failed.stderr)
        self.assertIn("database is locked", failed.stderr)
        self.assertEqual(counter.read_text(), "3")
        self.assertFalse(self.sent.exists())
        self.assertFalse(self.handed_off.exists())

        sent = self.run_tool(*args, env=env)
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertEqual(counter.read_text(), "5")
        self.assertEqual(len(self.handed_off.read_text().splitlines()), 1)
        self.assertTrue(self.sent.exists())

    def test_removal_waits_for_each_late_ask_and_info_to_be_seen(self) -> None:
        previous = json.dumps({"id": "old", "kind": "ask", "worktree": "lane", "text": "before"}) + "\n"
        reports = [{"id": "aaaaaaaa-1111", "kind": "ask", "worktree": "lane", "text": "keep working"},
                   {"id": "bbbbbbbb-2222", "kind": "info", "worktree": "lane", "text": "new work"},
                   {"id": "other", "kind": "ask", "worktree": "other", "text": "unrelated"}]
        self.inbox.write_text(previous + "".join(json.dumps(item) + "\n" for item in reports))
        for key in ("remove:/w/lane", "remove:remote::/w/lane"):
            with self.subTest(key=key):
                args = ("--since", str(len(previous.encode())), "--decision", key)
                refused = self.run_tool(*args)
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn("aaaaaaaa-1111", refused.stderr)
                self.assertIn("bbbbbbbb-2222", refused.stderr)
                self.assertIn("--seen aaaaaaaa-1111 --seen bbbbbbbb-2222", refused.stderr)
                self.assertNotIn("id=other", refused.stderr)
                self.assertFalse(self.sent.exists())
                self.assertFalse(self.handed_off.exists())
                one = self.run_tool(*args, "--seen", "aaaaaaaa")
                self.assertEqual(one.returncode, 1, one.stderr)
                self.assertNotIn("id=aaaaaaaa-1111", one.stderr)
                both = self.run_tool(*args, "--seen", "aaaaaaaa", "--seen", "bbbbbbbb")
                self.assertEqual(both.returncode, 0, both.stderr)
                self.sent.unlink()
                self.handed_off.unlink()

    def test_refuses_while_the_lead_handed_work_to_a_worktree_the_body_names(self) -> None:
        scanned = {"id": "s1", "ts": "2026-11-16T09:00:00+09:00", "kind": "info", "worktree": "fix-ledger",
                   "handle": "term_fix", "text": "調べ終わりました"}
        seen = json.dumps(scanned, ensure_ascii=False) + "\n"
        self.inbox.write_text(seen)
        lead = {"type": "send", "source": "send", "from": "term_lead", "worktree": "triage-lead"}
        self.board.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in [
            {**lead, "id": "old00000-send", "ts": "2026-11-16T08:50:00+0900", "to": "term_fix", "text": "前の依頼"},
            {**lead, "id": "a7b6d5ce-send", "ts": "2026-11-16T09:01:51+0900", "to": "term_fix",
             "text": "#18 の新しい依頼です（PR を作る）"},
            {**lead, "id": "unnamed0-send", "ts": "2026-11-16T09:02:00+0900", "to": "term_other", "text": "別の作業場へ"},
            {"type": "send", "source": "send", "id": "lane0000-send", "ts": "2026-11-16T09:03:00+0900",
             "from": "term_lane", "worktree": "read-prod", "to": "term_fix", "text": "担当どうしの連絡"},
            {"type": "start", "source": "spawn-lane", "id": "d1de47a2-start", "ts": "2026-11-16T09:07:28+0900",
             "from": "term_lead", "to": "term_new", "worktree": "/w/jst-fix", "task": "jst-fix",
             "brief": "/b/jst-fix.md"}]))
        self.body.write_text("閉じる候補: fix-ledger（分類の判定 finished）と jst-fix\n")
        args = ("--since", str(len(seen.encode())), "--lead-worktree", "/w/triage-lead")

        refused = self.run_tool(*args)
        self.assertFalse(self.sent.exists())
        reflected = self.run_tool(*args, "--seen", "a7b6d5ce", "--seen", "d1de47a2")

        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("11/16 09:01:51 送った triage-lead → fix-ledger id=a7b6d5ce-send  #18 の新しい依頼です",
                      refused.stderr)
        self.assertIn("id=d1de47a2-start", refused.stderr)
        for other in ("old00000", "unnamed0", "lane0000"):
            self.assertNotIn(other, refused.stderr)
        self.assertEqual(reflected.returncode, 0, reflected.stderr)
        self.sent.unlink()
        self.body.write_text("閉じる候補は上の鍵の 1 件\n")
        keyed = self.run_tool(*args, "--decision", "remove:mac::/w/fix-ledger")
        self.assertEqual(keyed.returncode, 1, keyed.stderr)
        self.assertIn("id=a7b6d5ce-send", keyed.stderr)
        self.assertFalse(self.sent.exists())

    def test_lead_state_marks_only_notifications_whose_every_report_was_read_or_answered(self) -> None:
        ids = [f"aaaaaaaa-0000-0000-0000-{number:012d}" for number in range(8)]
        reports: list[dict] = [{"id": ident, "kind": "ask", "text": "Proceed?", "ts": "2026-11-14T00:00:00Z"}
                               for ident in ids]
        reports[0]["questions"] = [{"question": "Release now?", "context": "The report will be public.",
                                    "recommended": "Wait", "options": [
                                        {"label": "Wait", "description": "Keep it private"}]}]
        reports[5]["text"] = "Long report " * 30
        reports[6]["questions"] = [{"question": "Publish the complete report?", "header": "Publication",
                                    "recommended": "Wait", "options": [
                                        {"label": "Wait", "description": "Keep it private"}]}]
        self.inbox.write_text("".join(json.dumps(report) + "\n" for report in reports))
        (self.root / "ask-answers.jsonl").write_text("".join(json.dumps(item) + "\n" for item in [
            {"id": ids[1], "ts": "2026-11-14T00:03:00Z", "how": "send", "note": "Proceed"},
            {"id": ids[2], "ts": "2026-11-14T00:03:00Z", "how": "answered", "note": "administrative mark"}]))
        def notification(named: list[str]) -> str:
            return "<task-notification>\n<event>" + "\n".join(
                f"ask app/lane id={ident} Proceed?" for ident in named) + "</event>\n</task-notification>"
        rows = [{"type": "user", "timestamp": "2026-11-14T00:00:30Z", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "old", "content": ids[3]}]}},
            *({"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-11-14T00:01:00Z",
               "content": notification(named)} for named in ([ids[0]], [ids[1]], [ids[2]], [ids[3]],
                                                            [ids[4]], [ids[0], ids[2]], [ids[5]], [ids[6]], [ids[7]])),
            {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-11-14T00:01:00Z",
             "content": f"User instruction mentioning {ids[0]}"},
            {"type": "user", "timestamp": "2026-11-14T00:02:00Z", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "read", "content": [
                    {"type": "text", "text": f"id={ids[0]}\nProceed?\nThe report will be public.\n"
                     "Release now?（推奨: Wait）\n  - Wait: Keep it private"}]},
                {"type": "tool_result", "tool_use_id": "failed", "is_error": True, "content": ids[4]},
                {"type": "tool_result", "tool_use_id": "summary", "content":
                    f"id={ids[5]}  {reports[5]['text'][:160]}…\nid={ids[6]} Proceed? [質問 1 件: Publication]"},
                {"type": "tool_result", "tool_use_id": "unrelated", "content": f"Recorded id={ids[7]}"}]}}]
        transcript = self.projects / "-w-lead/s.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
        orca = self.root / "orca"
        orca.write_text(f"#!{sys.executable}\nimport json, sys\n"
                        "result = {'worktrees': [{'path': '/w/lead', 'worktreeId': 'lead', 'agents': []}]} "
                        "if sys.argv[1:3] == ['worktree', 'ps'] else {'truncated': False, 'terminals': []}\n"
                        "print(json.dumps({'result': result}))\n")
        orca.chmod(0o755)
        shown = subprocess.run([sys.executable, str(SCRIPT), "lead-state", "--lead-worktree", "/w/lead",
                                "--orca", str(orca), "--claude-projects", str(self.projects),
                                "--handoffs-dir", str(self.handoffs)], text=True, capture_output=True,
                               env={**os.environ, "TRIAGE_INBOX": str(self.inbox),
                                    "TRIAGE_ASK_ANSWERS": str(self.root / "ask-answers.jsonl")})
        self.assertEqual(shown.returncode, 0, shown.stderr)
        queued = json.loads(shown.stdout)["queued_input"]
        self.assertEqual([item.get("handled_at") for item in queued],
                         ["2026-11-14T09:02:00+09:00", "2026-11-14T09:03:00+09:00", *([None] * 8)])
        self.body.write_text("handoff")
        sent = self.run_tool("--since", str(self.inbox.stat().st_size), "--lead-worktree", "/w/lead",
                             env={"TRIAGE_INBOX": str(self.inbox)})
        self.assertEqual(sent.returncode, 0, sent.stderr)
        body = json.loads(self.sent.read_text())[-1]
        self.assertNotIn(notification([ids[0]]), body)
        self.assertNotIn(notification([ids[1]]), body)
        self.assertIn(notification([ids[2]]), body)
        self.assertIn("User instruction", body)
        self.assertIn("未配信の指示（2026-11-14T09:01:00+09:00", body)

    def test_lead_state_and_the_handoff_name_open_asks_the_lead_spoke_past_without_its_transcripts_naming_them(
            self) -> None:
        # 2026-11-18 12:56: three asks reached the inbox while the lead's AskUserQuestion was open, and the lead
        # said nothing new had come.
        read, unread, queued, answered, later = (f"{digit * 8}-0000-0000-0000-000000000000" for digit in "12345")
        self.inbox.write_text("".join(json.dumps({"id": ident, "kind": "ask", "ts": f"2026-11-18T12:3{minute}:00+09:00",
                                                  "worktree": "lane", "repo": "app", "text": f"質問 {ident[:8]} です"})
                                      + "\n" for minute, ident in enumerate((read, unread, queued, answered)))
                              + json.dumps({"id": later, "kind": "ask", "ts": "2026-11-18T13:10:00+09:00",
                                            "worktree": "lane", "text": "後の質問"}) + "\n")
        (self.root / "ask-answers.jsonl").write_text(json.dumps(
            {"id": answered, "ts": "2026-11-18T03:40:00Z", "how": "send", "note": "答えた"}) + "\n")
        lead = self.projects / "-w-lead"
        lead.mkdir(parents=True)
        (lead / "old.jsonl").write_text(json.dumps({"type": "user", "timestamp": "2026-11-18T03:31:00Z", "message": {
            "content": [{"type": "tool_result", "tool_use_id": "r", "content": f"id={read[:8]} 質問"}]}}) + "\n")
        os.utime(lead / "old.jsonl", (1, 1))
        (lead / "now.jsonl").write_text("".join(json.dumps(entry) + "\n" for entry in [
            {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-11-18T03:41:00Z",
             "content": f"<task-notification>ask app/lane id={queued}</task-notification>"},
            {"type": "assistant", "timestamp": "2026-11-18T03:56:00Z",
             "message": {"content": [{"type": "text", "text": "新しく届いた連絡はありません。"}]}}]))
        orca = self.root / "orca"
        orca.write_text(f"#!{sys.executable}\nimport json, sys\n"
                        "result = {'worktrees': [{'path': '/w/lead', 'worktreeId': 'lead', 'agents': []}]} "
                        "if sys.argv[1:3] == ['worktree', 'ps'] else {'truncated': False, 'terminals': []}\n"
                        "print(json.dumps({'result': result}))\n")
        orca.chmod(0o755)
        env = {"TRIAGE_INBOX": str(self.inbox), "TRIAGE_ASK_ANSWERS": str(self.root / "ask-answers.jsonl")}

        shown = subprocess.run([sys.executable, str(SCRIPT), "lead-state", "--lead-worktree", "/w/lead",
                                "--orca", str(orca), "--claude-projects", str(self.projects),
                                "--handoffs-dir", str(self.handoffs)], text=True, capture_output=True,
                               env={**os.environ, **env})
        sent = self.run_tool("--since", str(self.inbox.stat().st_size), "--lead-worktree", "/w/lead", env=env)

        self.assertEqual(shown.returncode, 0, shown.stderr)
        state = json.loads(shown.stdout)
        expected = [(unread, "app/lane", f"質問 {unread[:8]} です"), (queued, "app/lane", f"質問 {queued[:8]} です")]
        if not state["watch"]["active"]:
            expected.append((later, "lane", "後の質問"))
        self.assertEqual([(item["id"], item["source"], item["text"]) for item in state["unseen_asks"]], expected)
        self.assertEqual(sent.returncode, 0, sent.stderr)
        body = json.loads(self.sent.read_text())[-1]
        self.assertIn(f"- {unread[:8]} 2026-11-18T12:31:00+09:00 app/lane 質問 {unread[:8]} です\n"
                      f"- {queued[:8]} 2026-11-18T12:32:00+09:00 app/lane 質問 {queued[:8]} です", body)

    def test_refuses_while_another_tab_of_this_workspace_reported_after_the_scan(self) -> None:
        # 11/10 09:08: the 07:00 tab handed off 4 asks as open after the 02:00 tab of the same workspace
        # handed off (09:05) and corrected them as answered (09:06).
        seen = json.dumps({"id": "s1", "ts": "2026-11-10T09:00:00+09:00", "kind": "info", "worktree": "a",
                           "text": "前"}) + "\n"
        mine = {"id": "m1", "kind": "info", "host": "mac-a", "worktree": "triage", "handle": "term_me",
                "text": "この回の経過"}
        other = {"id": "o1", "ts": "2026-11-10T09:06:46+09:00", "kind": "info", "host": "mac-a",
                 "worktree": "triage", "handle": "term_02", "text": "02:00 の定時のタブから、09:05 の引き継ぎの訂正です"}
        self.inbox.write_text(seen + json.dumps(mine, ensure_ascii=False) + "\n")
        self.assertEqual(self.run_tool("--since", str(len(seen.encode()))).returncode, 0)
        self.sent.unlink()

        with self.inbox.open("a") as stream:
            stream.write(json.dumps(other, ensure_ascii=False) + "\n")
        result = self.run_tool("--since", str(len(seen.encode())))

        self.assertEqual(result.returncode, 1)
        self.assertIn("id=o1", result.stderr)
        self.assertIn("09:05 の引き継ぎの訂正", result.stderr)
        self.assertFalse(self.sent.exists())
        self.assertEqual(self.run_tool("--since", str(len(seen.encode())), "--force").returncode, 0)
        self.assertTrue(self.sent.exists())

    def test_refuses_while_an_ask_the_body_names_was_answered_after_the_scan(self) -> None:
        ask = {"id": "f439c015-aaaa-bbbb-cccc-000000000001", "ts": "2026-11-09T18:00:00+09:00", "kind": "ask",
               "worktree": "lane", "text": "投稿してよいですか"}
        older = {"id": "87fc0252-aaaa-bbbb-cccc-000000000002", "ts": "2026-11-09T18:10:00+09:00", "kind": "ask",
                 "worktree": "lane2", "text": "merge してよいですか"}
        scanned = {"id": "s1", "ts": "2026-11-10T09:00:00+09:00", "kind": "info", "worktree": "a", "text": "走査の前"}
        seen = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in (ask, older, scanned))
        self.inbox.write_text(seen)
        (self.root / "ask-answers.jsonl").write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in [
            {"id": older["id"], "ts": "2026-11-09T18:20:00+09:00", "how": "send", "note": "merge する"}]))
        self.body.write_text("未回答: ask f439c015（投稿）と ask 87fc0252（merge）\n")
        self.assertEqual(self.run_tool("--since", str(len(seen.encode()))).returncode, 0)
        self.sent.unlink()

        with (self.root / "ask-answers.jsonl").open("a") as stream:
            stream.write(json.dumps({"id": ask["id"], "ts": "2026-11-10T09:02:00+09:00", "how": "send",
                                     "note": "三浦さんの答え: 投稿しない"}, ensure_ascii=False) + "\n")
        result = self.run_tool("--since", str(len(seen.encode())))

        self.assertEqual(result.returncode, 1)
        self.assertIn(ask["id"], result.stderr)
        self.assertIn("投稿しない", result.stderr)
        self.assertNotIn(older["id"], result.stderr)
        self.assertFalse(self.sent.exists())

    def test_seen_takes_reflected_reports_and_answers_off_the_reasons_one_by_one(self) -> None:
        # 11/11 10:09: three reports and an answer the body already held kept it from being sent, and --force
        # skipped every check.
        ask = {"id": "f439c015-aaaa-bbbb-cccc-000000000001", "ts": "2026-11-10T08:00:00+09:00", "kind": "ask",
               "worktree": "lane", "text": "投稿してよいですか"}
        scanned = {"id": "s1", "ts": "2026-11-10T09:00:00+09:00", "kind": "info", "worktree": "a", "text": "走査の前"}
        other = {"id": "o1", "ts": "2026-11-10T09:06:46+09:00", "kind": "info", "host": "mac-a",
                 "worktree": "triage", "handle": "term_02", "text": "02:00 の定時のタブからの訂正"}
        seen = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in (ask, scanned))
        self.inbox.write_text(seen + json.dumps(other, ensure_ascii=False) + "\n")
        (self.root / "ask-answers.jsonl").write_text(json.dumps(
            {"id": ask["id"], "ts": "2026-11-10T09:02:00+09:00", "how": "send", "note": "投稿しない"},
            ensure_ascii=False) + "\n")
        self.body.write_text("ask f439c015 は投稿しないと答えがあった。02:00 のタブの訂正も反映した\n")
        since = str(len(seen.encode()))

        one = self.run_tool("--since", since, "--seen", "o1")
        both = self.run_tool("--since", since, "--seen", "o1", "--seen", "f439c015")

        self.assertEqual(one.returncode, 1)
        self.assertNotIn("id=o1", one.stderr)
        self.assertIn(f"answered {ask['id']}", one.stderr)
        self.assertEqual(both.returncode, 0, both.stderr)
        self.assertTrue(self.sent.exists())

    def test_worker_answer_can_be_seen_by_its_report_or_covered_by_this_runs_send(self) -> None:
        ask_id = "886522fe-1111-4444-8000-111111111111"
        report_id = "2bc8ae16-2222-4444-8000-222222222222"
        ask = {"id": ask_id, "kind": "ask", "ts": "2026-11-11T00:00:00Z", "worktree": "worker"}
        seen = json.dumps(ask) + "\n"
        self.inbox.write_text(seen)
        self.body.write_text(f"質問 {ask_id[:8]} に回答があります")
        answers = self.root / "ask-answers.jsonl"
        lane_answer = {"id": ask_id, "ts": "2026-11-11T00:01:00Z", "how": "triage-notify --answered",
                       "note": f"担当のタブで回答（報告 {report_id}）"}
        answers.write_text(json.dumps(lane_answer, ensure_ascii=False) + "\n")
        args = ("--since", str(len(seen.encode())))
        self.assertEqual(self.run_tool(*args).returncode, 1)
        by_report = self.run_tool(*args, "--seen", report_id[:8])
        self.assertEqual(by_report.returncode, 0, by_report.stderr)

        with answers.open("a") as stream:
            stream.write(json.dumps({"id": ask_id, "ts": "2026-11-11T00:02:00Z", "how": "send",
                                     "sender": {"worktree": "/w/triage", "session": "same-run"}}) + "\n")
        by_send = self.run_tool(*args, env={"CODEX_THREAD_ID": "same-run"})
        self.assertEqual(by_send.returncode, 0, by_send.stderr)

    def test_a_skipped_later_run_warns_but_a_started_run_owns_the_handoff(self) -> None:
        self.inbox.write_text("")
        orca = self.root / "orca"
        hour, ten = 3_600_000, int(datetime(2026, 11, 12, 10, 0).timestamp() * 1000)
        runs: list[dict] = [{"status": "dispatched", "scheduledFor": ten + hour, "startedAt": ten + hour + 480_000,
                 "terminalPaneKey": "pane-11"},
                {"status": "dispatched", "scheduledFor": ten, "startedAt": ten + 422_000, "terminalPaneKey": "pane-10"}]
        runs = [{**run, "trigger": "scheduled", "workspaceId": "repo1::/w/triage"} for run in runs]
        history = self.root / "runs.json"
        history.write_text(json.dumps(runs))
        orca.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            "automations = [{'id': 'a1', 'prompt': '/orca-session-triage hourly', 'workspaceId': 'repo1::/w/triage'}]\n"
            f"runs = json.loads(Path({str(history)!r}).read_text())\n"
            "result = {'automations': automations} if sys.argv[1:3] == ['automations', 'list'] else {'runs': runs}\n"
            "print(json.dumps({'result': result}))\n")
        orca.chmod(0o755)
        env = {"ORCA_CLI_COMMAND": str(orca), "ORCA_PANE_KEY": "pane-10"}

        refused = self.run_tool("--since", "0", env=env)
        self.assertFalse(self.sent.exists())
        forced = self.run_tool("--since", "0", "--force", env=env)

        self.assertEqual(refused.returncode, 1)
        self.assertIn("11/12 11:00 の定時の回が始まった（dispatched、11/12 11:08 開始、pane pane-11）", refused.stderr)
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertTrue(self.sent.exists())

        self.sent.unlink()
        runs[0] = {**runs[0], "status": "skipped_precheck", "terminalPaneKey": None,
                   "precheckResult": {"stdout": "skip: a scheduled turn in /w/triage is working"}}
        history.write_text(json.dumps(runs))
        warned = self.run_tool("--since", "0", env=env)
        self.assertEqual(warned.returncode, 0, warned.stderr)
        self.assertIn("注意:", warned.stderr)
        self.assertIn("skipped_precheck", warned.stderr)
        self.assertTrue(self.sent.exists())

    def test_search_prints_the_matching_lines_and_keys_of_each_saved_handoff_since_a_time(self) -> None:
        # 11/11 20:14: grep of the saved JSON hit ugrep's limits, and a script read the body under the wrong key.
        self.handoffs.mkdir()
        for name, sent_at, text, keys in (
                ("20261111T060000.000000Z", "2026-11-11T06:00:00+00:00", "muse を消す\n別の行", ["remove:muse"]),
                ("20261111T110000.000000Z", "2026-11-11T11:00:00+00:00", "持ち越し: muse の PR\n関係ない行",
                 ["spawn:plinth::x", "merge:other"]),
                ("20261111T120000.000000Z", "2026-11-11T12:00:00+00:00", "当たらない本文", [])):
            (self.handoffs / f"{name}.json").write_text(json.dumps(
                {"text": text, "kind": "ask", "decisions": keys, "sent_at": sent_at, "next_offset": 0},
                ensure_ascii=False))

        result = subprocess.run([sys.executable, str(SCRIPT), "search", "MUSE", "plinth", "--since",
                                 "2026-11-11T10:00:00+00:00", "--handoffs-dir", str(self.handoffs)],
                                capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            f"2026-11-11T11:00:00+00:00 ask {self.handoffs / '20261111T110000.000000Z.json'}",
            "  持ち越し: muse の PR", "  決定キー: spawn:plinth::x"])

    def test_send_signs_the_end_with_the_session_name_and_start_time_in_place_of_the_body_signature(self) -> None:
        self.inbox.write_text("")
        (self.root / "sessions").mkdir()
        started = datetime(2026, 10, 28, 18, 0, tzinfo=timezone.utc)
        (self.root / "sessions/86520.json").write_text(json.dumps({
            "name": "triage-hourly-0f", "startedAt": int(started.timestamp() * 1000)}))
        self.body.write_text("引き継ぎ本文\n\ntriage-hourly（03:00 の定時）\n")

        result = self.run_tool("--since", "0", env={"TZ": "Asia/Tokyo"})

        self.assertEqual(result.returncode, 0, result.stderr)
        body = json.loads(self.given.read_text())["text"]
        self.assertTrue(body.endswith("\n\ntriage-hourly-0f（03:00 の定時）"), body)
        self.assertNotIn("triage-hourly（", json.loads(self.sent.read_text())[-1])

    def test_without_the_session_record_the_body_goes_as_written(self) -> None:
        self.inbox.write_text("")
        self.body.write_text("引き継ぎ本文\n\ntriage-hourly（03:00 の定時）\n")

        result = self.run_tool("--since", "0")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("triage-hourly（03:00 の定時）\n\n——", json.loads(self.sent.read_text())[-1])
        self.assertIn("without the run's signature", result.stderr)

    def test_the_facts_the_tool_adds_go_as_an_appendix_outside_the_ask_checks(self) -> None:
        seen = json.dumps({"id": "s1", "kind": "info", "worktree": "a", "text": "前"}) + "\n"
        late = {"id": "l1", "ts": "t1", "kind": "ask", "worktree": "b", "text": "通知先と担当変更先の数値 ID 1808046"}
        self.inbox.write_text(seen + json.dumps(late, ensure_ascii=False) + "\n")

        result = self.run_tool("--since", str(len(seen.encode())), "--seen", "l1")

        self.assertEqual(result.returncode, 0, result.stderr)
        given = json.loads(self.given.read_text())
        self.assertNotIn("1808046", given["text"])
        self.assertTrue(given["appendix"].startswith("—— 送る直前に道具が足した事実 ——"), given["appendix"])
        self.assertIn("1808046", given["appendix"])

    def test_a_refused_check_sends_nothing_and_counts_no_handoff(self) -> None:
        self.inbox.write_text("")
        self.refusal.write_text("triage-notify: 宛先が決まりません（送っていません）")

        result = self.run_tool("--since", "0", "--decision", "merge:Eotel/skills#80")

        self.assertEqual(result.returncode, 1)
        self.assertIn("宛先が決まりません", result.stderr)
        self.assertFalse(self.sent.exists())
        self.assertEqual(list(lead_decisions.handed_off(self.handed_off)), [])

    def test_records_each_key_it_hands_off_for_tools_that_must_wait_for_the_answer(self) -> None:
        self.inbox.write_text("")

        result = self.run_tool("--since", "0", "--decision", "asana:complete:example/app#12",
                               "--decision", "merge:Eotel/skills#80")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item.decision for item in lead_decisions.handed_off(self.handed_off)],
                         ["asana:complete:example/app#12", "merge:Eotel/skills#80"])


    def test_keeps_each_handoff_it_sent_and_last_prints_the_newest(self) -> None:
        self.inbox.write_text("")
        self.assertEqual(self.last().returncode, 1)

        self.assertEqual(self.run_tool("--since", "0", "--decision", "merge:Eotel/skills#80").returncode, 0)
        first = json.loads(self.sent.read_text())[-1]
        self.body.write_text("定時の引き継ぎ: B を merge してよいか\n")
        result = self.run_tool("--since", "0", "--decision", "merge:Eotel/orca-board#12+#14",
                               "--decision", "remove:mac::/w/b", "--kind", "info")
        self.assertEqual(result.returncode, 0, result.stderr)
        second = json.loads(self.sent.read_text())[-1]

        saved = sorted(json.loads(path.read_text(encoding="utf-8"))["text"] for path in self.handoffs.glob("*.json"))
        self.assertEqual(saved, sorted([first, second]))
        shown = self.last()
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn(second, shown.stdout)
        self.assertNotIn("A を消してよいか", shown.stdout)
        self.assertIn("merge:Eotel/orca-board#12+#14", shown.stdout)
        self.assertIn("remove:mac::/w/b", shown.stdout)
        self.assertIn("info", shown.stdout)

    def test_next_offset_passes_the_run_s_own_handoff(self) -> None:
        self.inbox.write_text(json.dumps({"id": "s1", "kind": "info", "worktree": "a", "text": "前"}) + "\n")
        self.notify_appending()

        result = self.run_tool("--since", "0")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.inbox.read_text().splitlines()[-1].count('"own"'), 1)
        self.assertEqual(result.stdout.strip(), f"NEXT_OFFSET={self.inbox.stat().st_size}")

    def test_next_offset_stays_before_a_report_that_arrived_while_sending(self) -> None:
        seen = json.dumps({"id": "s1", "kind": "info", "worktree": "a", "text": "前"}) + "\n"
        self.inbox.write_text(seen)
        self.notify_appending({"id": "l1", "host": "mac-a", "kind": "ask", "worktree": "lane", "text": "送信中の質問"})

        result = self.run_tool("--since", "0")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"NEXT_OFFSET={len(seen.encode())}")

    def stopped_watch(self, home: Path, stopped_for: timedelta) -> None:
        state = home / ".cache/orca-session-triage/lead-watch.offset.watch.json"
        state.parent.mkdir(parents=True)
        exited = datetime.now(timezone.utc) - stopped_for
        state.write_text(json.dumps({"reminded": [], "announced": [], "last_exit_at": exited.isoformat()}))

    def test_a_watch_stopped_for_over_30_minutes_leads_the_handoff_with_the_restart_command(self) -> None:
        ask = json.dumps({"id": "aaaaaaaa-1111", "kind": "ask", "worktree": "lane", "text": "進めますか？"}) + "\n"
        self.inbox.write_text(ask)
        for stopped_for, alerted in ((timedelta(hours=3), True), (timedelta(minutes=10), False)):
            with self.subTest(stopped_for=stopped_for):
                home = self.root / f"home-{int(stopped_for.total_seconds())}"
                self.stopped_watch(home, stopped_for)
                result = self.run_tool("--since", str(len(ask.encode())), env={"HOME": str(home)})
                self.assertEqual(result.returncode, 0, result.stderr)
                sent = json.loads(self.sent.read_text())[-1]
                if alerted:
                    first = sent.splitlines()[0]
                    self.assertTrue(first.startswith("要対応: 指揮の inbox watch が 3.0 時間停止"), first)
                    self.assertIn("未回答の ask 1 件", first)
                    self.assertIn("inbox_read.py watch --exit-on-event", first)
                else:
                    self.assertNotIn("要対応", sent)

    def test_the_lead_summary_leads_with_a_watch_stopped_for_over_30_minutes(self) -> None:
        handoff = importlib.import_module("handoff")
        now = datetime.now(timezone.utc)
        for stopped_for, alerted in ((timedelta(hours=2), True), (timedelta(minutes=10), False)):
            with self.subTest(stopped_for=stopped_for):
                details: dict[str, object] = {"watch": {"active": False, "last_exit_at": (now - stopped_for).isoformat()},
                           "pending_questions": [], "answered": [],
                           "unseen_asks": [{"id": "aaaaaaaa", "ts": None, "source": "repo/lane", "text": "進めますか？"}]}
                first = handoff.lead_summary(details).splitlines()[0]
                if alerted:
                    self.assertTrue(first.startswith("要対応: 指揮の inbox watch が 2.0 時間停止"), first)
                    self.assertIn("未読の ask 1 件", first)
                else:
                    self.assertTrue(first.startswith("inbox watch: 停止中"), first)


    def test_send_refuses_when_stopped_lead_spoke_after_scan_until_seen(self) -> None:
        self.inbox.write_text("")
        reads = self.root / "reads" / "20261221T010000Z-run"
        reads.mkdir(parents=True)
        (reads / "inbox.json").write_text(json.dumps({"pane": "tab:leaf", "inbox": str(self.inbox.resolve()), "next_offset": 0}))
        (reads / "lead-state.json").write_text(json.dumps({
            "worktree": "/w/triage-lead",
            "api_error": "Login expired",
            "final": {"at": "2026-12-20T12:00:00+09:00", "text": "前の発言"},
            "pending_questions": [],
            "queued_input": [],
        }, ensure_ascii=False))
        lead = self.projects / "-w-triage-lead" / "s.jsonl"
        lead.parent.mkdir(parents=True)
        lead.write_text(json.dumps({
            "type": "assistant",
            "timestamp": "2026-12-20T04:08:00Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "再開して作業を続けます"}]},
        }, ensure_ascii=False) + "\n")
        start = int(datetime.fromisoformat("2026-12-20T13:08:00+09:00").timestamp() * 1000)
        orca = self.root / "orca"
        records = {"worktrees": [{"path": "/w/triage-lead", "worktreeId": "lead",
                                  "agents": [{"agentType": "claude", "state": "done", "stateStartedAt": start}]}],
                   "truncated": False, "terminals": [], "automations": []}
        orca.write_text(f"#!{sys.executable}\nimport json\nprint(json.dumps({records!r}))\n")
        orca.chmod(0o755)
        common = ("--reads-dir", str(self.root / "reads"), "--lead-worktree", "/w/triage-lead", "--orca", str(orca))
        env = {"ORCA_PANE_KEY": "tab:leaf"}

        refused = self.run_tool(*common, env=env)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("走査の後に指揮が発言しました", refused.stderr)
        self.assertIn("api_error=Login expired", refused.stderr)
        self.assertIn("13:08「再開して作業を続けます」", refused.stderr)
        self.assertIn("指揮の claude が done に移行", refused.stderr)
        self.assertIn("--seen lead-resumed:2026-12-20T13:08:00+09:00", refused.stderr)
        self.assertFalse(self.sent.exists())

        seen = ("--seen", "lead-resumed:2026-12-20T13:08:00+09:00")

        def speak(minute: int, **fields: object) -> None:
            with lead.open("a") as transcript:
                transcript.write(json.dumps({
                    "type": "assistant", "timestamp": f"2026-12-20T04:{minute}:00Z", **fields,
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "次の発言"}]}}) + "\n")

        speak(12)
        accepted = self.run_tool(*common, *seen, env=env)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertTrue(self.sent.exists())
        speak(15, isApiErrorMessage=True, error="server_error")
        stopped_again = self.run_tool(*common, *seen, env=env)
        self.assertEqual(stopped_again.returncode, 1)
        self.assertIn("走査の後に指揮が発言しました", stopped_again.stderr)

        (reads / "lead-state.json").write_text(json.dumps({
            "worktree": "/w/triage-lead", "api_error": None, "pending_questions": [],
            "final": {"at": "2026-12-20T12:00:00+09:00", "text": "前の発言"},
            "queued_input": [{"enqueued_at": "2026-12-20T12:01:00+09:00", "text": "指示"}]}, ensure_ascii=False))
        queued_only = self.run_tool(*common, env=env)
        self.assertEqual(queued_only.returncode, 0, queued_only.stderr)

    def test_an_unanswered_question_replaced_by_another_is_a_new_reason_to_stop(self) -> None:
        handoff = importlib.import_module("handoff")

        def token(question: str, call: str = "call") -> str:
            state = {"api_error": None, "pending_questions": [{"id": call, "questions": [{"question": question}]}]}
            return handoff.lead_resumed_token("2026-12-20T13:08:00+09:00", state)

        self.assertNotEqual(token("配備しますか？"), token("公開しますか？"))
        self.assertEqual(token("配備しますか？"), token("配備しますか？"))
        shared = "前提の説明です。" * 40
        self.assertNotEqual(token(f"{shared}東京に配備しますか？"), token(f"{shared}大阪に配備しますか？"))
        self.assertNotEqual(token("配備しますか？"), token("配備しますか？", call="another"))

    def test_send_matches_explicit_since_scan_and_detects_screen_only_recovery(self) -> None:
        first = json.dumps({"id": "m1", "ts": "2026-12-20T12:00:00+09:00", "kind": "info", "text": "one"}) + "\n"
        second = json.dumps({"id": "m2", "ts": "2026-12-20T12:10:00+09:00", "kind": "info", "text": "two"}) + "\n"
        self.inbox.write_text(first + second)
        first_offset = len(first.encode())
        first_read = self.root / "reads" / "20261221T010000Z-first"
        second_read = self.root / "reads" / "20261221T010500Z-second"
        first_read.mkdir(parents=True)
        second_read.mkdir(parents=True)
        (first_read / "inbox.json").write_text(json.dumps({
            "pane": "tab:leaf", "inbox": str(self.inbox.resolve()), "next_offset": first_offset,
        }))
        (first_read / "lead-state.json").write_text(json.dumps({
            "worktree": "/w/triage-lead",
            "api_error": "Login expired",
            "final": {"at": "2026-12-20T12:00:00+09:00", "text": "前の発言"},
            "pending_questions": [],
            "queued_input": [],
        }, ensure_ascii=False))
        (second_read / "inbox.json").write_text(json.dumps({
            "pane": "tab:leaf", "inbox": str(self.inbox.resolve()), "next_offset": first_offset,
        }))
        (second_read / "lead-state.json").write_text(json.dumps({
            "worktree": "/w/triage-lead",
            "api_error": None,
            "final": {"at": "2026-12-20T13:08:00+09:00", "text": "後の発言"},
            "pending_questions": [],
            "queued_input": [],
        }, ensure_ascii=False))
        lead = self.projects / "-w-triage-lead" / "s.jsonl"
        lead.parent.mkdir(parents=True)
        error_text = "API Error: Your computer went to sleep mid-response. The response above may be incomplete."
        lead.write_text("\n".join([
            json.dumps({"type": "assistant", "timestamp": "2026-12-20T03:00:00Z",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "前の発言"}]}}, ensure_ascii=False),
            json.dumps({"type": "assistant", "timestamp": "2026-12-20T03:01:00Z", "isApiErrorMessage": True,
                        "error": "server_error",
                        "message": {"role": "assistant", "model": "<synthetic>",
                                    "content": [{"type": "text", "text": error_text}]}}, ensure_ascii=False),
        ]) + "\n")
        screen_tail = [
            error_text,
            "⏺ 別アカウントで再開しました",
            "✽ Transmuting… (1m 02s · ↓ 1.2k tokens · thinking with high effort)",
        ]
        orca = self.root / "orca"
        orca.write_text(
            f"#!{sys.executable}\nimport json, sys\nargs = sys.argv[1:]\n"
            "if args[:2] == ['worktree', 'ps']:\n"
            "    print(json.dumps({'worktrees': [{'path': '/w/triage-lead', 'worktreeId': 'lead', "
            "'agents': [{'agentType': 'claude', 'state': 'working'}]}]}))\n"
            "elif args[:2] == ['terminal', 'list']:\n"
            "    print(json.dumps({'truncated': False, 'terminals': [{'worktreeId': 'lead', 'handle': 'term_lead', "
            "'connected': True, 'agentIdentity': 'claude'}]}))\n"
            "elif args[:2] == ['terminal', 'read']:\n"
            f"    print(json.dumps({{'terminal': {{'source': 'screen', 'tail': {screen_tail!r}}}}}))\n"
            "else:\n"
            "    print(json.dumps({'automations': []}))\n"
        )
        orca.chmod(0o755)
        common = ("--read-dir", str(first_read), "--reads-dir", str(self.root / "reads"),
                  "--lead-worktree", "/w/triage-lead", "--orca", str(orca))
        env = {"ORCA_PANE_KEY": "tab:leaf"}

        refused = self.run_tool(*common, env=env)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("走査の後に指揮が発言しました", refused.stderr)
        self.assertIn("別アカウントで再開しました", refused.stderr)
        self.assertFalse(self.sent.exists())
        seen_line = next(line for line in refused.stderr.splitlines() if line.startswith("--seen lead-resumed:screen:"))
        token = seen_line.removeprefix("--seen ")

        accepted = self.run_tool(*common, "--seen", token, env=env)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertTrue(self.sent.exists())

    def test_send_delivers_undelivered_backlog_comment_to_live_lane_and_marks_body(self) -> None:
        self.inbox.write_text("")
        line = ("返信 PROJ-123 件名 | 2026/12/21 09:30 山田太郎 "
                "comment-987654「確認お願いします」 | 10分 | fix-proj-123 | 担当へ未送達")
        self.body.write_text(f"定時の引き継ぎ\n{line}\n", encoding="utf-8")
        send_log = self.root / "send-calls.jsonl"
        fake_send = self.root / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        orca = self.root / "orca"
        orca.write_text(
            f"#!{sys.executable}\nimport json, sys\nargs = sys.argv[1:]\n"
            "if args[:2] == ['worktree', 'ps']:\n"
            "    print(json.dumps({'worktrees': [{'path': '/w/app/fix-proj-123', 'worktreeId': 'wt-123', "
            "'displayName': 'fix-proj-123', 'agents': [{'agentType': 'claude', 'state': 'done'}]}]}))\n"
            "elif args[:2] == ['terminal', 'list']:\n"
            "    print(json.dumps({'truncated': False, 'terminals': [{'worktreeId': 'wt-123', 'handle': 'term_123', "
            "'connected': True, 'agentIdentity': 'claude'}]}))\n"
            "else:\n"
            "    print(json.dumps({'automations': []}))\n",
            encoding="utf-8",
        )
        orca.chmod(0o755)

        first = self.run_tool("--since", "0", "--orca", str(orca))
        self.assertEqual(first.returncode, 0, first.stderr)
        calls = [json.loads(row) for row in send_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)
        expected_url = "https://spindd.backlog.com/view/PROJ-123#comment-987654"
        self.assertEqual(calls[0], [
            "/w/app/fix-proj-123",
            f"PROJ-123 に社外からコメントがありました。{expected_url} を確認してください。",
        ])
        sent_body = json.loads(self.given.read_text(encoding="utf-8"))["text"]
        self.assertNotIn("担当へ未送達", sent_body)
        self.assertRegex(sent_body, r"担当へ送達（\d{2}:\d{2}）")

        second = self.run_tool("--since", "0", "--orca", str(orca))
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(send_log.read_text(encoding="utf-8").splitlines()), 1)

    def test_send_escalates_failed_or_tabless_backlog_comment_as_lead_ask(self) -> None:
        line = ("返信 PROJ-456 確認 | 2026/12/21 09:45 顧客花子 "
                "comment-112233「進捗いかがでしょうか」 | 15分 | fix-proj-456 | 担当へ未送達")
        expected_url = "https://spindd.backlog.com/view/PROJ-456#comment-112233"
        for mode, has_tab, expect_reopen in (("failed_send", True, False), ("no_tab", False, True)):
            with self.subTest(mode=mode):
                case_dir = self.root / mode
                case_dir.mkdir()
                self.inbox.write_text("")
                self.body.write_text(f"定時の引き継ぎ\n{line}\n", encoding="utf-8")
                notify_log = case_dir / "notify.jsonl"
                notify_bin = case_dir / "triage-notify"
                notify_bin.write_text(
                    f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
                    "args = sys.argv[1:]\n"
                    "if '--check-only' in args:\n"
                    "    sys.exit(0)\n"
                    f"with Path({str(notify_log)!r}).open('a', encoding='utf-8') as out:\n"
                    "    out.write(json.dumps(args, ensure_ascii=False) + '\\n')\n",
                    encoding="utf-8",
                )
                notify_bin.chmod(0o755)
                send_log = case_dir / "send.jsonl"
                send_bin = case_dir / "send"
                send_bin.write_text(
                    f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
                    f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
                    "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
                    "print('FAILED: screen unavailable')\n"
                    "sys.exit(1)\n",
                    encoding="utf-8",
                )
                send_bin.chmod(0o755)
                orca = case_dir / "orca"
                agents = [{"agentType": "claude", "state": "done"}] if has_tab else []
                terms = [{"worktreeId": "wt-456", "handle": "term_456", "connected": True,
                          "agentIdentity": "claude"}] if has_tab else []
                orca.write_text(
                    f"#!{sys.executable}\nimport json, sys\nargs = sys.argv[1:]\n"
                    "if args[:2] == ['worktree', 'ps']:\n"
                    f"    print(json.dumps({{'worktrees': [{{'path': '/w/app/fix-proj-456', 'worktreeId': 'wt-456', "
                    f"'displayName': 'fix-proj-456', 'agents': {agents!r}}}]}}))\n"
                    "elif args[:2] == ['terminal', 'list']:\n"
                    f"    print(json.dumps({{'truncated': False, 'terminals': {terms!r}}}))\n"
                    "else:\n"
                    "    print(json.dumps({'automations': []}))\n",
                    encoding="utf-8",
                )
                orca.chmod(0o755)

                result = self.run_tool("--since", "0", "--orca", str(orca), "--notify", str(notify_bin),
                                       "--handoffs-dir", str(case_dir / "handoffs"))
                self.assertEqual(result.returncode, 0, result.stderr)
                if has_tab:
                    self.assertTrue(send_log.exists())
                else:
                    self.assertFalse(send_log.exists())
                notified = [json.loads(row) for row in notify_log.read_text(encoding="utf-8").splitlines()]
                escalations = [args for args in notified if "--appendix-file" not in args]
                self.assertEqual(len(escalations), 1, notified)
                ask_args = escalations[0]
                self.assertEqual(ask_args[:4], ["--kind", "ask", "--waits-on", "指揮"])
                ask_text = ask_args[-1]
                for token in ("PROJ-456", "2026/12/21 09:45", expected_url, "/w/app/fix-proj-456", str(send_bin)):
                    self.assertIn(token, ask_text)
                self.assertEqual("--reopen" in ask_text, expect_reopen)

    def test_send_treats_limited_exit_3_as_delivered_without_resending(self) -> None:
        self.inbox.write_text("")
        line = ("返信 PROJ-789 確認 | 2026/12/21 10:00 顧客次郎 "
                "comment-556677「確認をお願いします」 | 5分 | fix-proj-789 | 担当へ未送達")
        self.body.write_text(f"定時の引き継ぎ\n{line}\n", encoding="utf-8")
        notify_log = self.root / "limited-notify.jsonl"
        notify_bin = self.root / "limited-notify"
        notify_bin.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if '--check-only' in args:\n"
            "    sys.exit(0)\n"
            f"with Path({str(notify_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(args, ensure_ascii=False) + '\\n')\n",
            encoding="utf-8",
        )
        notify_bin.chmod(0o755)
        send_log = self.root / "limited-send.jsonl"
        send_bin = self.root / "limited-send"
        send_bin.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            "print(\"LIMITED: You've hit your weekly limit · resets 14:00; 利用上限により turn は停止中\")\n"
            "sys.exit(3)\n",
            encoding="utf-8",
        )
        send_bin.chmod(0o755)
        orca = self.root / "limited-orca"
        orca.write_text(
            f"#!{sys.executable}\nimport json, sys\nargs = sys.argv[1:]\n"
            "if args[:2] == ['worktree', 'ps']:\n"
            "    print(json.dumps({'worktrees': [{'path': '/w/app/fix-proj-789', 'worktreeId': 'wt-789', "
            "'displayName': 'fix-proj-789', 'agents': [{'agentType': 'claude', 'state': 'done'}]}]}))\n"
            "elif args[:2] == ['terminal', 'list']:\n"
            "    print(json.dumps({'truncated': False, 'terminals': [{'worktreeId': 'wt-789', 'handle': 'term_789', "
            "'connected': True, 'agentIdentity': 'claude'}]}))\n"
            "else:\n"
            "    print(json.dumps({'automations': []}))\n",
            encoding="utf-8",
        )
        orca.chmod(0o755)

        first = self.run_tool("--since", "0", "--orca", str(orca), "--notify", str(notify_bin), "--send", str(send_bin))
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(len(send_log.read_text(encoding="utf-8").splitlines()), 1)
        notified = [json.loads(row) for row in notify_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([args for args in notified if "--appendix-file" not in args], [], notified)
        self.assertRegex(notified[0][-1], r"担当へ送達（\d{2}:\d{2}・利用上限で処理停止中）")

        second = self.run_tool("--since", "0", "--orca", str(orca), "--notify", str(notify_bin), "--send", str(send_bin))
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(send_log.read_text(encoding="utf-8").splitlines()), 1)
        notified_after = [json.loads(row) for row in notify_log.read_text(encoding="utf-8").splitlines()]
        self.assertRegex(notified_after[-1][-1], r"担当へ送達（\d{2}:\d{2}・利用上限で処理停止中）")

    def test_backlog_comment_ignores_foreign_issue_url_in_comment_body(self) -> None:
        self.inbox.write_text("")
        line = ("返信 PROJ-123 件名 | 2026/12/21 09:30 山田太郎 "
                "comment-987654「関連 https://spindd.backlog.com/view/PROJ-456#comment-111 を確認」"
                " | 10分 | fix-proj-123 | 担当へ未送達")
        self.body.write_text(f"定時の引き継ぎ\n{line}\n", encoding="utf-8")
        send_log = self.root / "foreign-url-send.jsonl"
        fake_send = self.root / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        orca = self.root / "foreign-url-orca"
        orca.write_text(
            f"#!{sys.executable}\nimport json, sys\nargs = sys.argv[1:]\n"
            "if args[:2] == ['worktree', 'ps']:\n"
            "    print(json.dumps({'worktrees': [{'path': '/w/app/fix-proj-123', 'worktreeId': 'wt-123', "
            "'displayName': 'fix-proj-123', 'agents': [{'agentType': 'claude', 'state': 'done'}]}]}))\n"
            "elif args[:2] == ['terminal', 'list']:\n"
            "    print(json.dumps({'truncated': False, 'terminals': [{'worktreeId': 'wt-123', 'handle': 'term_123', "
            "'connected': True, 'agentIdentity': 'claude'}]}))\n"
            "else:\n"
            "    print(json.dumps({'automations': []}))\n",
            encoding="utf-8",
        )
        orca.chmod(0o755)

        result = self.run_tool("--since", "0", "--orca", str(orca))
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(row) for row in send_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1],
                         "PROJ-123 に社外からコメントがありました。"
                         "https://spindd.backlog.com/view/PROJ-123#comment-987654 を確認してください。")

    def test_backlog_delivery_resolves_remote_tab_and_scopes_dedup_by_destination_and_handle(self) -> None:
        self.inbox.write_text("")
        send_log = self.root / "remote-dedup-send.jsonl"
        fake_send = self.root / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        orca = self.root / "remote-dedup-orca"
        orca.write_text(
            f"#!{sys.executable}\nimport json, sys\nargs = sys.argv[1:]\n"
            "env = args[args.index('--environment') + 1] if '--environment' in args else None\n"
            "if args[:2] == ['worktree', 'ps']:\n"
            "    if env == 'mac-b':\n"
            "        print(json.dumps({'worktrees': [{'path': '/remote/app/fix-123', 'worktreeId': 'wt-r1', "
            "'displayName': 'fix-123', 'agents': [{'agentType': 'claude', 'state': 'done'}]}]}))\n"
            "    else:\n"
            "        print(json.dumps({'worktrees': ["
            "{'path': '/w/repo-a/lane', 'worktreeId': 'wt-a', 'displayName': 'lane', "
            "'agents': [{'agentType': 'claude', 'state': 'done'}]},"
            "{'path': '/w/repo-b/lane', 'worktreeId': 'wt-b', 'displayName': 'lane', "
            "'agents': [{'agentType': 'claude', 'state': 'done'}]}"
            "]}))\n"
            "elif args[:2] == ['terminal', 'list']:\n"
            "    if env == 'mac-b':\n"
            "        print(json.dumps({'truncated': False, 'terminals': [{'worktreeId': 'wt-r1', 'handle': 'term_r1', "
            "'connected': True, 'agentIdentity': 'claude'}]}))\n"
            "    else:\n"
            "        print(json.dumps({'truncated': False, 'terminals': ["
            "{'worktreeId': 'wt-a', 'handle': 'term_a', 'connected': True, 'agentIdentity': 'claude'},"
            "{'worktreeId': 'wt-b', 'handle': 'term_b', 'connected': True, 'agentIdentity': 'claude'}"
            "]}))\n"
            "else:\n"
            "    print(json.dumps({'automations': []}))\n",
            encoding="utf-8",
        )
        orca.chmod(0o755)

        # 1. Remote environment-qualified owner delivers via --environment mac-b.
        self.body.write_text(
            "定時の引き継ぎ\n"
            "返信 PROJ-200 件名 | 2026/12/21 09:30 山田太郎 comment-2001「確認」 | 5分 | mac-b::fix-123 | 担当へ未送達\n",
            encoding="utf-8",
        )
        remote_res = self.run_tool("--since", "0", "--orca", str(orca))
        self.assertEqual(remote_res.returncode, 0, remote_res.stderr)
        calls = [json.loads(row) for row in send_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls, [[
            "/remote/app/fix-123",
            "PROJ-200 に社外からコメントがありました。https://spindd.backlog.com/view/PROJ-200#comment-2001 を確認してください。",
            "--environment", "mac-b",
        ]])

        # 2. Board event with handle term_a suppresses /w/repo-a/lane, NOT /w/repo-b/lane (same basename).
        self.board.write_text(json.dumps({
            "type": "send", "source": "send", "to": "term_a", "ts": "2026-12-21T09:35:00+09:00",
            "text": "PROJ-201 に社外からコメントがありました。https://spindd.backlog.com/view/PROJ-201#comment-2002 を確認してください。",
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        self.body.write_text(
            "定時の引き継ぎ\n"
            "返信 PROJ-201 件名 | 2026/12/21 09:30 山田太郎 comment-2002「確認」 | 5分 | repo-a/lane | 担当へ未送達\n"
            "返信 PROJ-201 件名 | 2026/12/21 09:30 山田太郎 comment-2002「確認」 | 5分 | repo-b/lane | 担当へ未送達\n",
            encoding="utf-8",
        )
        dedup_res = self.run_tool("--since", "0", "--orca", str(orca))
        self.assertEqual(dedup_res.returncode, 0, dedup_res.stderr)
        calls = [json.loads(row) for row in send_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(calls[1][0], "/w/repo-b/lane")

    def test_escalation_failure_still_saves_handoff_and_notifies_remaining_issues(self) -> None:
        self.inbox.write_text("")
        self.body.write_text(
            "定時の引き継ぎ\n"
            "返信 PROJ-301 一件目 | 2026/12/21 09:30 山田太郎 comment-3001「確認1」 | 5分 | lane-one | 担当へ未送達\n"
            "返信 PROJ-302 二件目 | 2026/12/21 09:31 山田太郎 comment-3002「確認2」 | 4分 | lane-two | 担当へ未送達\n",
            encoding="utf-8",
        )
        notify_log = self.root / "partial-notify.jsonl"
        notify_bin = self.root / "partial-notify"
        notify_bin.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if '--check-only' in args:\n"
            "    sys.exit(0)\n"
            "if '--appendix-file' not in args and 'PROJ-301' in args[-1]:\n"
            "    print('transient notify error', file=sys.stderr)\n"
            "    sys.exit(1)\n"
            f"with Path({str(notify_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(args, ensure_ascii=False) + '\\n')\n",
            encoding="utf-8",
        )
        notify_bin.chmod(0o755)
        orca = self.root / "partial-orca"
        orca.write_text(
            f"#!{sys.executable}\nimport json\nprint(json.dumps({{'worktrees': [], 'truncated': False, 'terminals': [], 'automations': []}}))\n",
            encoding="utf-8",
        )
        orca.chmod(0o755)

        result = self.run_tool("--since", "0", "--orca", str(orca), "--notify", str(notify_bin))
        self.assertEqual(result.returncode, 1)
        self.assertIn("NEXT_OFFSET=", result.stdout)
        self.assertTrue(list(self.handoffs.glob("*.json")))
        notified = [json.loads(row) for row in notify_log.read_text(encoding="utf-8").splitlines()]
        escalations = [args[-1] for args in notified if "--appendix-file" not in args]
        self.assertEqual(len(escalations), 1)
        self.assertIn("PROJ-302", escalations[0])
        self.assertIn("PROJ-301", result.stderr)

    def test_backlog_parser_handles_summary_comment_nested_brackets_and_reopened_tab(self) -> None:
        self.inbox.write_text("")
        self.board.write_text("\n".join([
            json.dumps({"type": "start", "to": "term_closed", "worktree": "/w/app/lane-a", "repo": "app",
                        "ts": "2026-12-21T09:00:00+09:00"}),
            json.dumps({"type": "send", "source": "send", "to": "term_closed", "ts": "2026-12-21T09:35:00+09:00",
                        "text": "PROJ-502 に社外からコメントがありました。"
                                "https://spindd.backlog.com/view/PROJ-502#comment-555555 を確認してください。"}),
        ]) + "\n", encoding="utf-8")
        self.body.write_text(
            "定時の引き継ぎ\n"
            "返信 PROJ-501 fix comment-111111 | 2026/12/21 09:30 山田太郎 "
            "comment-987654「「引用」 | lane-b」 | 10分 | lane-a | 担当へ未送達\n"
            "返信 PROJ-502 再開確認 | 2026/12/21 09:32 山田太郎 "
            "comment-555555「確認」 | 8分 | lane-a | 担当へ未送達\n",
            encoding="utf-8",
        )
        send_log = self.root / "r2-send.jsonl"
        fake_send = self.root / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        orca = self.root / "r2-orca"
        orca.write_text(
            f"#!{sys.executable}\nimport json, sys\nargs = sys.argv[1:]\n"
            "if args[:2] == ['worktree', 'ps']:\n"
            "    print(json.dumps({'worktrees': [{'path': '/w/app/lane-a', 'worktreeId': 'wt-a', "
            "'displayName': 'lane-a', 'agents': [{'agentType': 'claude', 'state': 'done'}]}]}))\n"
            "elif args[:2] == ['terminal', 'list']:\n"
            "    print(json.dumps({'truncated': False, 'terminals': [{'worktreeId': 'wt-a', 'handle': 'term_reopened', "
            "'connected': True, 'agentIdentity': 'claude'}]}))\n"
            "else:\n"
            "    print(json.dumps({'automations': []}))\n",
            encoding="utf-8",
        )
        orca.chmod(0o755)

        result = self.run_tool("--since", "0", "--orca", str(orca))
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(row) for row in send_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0], [
            "/w/app/lane-a",
            "PROJ-501 に社外からコメントがありました。https://spindd.backlog.com/view/PROJ-501#comment-987654 を確認してください。",
        ])

    def test_ambiguous_bare_owner_escalates_and_comment_id_prefix_does_not_suppress(self) -> None:
        self.inbox.write_text(json.dumps({
            "id": "ask-open-1", "ts": "2026-12-21T09:33:00+09:00", "kind": "ask", "waits_on": "指揮",
            "text": "PROJ-602 の社外コメント https://spindd.backlog.com/view/PROJ-602#comment-1234",
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        self.board.write_text(json.dumps({
            "type": "send", "source": "send", "to": "term_lane", "ts": "2026-12-21T09:34:00+09:00",
            "text": "PROJ-603 に社外からコメントがありました。"
                    "https://spindd.backlog.com/view/PROJ-603#comment-1234 を確認してください。",
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        self.body.write_text(
            "定時の引き継ぎ\n"
            "返信 PROJ-601 同名作業場 | 2026/12/21 09:30 山田太郎 comment-6001「確認」 | 5分 | lane | 担当へ未送達\n"
            "返信 PROJ-602 桁違い通知 | 2026/12/21 09:31 山田太郎 comment-123「確認」 | 4分 | no-tab | 担当へ未送達\n"
            "返信 PROJ-603 桁違い送達 | 2026/12/21 09:32 山田太郎 comment-123「確認」 | 3分 | unique-lane | 担当へ未送達\n",
            encoding="utf-8",
        )
        send_log = self.root / "ambig-send.jsonl"
        fake_send = self.root / "send"
        fake_send.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"with Path({str(send_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            "print('sent: turn_started')\n",
            encoding="utf-8",
        )
        fake_send.chmod(0o755)
        notify_log = self.root / "ambig-notify.jsonl"
        notify_bin = self.root / "ambig-notify"
        notify_bin.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if '--check-only' in args:\n"
            "    sys.exit(0)\n"
            f"with Path({str(notify_log)!r}).open('a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(args, ensure_ascii=False) + '\\n')\n",
            encoding="utf-8",
        )
        notify_bin.chmod(0o755)
        orca = self.root / "ambig-orca"
        orca.write_text(
            f"#!{sys.executable}\nimport json, sys\nargs = sys.argv[1:]\n"
            "if args[:2] == ['worktree', 'ps']:\n"
            "    print(json.dumps({'worktrees': [\n"
            "        {'path': '/w/repo-a/lane', 'worktreeId': 'wt-a', 'displayName': 'lane', 'agents': [{'agentType': 'claude', 'state': 'done'}]},\n"
            "        {'path': '/w/repo-b/lane', 'worktreeId': 'wt-b', 'displayName': 'lane', 'agents': [{'agentType': 'claude', 'state': 'done'}]},\n"
            "        {'path': '/w/repo-a/unique-lane', 'worktreeId': 'wt-u', 'displayName': 'unique-lane', 'agents': [{'agentType': 'claude', 'state': 'done'}]},\n"
            "    ]}))\n"
            "elif args[:2] == ['terminal', 'list']:\n"
            "    print(json.dumps({'truncated': False, 'terminals': [\n"
            "        {'worktreeId': 'wt-a', 'handle': 'term_a', 'connected': True, 'agentIdentity': 'claude'},\n"
            "        {'worktreeId': 'wt-b', 'handle': 'term_b', 'connected': True, 'agentIdentity': 'claude'},\n"
            "        {'worktreeId': 'wt-u', 'handle': 'term_lane', 'connected': True, 'agentIdentity': 'claude'},\n"
            "    ]}))\n"
            "else:\n"
            "    print(json.dumps({'automations': []}))\n",
            encoding="utf-8",
        )
        orca.chmod(0o755)

        result = self.run_tool("--since", "0", "--orca", str(orca), "--notify", str(notify_bin))
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(row) for row in send_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls, [[
            "/w/repo-a/unique-lane",
            "PROJ-603 に社外からコメントがありました。https://spindd.backlog.com/view/PROJ-603#comment-123 を確認してください。",
        ]])
        notified = [json.loads(row) for row in notify_log.read_text(encoding="utf-8").splitlines()]
        asks = [args[-1] for args in notified if "--appendix-file" not in args]
        self.assertEqual(len(asks), 2, asks)
        proj601 = next(text for text in asks if "PROJ-601" in text)
        self.assertIn("/w/repo-a/lane", proj601)
        self.assertIn("/w/repo-b/lane", proj601)
        self.assertIn("環境: ローカル", proj601)
        self.assertNotIn("--reopen", proj601)
        self.assertNotIn("send lane", proj601)
        self.assertNotIn("実行コマンド:", proj601)
        proj602 = next(text for text in asks if "PROJ-602" in text)
        self.assertIn("#comment-123", proj602)

        # Ambiguous owner across local + remote environments in scan.json lists each environment and omits bare command.
        read_dir = self.root / "read-ambig"
        read_dir.mkdir()
        (read_dir / "scan.json").write_text(json.dumps([
            {"path": "/local/app/lane", "displayName": "lane", "worktreeId": "wt-loc"},
            {"path": "/remote/app/lane", "displayName": "lane", "worktreeId": "wt-rem", "environment": "mac-b"},
        ], ensure_ascii=False), encoding="utf-8")
        self.body.write_text(
            "定時の引き継ぎ\n"
            "返信 PROJ-604 環境跨ぎ同名 | 2026/12/21 09:35 山田太郎 comment-6004「確認」 | 2分 | lane | 担当へ未送達\n",
            encoding="utf-8",
        )
        res_scan = self.run_tool("--since", "0", "--read-dir", str(read_dir), "--orca", str(orca), "--notify", str(notify_bin))
        self.assertEqual(res_scan.returncode, 0, res_scan.stderr)
        notified = [json.loads(row) for row in notify_log.read_text(encoding="utf-8").splitlines()]
        proj604 = next(args[-1] for args in notified if "--appendix-file" not in args and "PROJ-604" in args[-1])
        self.assertIn("環境: ローカル / 作業場: /local/app/lane", proj604)
        self.assertIn("環境: mac-b / 作業場: /remote/app/lane", proj604)
        self.assertNotIn("send lane", proj604)
        self.assertNotIn("実行コマンド:", proj604)

        # Duplicate Orca rows for the same checkout path consolidate into one destination and preserve tab info.
        dup_orca = self.root / "dup-orca"
        dup_orca.write_text(
            f"#!{sys.executable}\nimport json, sys\nargs = sys.argv[1:]\n"
            "if args[:2] == ['worktree', 'ps']:\n"
            "    print(json.dumps({'worktrees': [\n"
            "        {'path': '/w/app/dup-lane', 'worktreeId': 'wt-d1', 'displayName': 'dup-lane', 'agents': []},\n"
            "        {'path': '/w/app/dup-lane', 'worktreeId': 'wt-d2', 'displayName': 'dup-lane', "
            "'agents': [{'agentType': 'claude', 'state': 'done'}]},\n"
            "    ]}))\n"
            "elif args[:2] == ['terminal', 'list']:\n"
            "    print(json.dumps({'truncated': False, 'terminals': [\n"
            "        {'worktreeId': 'wt-d2', 'handle': 'term_dup', 'connected': True, 'agentIdentity': 'claude'},\n"
            "    ]}))\n"
            "else:\n"
            "    print(json.dumps({'automations': []}))\n",
            encoding="utf-8",
        )
        dup_orca.chmod(0o755)
        self.body.write_text(
            "定時の引き継ぎ\n"
            "返信 PROJ-605 重複登録 | 2026/12/21 09:36 山田太郎 comment-6005「確認」 | 1分 | /w/app/dup-lane | 担当へ未送達\n",
            encoding="utf-8",
        )
        res_dup = self.run_tool("--since", "0", "--orca", str(dup_orca), "--notify", str(notify_bin))
        self.assertEqual(res_dup.returncode, 0, res_dup.stderr)
        calls = [json.loads(row) for row in send_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[-1], [
            "/w/app/dup-lane",
            "PROJ-605 に社外からコメントがありました。https://spindd.backlog.com/view/PROJ-605#comment-6005 を確認してください。",
        ])


if __name__ == "__main__":
    unittest.main()
