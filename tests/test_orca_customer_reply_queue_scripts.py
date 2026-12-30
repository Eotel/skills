from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"
sys.path.insert(0, str(SCRIPTS))
import customer_reply_queue
import hourly_read
import hourly_state
import stop_check


def fake_orca(root: Path, pane: str, started: datetime, worktrees: tuple[dict[str, str], ...] = ()) -> str:
    script = root / "fake-orca"
    automations = [{"id": "a1", "prompt": "/orca-session-triage hourly", "workspaceId": "repo1::/w/triage"}]
    runs = {"a1": [{"status": "dispatched", "trigger": "scheduled", "terminalPaneKey": pane,
                    "workspaceId": "repo1::/w/triage", "startedAt": int(started.timestamp() * 1000)}]}
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"automations = {automations!r}\n"
        f"runs = {runs!r}\n"
        f"worktrees = {list(worktrees)!r}\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['automations', 'list']:\n"
        "    print(json.dumps({'result': {'automations': automations}}))\n"
        "elif args[:2] == ['worktree', 'ps']:\n"
        "    print(json.dumps({'result': {'worktrees': worktrees, 'totalCount': len(worktrees), 'truncated': False}}))\n"
        "elif args[:2] == ['environment', 'list']:\n"
        "    print(json.dumps({'result': {'environments': []}}))\n"
        "else:\n"
        "    print(json.dumps({'result': {'runs': runs.get(args[args.index('--id') + 1], [])}}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script)


def fake_worktree_orca(root: Path, worktrees: list[dict[str, str]]) -> str:
    script = root / "fake-worktree-orca"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"worktrees = {worktrees!r}\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['worktree', 'ps']:\n"
        "    print(json.dumps({'result': {'worktrees': worktrees, 'totalCount': len(worktrees), 'truncated': False}}))\n"
        "elif args[:2] == ['environment', 'list']:\n"
        "    print(json.dumps({'result': {'environments': []}}))\n"
        "else:\n"
        "    print(json.dumps({'result': {'automations': [], 'runs': []}}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script)


def reply_row(key: str, request_id: str) -> dict[str, str]:
    return {"key": key, "kind": "返信", "request": "2026/12/21 16:24（16時間）", "request_id": request_id,
            "request_at": "2026-12-21T16:24:00+09:00", "owner": "担当なし", "answer": "-"}


def run_cli(*args: str) -> tuple[int, str]:
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        code = customer_reply_queue.main(list(args))
    return code, out.getvalue() + err.getvalue()


def sample_0937_candidates(pane: str) -> dict[str, object]:
    rows = [
        {"key": "DEMO-1", "kind": "返信", "request": "2026/12/08 15:46（329時間16分）",
         "owner": "担当なし", "answer": "2026/12/10 12:33 customer-reply-exclude:backlog:DEMO-1「…"},
        {"key": "DEMO-2", "kind": "返信", "request": "2026/12/15 18:46（158時間16分）",
         "owner": "担当なし", "answer": "-"},
        {"key": "DEMO-3", "kind": "返信", "request": "2026/12/15 18:51（158時間11分）",
         "owner": "担当なし", "answer": "-"},
        {"key": "DEMO-4", "kind": "返信", "request": "2026/12/15 18:49（158時間12分）",
         "owner": "担当なし", "answer": "-"},
        {"key": "DEMO-5", "kind": "返信", "request": "2026/12/15 18:50（158時間12分）",
         "owner": "担当なし", "answer": "-"},
        {"key": "DEMO-6", "kind": "返信", "request": "2026/12/16 11:22（141時間40分）",
         "owner": "repo/lane-6", "answer": "-"},
        {"key": "DEMO-7", "kind": "返信", "request": "2026/12/21 16:24（16時間38分）",
         "owner": "担当なし", "answer": "-"},
        {"key": "DEMO-8", "kind": "返信", "request": "2026/12/17 08:58（120時間04分）",
         "owner": "担当なし", "answer": "2026/12/21 09:34 customer-reply-exclude:backlog:DEMO-8「…"},
        {"key": "DEMO-9", "kind": "返信", "request": "2026/12/17 11:17（117時間45分）",
         "owner": "担当なし", "answer": "-"},
        {"key": "DEMO-10", "kind": "担当確認", "request": "2026/12/21 17:42（15時間20分）",
         "owner": "担当なし", "answer": "-"},
        {"key": "DEMO-11", "kind": "担当なし（起票から 16 時間）",
         "request": "起票 2026/12/21 16:53（16時間）", "owner": "担当なし", "answer": "-"},
    ]
    return {"pane": pane, "keys": sorted(row["key"] for row in rows), "rows": rows}


REPORT_0937_LIST_ONLY = """## 09:37 定時の最終報告

### 顧客への未返信（この課題にどう回答するか）

**返信が要る課題（7 件）**
1. **DEMO-7**: 返信がありません。事実を確認して回答案を作ります。
2. **DEMO-6**: stage の結果が出てから返信案を作り直します。
3. **DEMO-9**: PR を出しています。
4. **DEMO-2**: PR #1043 の確認依頼です。
5. **DEMO-3**: PR #1039 の確認依頼です。
6. **DEMO-4**: PR の確認依頼です。
7. **DEMO-5**: PR の確認依頼です。

**返信不要として除外が記録済み（2 件）**
- DEMO-8
- DEMO-1

**担当確認**
- DEMO-10

**担当なし**
- DEMO-11
"""

UNREPLIED_0937_KEYS = (
    "DEMO-2", "DEMO-3", "DEMO-4", "DEMO-5",
    "DEMO-6", "DEMO-7", "DEMO-9",
)


def write_0937_exclusions(path: Path) -> None:
    decisions = [
        {"id": "d1", "decision": "customer-reply-exclude:backlog:DEMO-8",
         "answer": "除外: お礼だけの返信", "decided_at": "2026-12-21T00:34:37+00:00"},
        {"id": "d2", "decision": "customer-reply-exclude:backlog:DEMO-1",
         "answer": "除外: 資料待ち", "decided_at": "2026-12-10T03:33:36+00:00"},
    ]
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in decisions) + "\n", encoding="utf-8")


class CustomerReplyQueueRegressionTests(unittest.TestCase):
    def test_waiting_on_miura_needs_board_ask_not_report_only(self) -> None:
        presented_at = datetime.now(timezone.utc).isoformat()
        artifact = {"kind": "waiting", "reason": "判断待ち", "next_owner": "三浦さん（可否の判断）", "interim_report": "整理して返信します"}
        report_only = {"channel": "report", "presented_at": presented_at}
        _, missing = customer_reply_queue.validate_presentation(
            report_only, artifact=artifact, require_report_verification=False,
        )
        self.assertTrue(any("ask" in item for item in missing), missing)
        on_board = {"channel": "board_ask", "ref": "6f1ed65b", "presented_at": presented_at}
        _, missing = customer_reply_queue.validate_presentation(on_board, artifact=artifact)
        self.assertEqual(missing, [])
        other_owner = dict(artifact, next_owner="先方の担当者（DEMO-1）")
        _, missing = customer_reply_queue.validate_presentation(
            report_only, artifact=other_owner, require_report_verification=False,
        )
        self.assertEqual(missing, [])

    def test_cli_rejects_non_ask_channels_without_overwriting_a_saved_ask(self) -> None:
        now = datetime(2026, 12, 22, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            queue_path = root / "customer-reply-candidates.json"
            document = customer_reply_queue.build_document(
                pane="p1",
                rows=[{"key": "DEMO-1", "kind": "返信"}],
                now=now,
                run_dir="20261222T000000Z-cli",
                run_started=now,
            )
            queue_path.write_text(json.dumps(document), encoding="utf-8")
            common = ["--file", str(queue_path), "--key", "DEMO-1", "--decisions", str(root / "decisions.jsonl")]
            waiting = ["--waiting-reason", "判断待ち", "--interim-report", "確認中です。", "--next-owner"]

            for owner in ("三浦さん（可否の判断）", "三浦", "三浦様", "miura", "Miura さん"):
                for allowed in ("ask_user_question", "board_ask"):
                    with self.subTest(owner=owner, allowed=allowed), redirect_stdout(io.StringIO()):
                        code = customer_reply_queue.main([
                            "record", *common, *waiting, owner, "--present-channel", allowed, "--present-ref", "ask-1",
                        ])
                        self.assertEqual(code, 0)
                        self.assertEqual(json.loads(queue_path.read_bytes())["queue"][0]["status"], "asking")
                before = queue_path.read_bytes()
                for channel in ("report", "backlog_prepare_report"):
                    for command in (
                        ["present", *common, "--channel", channel, "--ref", "report-1"],
                        ["record", *common, *waiting, owner, "--present-channel", channel, "--present-ref", "report-1"],
                    ):
                        with (
                            self.subTest(owner=owner, channel=channel, command=command[0]),
                            redirect_stdout(io.StringIO()),
                            redirect_stderr(io.StringIO()) as err,
                        ):
                            code = customer_reply_queue.main(command)
                            self.assertEqual(code, 1)
                            self.assertIn("ボードの ask か AskUserQuestion", err.getvalue())
                            self.assertEqual(queue_path.read_bytes(), before)

    def test_listing_0937_unreplied_keys_without_artifacts_is_rejected_and_passes_when_complete(self) -> None:
        started = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        recorded_at = datetime(2026, 12, 22, 0, 48, 0, tzinfo=timezone.utc)
        pane = "hourly-0937-pane"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            orca = fake_orca(root, pane, started, ({"repo": "repo", "path": "/w/repo/lane-7"},))
            inbox = root / "triage-inbox.jsonl"
            inbox.write_text(json.dumps({"id": "ask-22222222", "kind": "ask", "text": "確認の担当を立ててください"},
                                        ensure_ascii=False) + "\n", encoding="utf-8")
            reads = root / "reads"
            folder = reads / "20261222T000244Z-hourly"
            folder.mkdir(parents=True)
            queue_path = folder / "customer-reply-candidates.json"
            queue_path.write_text(json.dumps(sample_0937_candidates(pane), ensure_ascii=False), encoding="utf-8")
            decisions_log = root / "lead-decisions.jsonl"
            write_0937_exclusions(decisions_log)
            decisions = customer_reply_queue.load_decisions(decisions_log)
            hook = {"session_id": "s-0937", "cwd": "/w/triage", "last_assistant_message": REPORT_0937_LIST_ONLY}

            with (patch.dict(os.environ, {"ORCA_PANE_KEY": pane, "ORCA_WORKTREE_ID": "repo1::/w/triage",
                                          "TRIAGE_INBOX": str(inbox)}),
                  patch.object(hourly_state, "DEFAULT_READS", reads),
                  patch.object(stop_check.lead_decisions, "DEFAULT_LOG", decisions_log)):
                reason = stop_check.customer_reply_reason(hook, orca, root / "s-0937")
                self.assertIsNotNone(reason)
                self.assertIn("未処理 7 件", reason or "")
                for key in UNREPLIED_0937_KEYS:
                    self.assertIn(key, reason or "")
                self.assertNotIn("DEMO-1", reason or "")
                self.assertNotIn("DEMO-8", reason or "")
                self.assertFalse((root / "s-0937" / stop_check.CUSTOMER_REPLY_PASSED).exists())

                for key in ("DEMO-3", "DEMO-4", "DEMO-5"):
                    customer_reply_queue.record_artifact(
                        queue_path,
                        key,
                        {"kind": "reply_draft", "draft": f"ご担当者様\n{key} の PR を merge しました。"},
                        decisions=decisions,
                        now=recorded_at,
                    )
                for key, owner, handoff in (
                    ("DEMO-2", "指揮", {"lead_ask": "ask-22222222"}),
                    ("DEMO-7", "指揮（仕様調査担当の割り当て）", {"worktree": "repo/lane-7"}),
                    ("DEMO-9", "repo/lane-9", None),
                    ("DEMO-6", "repo/lane-6", None),
                ):
                    customer_reply_queue.record_artifact(
                        queue_path,
                        key,
                        {
                            "kind": "waiting",
                            "reason": f"{key} は確認待ちのため完了事実が未確定です。",
                            "next_owner": owner,
                            "interim_report": f"{key} について確認を進めております。確定次第ご連絡いたします。",
                        },
                        decisions=decisions,
                        now=recorded_at,
                        handoff=handoff,
                    )

                without_presentation = stop_check.customer_reply_reason(hook, orca, root / "s-0937")
                self.assertIsNotNone(without_presentation)
                self.assertIn("未処理 7 件", without_presentation or "")
                self.assertIn("三浦さんへの提示記録", without_presentation or "")

                customer_reply_queue.record_presentation(
                    queue_path,
                    list(UNREPLIED_0937_KEYS),
                    {"channel": "ask_user_question", "summary": "定時タブで全 7 件を提示"},
                    decisions=decisions,
                    now=recorded_at,
                )

                self.assertIsNone(stop_check.customer_reply_reason(hook, orca, root / "s-0937"))
                self.assertTrue((root / "s-0937" / stop_check.CUSTOMER_REPLY_PASSED).is_file())

    def test_report_channel_verifies_artifact_text_and_artifact_update_requires_representation(self) -> None:
        started = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        recorded_at = datetime(2026, 12, 22, 0, 10, 0, tzinfo=timezone.utc)
        updated_at = datetime(2026, 12, 22, 0, 15, 0, tzinfo=timezone.utc)
        pane = "hourly-report-pane"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            orca = fake_orca(root, pane, started)
            reads = root / "reads"
            folder = reads / "20261222T000244Z-rep"
            folder.mkdir(parents=True)
            queue_path = folder / "customer-reply-candidates.json"
            decisions_log = root / "lead-decisions.jsonl"
            decisions_log.write_text("", encoding="utf-8")
            doc = customer_reply_queue.build_document(
                pane=pane,
                rows=[
                    {"key": "DEMO-1", "kind": "返信", "request": "2026/12/21 16:24（16時間）",
                     "request_id": "comment-1", "request_at": "2026-12-21T16:24:00+09:00",
                     "request_at_precision": "minute", "owner": "担当なし", "answer": "-"},
                    {"key": "DEMO-2", "kind": "返信", "request": "2026/12/21 17:00（15時間）",
                     "request_id": "comment-2", "request_at": "2026-12-21T17:00:00+09:00",
                     "request_at_precision": "minute", "owner": "repo/lane-2", "answer": "-"},
                ],
                now=started,
                run_dir=folder.name,
                run_started=started,
            )
            queue_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

            customer_reply_queue.record_artifact(
                queue_path,
                "DEMO-1",
                {"kind": "reply_draft", "draft": "ご担当者様\nPR #1039 を merge しました。"},
                presentation={"channel": "board_ask", "ref": "ask-1"},
                now=recorded_at,
            )
            customer_reply_queue.record_artifact(
                queue_path,
                "DEMO-2",
                {
                    "kind": "waiting",
                    "reason": "ステージング検証の結果待ちです。",
                    "next_owner": "repo/lane-2",
                    "interim_report": "現在ステージング環境で確認を進めております。",
                },
                presentation={"channel": "report"},
                now=recorded_at,
            )

            with (patch.dict(os.environ, {"ORCA_PANE_KEY": pane, "ORCA_WORKTREE_ID": "repo1::/w/triage"}),
                  patch.object(hourly_state, "DEFAULT_READS", reads),
                  patch.object(stop_check.lead_decisions, "DEFAULT_LOG", decisions_log)):
                # Mentioning keys without the actual draft/waiting content must block.
                hollow_report = "### 顧客への未返信\n- DEMO-1 回答案を準備します\n- DEMO-2 確認中です"
                blocked = stop_check.customer_reply_reason(
                    {"session_id": "s-rep", "cwd": "/w/triage", "last_assistant_message": hollow_report},
                    orca, root / "s-rep",
                )
                self.assertIsNotNone(blocked)
                self.assertIn("最終報告への回答案の記載", blocked or "")
                self.assertIn("最終報告への途中報告案の記載", blocked or "")
                self.assertFalse((root / "s-rep" / stop_check.CUSTOMER_REPLY_PASSED).exists())

                # Swapped drafts between DEMO-1 and DEMO-2 must be rejected.
                swapped_report = (
                    "### 顧客への未返信\n\n"
                    "- **DEMO-1**\n"
                    "  - 理由: ステージング検証の結果待ちです。\n"
                    "  - 次の担当: repo/lane-2\n"
                    "  - 途中報告案: 現在ステージング環境で確認を進めております。\n"
                    "- **DEMO-2**\n"
                    "  > ご担当者様\n"
                    "  > PR #1039 を merge しました。\n"
                )
                swapped_blocked = stop_check.customer_reply_reason(
                    {"session_id": "s-swap", "cwd": "/w/triage", "last_assistant_message": swapped_report},
                    orca, root / "s-swap",
                )
                self.assertIsNotNone(swapped_blocked)
                self.assertIn("未処理 2 件", swapped_blocked or "")

                # Draft placed only in an unrelated section must fail both CLI --report-file and Stop hook.
                memo_report = (
                    "### 顧客への未返信\n- DEMO-1\n- DEMO-2\n\n"
                    "### 内部メモ\n"
                    "- **DEMO-1**\n  > ご担当者様\n  > PR #1039 を merge しました。\n"
                    "- **DEMO-2**\n  - 理由: ステージング検証の結果待ちです。\n"
                    "  - 次の担当: repo/lane-2\n  - 途中報告案: 現在ステージング環境で確認を進めております。\n"
                )
                memo_file = root / "memo.md"
                memo_file.write_text(memo_report, encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        customer_reply_queue.main([
                            "check", "--file", str(queue_path), "--decisions", str(decisions_log),
                            "--report-file", str(memo_file),
                        ]),
                        1,
                    )
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(
                        customer_reply_queue.main([
                            "check", "--file", str(queue_path), "--decisions", str(decisions_log),
                        ]),
                        1,
                    )
                self.assertIn("未確認", out.getvalue())

                # Including each key's actual draft/waiting details in its own block passes both CLI and Stop hook.
                full_report = (
                    "## 三浦さんの伺いが要る件（1 件）\n\n"
                    "- **DEMO-1**\n"
                    "  > ご担当者様\n"
                    "  > PR #1039 を merge しました。\n\n"
                    "## 顧客への未返信（未対応 1 件）\n\n"
                    "- **DEMO-2**\n"
                    "  - 理由: ステージング検証の結果待ちです。\n"
                    "  - 次の担当: repo/lane-2\n"
                    "  - 途中報告案: 現在ステージング環境で確認を進めております。\n\n"
                    "除外済み 0 件・担当の整理 0 件\n"
                )
                full_file = root / "full.md"
                full_file.write_text(full_report, encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        customer_reply_queue.main([
                            "check", "--file", str(queue_path), "--decisions", str(decisions_log),
                            "--report-file", str(full_file),
                        ]),
                        0,
                    )
                self.assertIsNone(stop_check.customer_reply_reason(
                    {"session_id": "s-ok", "cwd": "/w/triage", "last_assistant_message": full_report},
                    orca, root / "s-ok",
                ))
                # Follow-up turn in the same session without modifying the queue still passes.
                self.assertIsNone(stop_check.customer_reply_reason(
                    {"session_id": "s-ok", "cwd": "/w/triage", "last_assistant_message": "後続の整理を完了しました。"},
                    orca, root / "s-ok",
                ))

                # Updating the artifact in the SAME already-passed session must require re-presentation.
                customer_reply_queue.record_artifact(
                    queue_path,
                    "DEMO-1",
                    {"kind": "reply_draft", "draft": "ご担当者様\n修正版を開発環境に反映しました。"},
                    now=updated_at,
                )
                after_update = stop_check.customer_reply_reason(
                    {"session_id": "s-ok", "cwd": "/w/triage", "last_assistant_message": full_report},
                    orca, root / "s-ok",
                )
                self.assertIsNotNone(after_update)
                self.assertIn("未処理 1 件", after_update or "")
                self.assertIn("DEMO-1", after_update or "")

    def test_failed_backlog_read_is_unverified_and_preserves_artifacts_on_recovery(self) -> None:
        t1 = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 22, 1, 2, 0, tzinfo=timezone.utc)
        t3 = datetime(2026, 12, 22, 2, 2, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            decisions_log = root / "lead-decisions.jsonl"
            decisions_log.write_text("", encoding="utf-8")

            def run_hourly(run_name: str, backlog_line: str, now: datetime, *, backlog_exit: int = 0) -> Path:
                folder = root / run_name
                folder.mkdir()
                backlog = folder / "backlog-watch.stdout"
                tracker = folder / "tracker-gaps.json"
                backlog.write_text(backlog_line, encoding="utf-8")
                tracker.write_text(json.dumps({"gaps": [], "backlog_deadlines": []}), encoding="utf-8")
                reads = {"backlog-watch": {"exit_code": backlog_exit, "stdout": str(backlog)},
                         "tracker-gaps": {"exit_code": 0, "result": str(tracker)}}
                prev = customer_reply_queue.latest_previous_document(root, exclude=folder)
                with patch.dict(os.environ, {"ORCA_PANE_KEY": "p1"}):
                    hourly_read.report_customer_replies(
                        reads, folder, now, lambda _: None,
                        previous_queue=prev, decisions_log=decisions_log, run_started=now,
                    )
                return folder / "customer-reply-candidates.json"

            q1 = run_hourly(
                "20261222T000200Z-r1",
                "返信 DEMO-7 タイトル | 2026/12/21 16:24 顧客A comment-10「質問」 | 16時間38分 | 担当なし\n",
                t1,
            )
            customer_reply_queue.record_artifact(
                q1,
                "DEMO-7",
                {"kind": "reply_draft", "draft": "ご担当者様\n確認いたしました。"},
                presentation={"channel": "board_ask", "ref": "ask-12345678"},
                now=t1,
            )

            # Intervening backlog-watch timeout (exit 124) must be unverified (check exits 1).
            q2 = run_hourly("20261222T010200Z-r2", "", t2, backlog_exit=124)
            with redirect_stdout(io.StringIO()) as out:
                code = customer_reply_queue.main(["check", "--file", str(q2), "--decisions", str(decisions_log)])
            self.assertEqual(code, 1)
            self.assertIn("未確認", out.getvalue())

            # Recovery with the same comment-10 must carry over draft, first_seen_at, and history from r1.
            q3 = run_hourly(
                "20261222T020200Z-r3",
                "返信 DEMO-7 タイトル | 2026/12/21 16:24 顧客A comment-10「質問」 | 18時間38分 | 担当なし\n",
                t3,
            )
            d3 = json.loads(q3.read_text(encoding="utf-8"))
            item3 = d3["queue"][0]
            self.assertEqual(item3["first_seen_at"], t1.isoformat())
            self.assertEqual(item3["artifact"]["kind"], "reply_draft")
            self.assertEqual(item3["artifact"]["carried_from"], "20261222T000200Z-r1")
            self.assertEqual(len(item3["previous_presentations"]), 1)

            # New customer comment resets the item.
            q4 = run_hourly(
                "20261222T030200Z-r4",
                "返信 DEMO-7 タイトル | 2026/12/22 11:30 顧客A comment-11「追加質問」 | 32分 | 担当なし\n",
                datetime(2026, 12, 22, 3, 2, 0, tzinfo=timezone.utc),
            )
            d4 = json.loads(q4.read_text(encoding="utf-8"))
            item4 = d4["queue"][0]
            self.assertEqual(item4["request_id"], "comment-11")
            self.assertIsNone(item4["artifact"])
            self.assertEqual(item4["previous_presentations"], [])

    def test_same_minute_new_comment_and_cli_stop_check_boundary_consistency(self) -> None:
        started = datetime(2026, 12, 22, 0, 10, 0, tzinfo=timezone.utc)  # 09:10:00 JST
        stale_time = datetime(2026, 12, 22, 0, 5, 0, tzinfo=timezone.utc)  # 5 min before run start
        fresh_time = datetime(2026, 12, 22, 0, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            queue_path = root / "customer-reply-candidates.json"
            decisions_log = root / "lead-decisions.jsonl"
            decisions = [
                # Key-only exclusion at 09:00:15 JST must NOT exclude a minute-precision 09:00 comment.
                {"id": "d-min", "decision": "customer-reply-exclude:backlog:DEMO-1",
                 "answer": "除外: 旧コメントは不要", "decided_at": "2026-12-22T09:00:15+09:00"},
                # Comment-scoped exclusion at 09:00:15 JST DOES exclude comment-100, not comment-101.
                {"id": "d-scoped", "decision": "customer-reply-exclude:backlog:DEMO-2::comment-100",
                 "answer": "除外: このコメントのみ不要", "decided_at": "2026-12-22T09:00:15+09:00"},
                # Exclusion before run_started when request_at is unknown must NOT exclude DEMO-3.
                {"id": "d-unknown", "decision": "customer-reply-exclude:backlog:DEMO-3",
                 "answer": "除外: 過去の除外", "decided_at": "2026-12-22T00:00:00+00:00"},
            ]
            decisions_log.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in decisions) + "\n",
                                     encoding="utf-8")
            loaded = customer_reply_queue.load_decisions(decisions_log)
            doc = customer_reply_queue.build_document(
                pane="p1",
                rows=[
                    {"key": "DEMO-1", "kind": "返信", "request": "2026/12/22 09:00（10分）",
                     "request_id": "comment-99", "request_at": "2026-12-22T09:00:00+09:00",
                     "request_at_precision": "minute", "owner": "担当なし", "answer": "-"},
                    {"key": "DEMO-2", "kind": "返信", "request": "2026/12/22 09:00（10分）",
                     "request_id": "comment-100", "request_at": "2026-12-22T09:00:00+09:00",
                     "request_at_precision": "minute", "owner": "担当なし", "answer": "-"},
                    {"key": "DEMO-3", "kind": "返信", "request": "-", "request_id": "", "request_at": "",
                     "owner": "担当なし", "answer": "-"},
                ],
                now=started,
                run_dir="20261222T001000Z-r1",
                decisions=loaded,
                run_started=started,
            )
            queue_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            by_key = {item["key"]: item["status"] for item in doc["queue"]}
            self.assertEqual(by_key, {"DEMO-1": "pending", "DEMO-2": "excluded", "DEMO-3": "pending"})

            customer_reply_queue.record_artifact(
                queue_path, "DEMO-1", {"kind": "reply_draft", "draft": "ご連絡ありがとうございます。"},
                decisions=loaded, now=fresh_time,
            )
            # Recording a presentation predating run_started_at is refused.
            with self.assertRaises(ValueError):
                customer_reply_queue.record_presentation(
                    queue_path, ["DEMO-1"], {"channel": "ask_user_question"}, decisions=loaded, now=stale_time,
                )

            # Even if a stale presentation is injected directly, CLI `check` (no --run-started) rejects it.
            tampered = json.loads(queue_path.read_text(encoding="utf-8"))
            tampered["queue"][0]["presentation"] = {
                "channel": "ask_user_question",
                "presented_at": stale_time.isoformat(),
                "artifact_digest": tampered["queue"][0]["artifact"]["digest"],
            }
            queue_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out:
                code = customer_reply_queue.main(["check", "--file", str(queue_path), "--decisions", str(decisions_log)])
            self.assertEqual(code, 1)
            self.assertIn("この回の三浦さんへの提示記録", out.getvalue())

    def test_symlink_current_switch_mid_record_does_not_overwrite_new_run(self) -> None:
        t1 = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 22, 1, 2, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old_dir = root / "20261222T000200Z-old"
            new_dir = root / "20261222T010200Z-new"
            old_dir.mkdir()
            new_dir.mkdir()
            old_file = old_dir / "customer-reply-candidates.json"
            new_file = new_dir / "customer-reply-candidates.json"
            old_doc = customer_reply_queue.build_document(
                pane="old-pane",
                rows=[{"key": "DEMO-1", "kind": "返信", "request": "2026/12/21 16:24（16時間）",
                       "request_id": "comment-old", "request_at": "2026-12-21T16:24:00+09:00",
                       "owner": "担当なし", "answer": "-"}],
                now=t1, run_dir=old_dir.name, run_started=t1,
            )
            new_doc = customer_reply_queue.build_document(
                pane="new-pane",
                rows=[{"key": "DEMO-1", "kind": "返信", "request": "2026/12/22 09:30（30分）",
                       "request_id": "comment-new", "request_at": "2026-12-22T09:30:00+09:00",
                       "owner": "担当なし", "answer": "-"}],
                now=t2, run_dir=new_dir.name, run_started=t2,
            )
            old_file.write_text(json.dumps(old_doc, ensure_ascii=False), encoding="utf-8")
            new_file.write_text(json.dumps(new_doc, ensure_ascii=False), encoding="utf-8")
            current = root / "current"
            current.symlink_to(old_dir, target_is_directory=True)
            real_atomic = customer_reply_queue.retro.atomic_text

            def switch_then_write(path: Path, content: str, mode: int = 0o600) -> None:
                # Simulate the next hourly run atomically repointing `current` to `new_dir`.
                tmp_link = root / ".current-next"
                tmp_link.symlink_to(new_dir, target_is_directory=True)
                tmp_link.replace(current)
                real_atomic(path, content, mode=mode)

            with patch.object(customer_reply_queue.retro, "atomic_text", side_effect=switch_then_write):
                customer_reply_queue.record_artifact(
                    current / "customer-reply-candidates.json",
                    "DEMO-1",
                    {"kind": "reply_draft", "draft": "旧回の回答案"},
                    now=t1,
                )

            # Old file got the update; new file kept its own pane and new comment untouched.
            saved_old = json.loads(old_file.read_text(encoding="utf-8"))
            saved_new = json.loads(new_file.read_text(encoding="utf-8"))
            self.assertEqual(saved_old["queue"][0]["artifact"]["draft"], "旧回の回答案")
            self.assertEqual(saved_new["pane"], "new-pane")
            self.assertEqual(saved_new["queue"][0]["request_id"], "comment-new")
            self.assertIsNone(saved_new["queue"][0]["artifact"])

    def test_cli_record_present_list_and_check_round_trip(self) -> None:
        now = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            queue_path = root / "customer-reply-candidates.json"
            decisions_log = root / "lead-decisions.jsonl"
            decisions_log.write_text("", encoding="utf-8")
            doc = customer_reply_queue.build_document(
                pane="p1",
                rows=[
                    {"key": "DEMO-1", "kind": "返信", "request": "2026/12/21 16:24（16時間）",
                     "request_id": "comment-1", "request_at": "2026-12-21T16:24:00+09:00",
                     "owner": "担当なし", "answer": "-"},
                    {"key": "DEMO-2", "kind": "返信", "request": "2026/12/21 17:00（15時間）",
                     "request_id": "comment-2", "request_at": "2026-12-21T17:00:00+09:00",
                     "owner": "repo/lane-2", "answer": "-"},
                ],
                now=now,
                run_dir="20261222T000200Z-cli",
                run_started=now,
            )
            queue_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            draft_file = root / "draft.txt"
            draft_file.write_text("担当者様\nご依頼の件を確認いたしました。", encoding="utf-8")

            with redirect_stdout(io.StringIO()) as out:
                code = customer_reply_queue.main(["check", "--file", str(queue_path), "--decisions", str(decisions_log)])
            self.assertEqual(code, 1)
            self.assertIn("未処理 2 件", out.getvalue())

            with redirect_stdout(io.StringIO()):
                code = customer_reply_queue.main([
                    "record", "--file", str(queue_path), "--decisions", str(decisions_log),
                    "--key", "DEMO-1", "--draft-file", str(draft_file),
                    "--present-channel", "ask_user_question",
                ])
            self.assertEqual(code, 0)

            with redirect_stdout(io.StringIO()) as out:
                code = customer_reply_queue.main([
                    "list", "--file", str(queue_path), "--decisions", str(decisions_log),
                    "--status", "pending", "--json",
                ])
            self.assertEqual(code, 0)
            self.assertEqual([row["key"] for row in json.loads(out.getvalue())], ["DEMO-2"])

            with redirect_stdout(io.StringIO()):
                code = customer_reply_queue.main([
                    "record", "--file", str(queue_path), "--decisions", str(decisions_log),
                    "--key", "DEMO-2",
                    "--waiting-reason", "PR のレビュー待ち",
                    "--next-owner", "repo/lane-2",
                    "--interim-report", "現在レビュー対応中です。完了後にご連絡いたします。",
                ])
            self.assertEqual(code, 0)

            with redirect_stdout(io.StringIO()):
                code = customer_reply_queue.main([
                    "present", "--file", str(queue_path), "--decisions", str(decisions_log),
                    "--key", "DEMO-2", "--channel", "board_ask", "--ref", "ask-99999999",
                ])
            self.assertEqual(code, 0)

            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                code = customer_reply_queue.main([
                    "check", "--file", str(queue_path), "--decisions", str(decisions_log), "--json",
                ])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertTrue(payload["done"])
            self.assertEqual(payload["summary"], {
                "backlog_ok": True, "total": 2, "pending": 0, "asking": 1, "tracking": 1, "excluded": 0,
            })


    def test_a_saved_answer_carries_to_the_next_run_as_decided_until_a_new_request(self) -> None:
        first = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        second = datetime(2026, 12, 22, 2, 2, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            decisions_log = root / "lead-decisions.jsonl"
            decisions_log.write_text("", encoding="utf-8")
            shared = ("--decisions", str(decisions_log), "--key", "DEMO-1")
            waiting_on_miura = ("--waiting-reason", "返信の可否の判断待ち", "--next-owner", "三浦さん",
                                "--interim-report", "確認を進めております。")
            first_path = root / "run-1" / "customer-reply-candidates.json"
            first_path.parent.mkdir()
            first_path.write_text(json.dumps(customer_reply_queue.build_document(
                pane="p1", rows=[reply_row("DEMO-1", "comment-1")], now=first, run_dir="20261222T000200Z-a",
                run_started=first), ensure_ascii=False), encoding="utf-8")
            self.assertEqual(run_cli("record", "--file", str(first_path), *shared, *waiting_on_miura,
                                     "--present-channel", "board_ask", "--present-ref", "ask-11111111")[0], 0)

            answered = ("answer", "--file", str(first_path), *shared, "--text", "この内容で返信してください。")
            with self.assertRaises(SystemExit):
                run_cli(*answered)
            answered = (*answered, "--answered-at", "2026-12-22T09:46:00+09:00")
            self.assertEqual(run_cli(*answered)[0], 0)
            self.assertIn("  - 次の担当: 指揮（実行する担当の割り当て）",
                          run_cli("render", "--file", str(first_path), "--decisions", str(decisions_log))[1])
            self.assertEqual(run_cli(*answered, "--executor", "repo/lane-1")[0], 0)
            code, stale = run_cli("answer", "--file", str(first_path), *shared, "--text", "前の依頼への回答です。",
                                  "--answered-at", "2026-12-21T10:00:00+09:00")
            self.assertEqual(code, 1)
            self.assertIn("依頼より前", stale)
            rendered_first = run_cli("render", "--file", str(first_path), "--decisions", str(decisions_log))[1]
            self.assertIn("  - 次の担当: repo/lane-1", rendered_first)
            self.assertNotIn("次の担当: 三浦さん", rendered_first)
            self.assertNotIn("次の担当: 指揮", rendered_first)
            self.assertEqual(run_cli("present", "--file", str(first_path), *shared, "--channel", "report")[0], 0)

            second_path = root / "run-2" / "customer-reply-candidates.json"
            second_path.parent.mkdir()
            second_path.write_text(json.dumps(customer_reply_queue.build_document(
                pane="p1", rows=[reply_row("DEMO-1", "comment-1")], now=second, run_dir="20261222T020200Z-b",
                run_started=second, previous=json.loads(first_path.read_text(encoding="utf-8"))),
                ensure_ascii=False), encoding="utf-8")
            code, rendered = run_cli("render", "--file", str(second_path), "--decisions", str(decisions_log))
            self.assertEqual(code, 0)
            self.assertIn("  - 三浦さんの回答（決定済み・実行待ち）: この内容で返信してください。", rendered)
            self.assertIn("  - 実行する担当: repo/lane-1", rendered)
            self.assertNotIn("次の担当: 三浦さん", rendered)
            self.assertEqual(run_cli("present", "--file", str(second_path), *shared, "--channel", "report")[0], 0)

            code, refusal = run_cli("record", "--file", str(second_path), *shared, *waiting_on_miura)
            self.assertEqual(code, 1)
            self.assertIn("決定済み・実行待ち", refusal)

            self.assertEqual(run_cli("answer", "--file", str(second_path), *shared, "--text", "返信してください。",
                                     "--answered-at", "2026-12-22T11:10:00+09:00")[0], 0)
            code, unassigned = run_cli("check", "--file", str(second_path), "--decisions", str(decisions_log))
            self.assertEqual(code, 1)
            self.assertIn("--lead-ask", unassigned)

            renewed = customer_reply_queue.build_document(
                pane="p1", rows=[reply_row("DEMO-1", "comment-2")], now=second, run_dir="20261222T020200Z-c",
                run_started=second, previous=json.loads(second_path.read_text(encoding="utf-8")))
            self.assertIsNone(renewed["queue"][0].get("miura_answer"))
            with patch.object(customer_reply_queue, "default_queue_file", return_value=second_path):
                answers = customer_reply_queue.decided_answers_in("DEMO-1 の対応はこれでよいですか？")
                self.assertEqual(answers["DEMO-1"]["text"], "返信してください。")
                self.assertEqual(answers["DEMO-1"]["answered_at"], "2026-12-22T11:10:00+09:00")
                self.assertEqual(customer_reply_queue.decided_answers_in("DEMO-10 の対応はこれでよいですか？"), {})
                renewed["queue"][0]["request_at"] = "2026-12-22T12:00:00+09:00"
                renewed["queue"][0]["miura_answer"] = answers["DEMO-1"]
                customer_reply_queue.record_artifact(
                    second_path, "DEMO-1", {"kind": "reply_draft", "draft": "ご依頼の内容を確認いたしました。"},
                    now=datetime(2026, 12, 22, 2, 30, tzinfo=timezone.utc),
                    handoff={"worktree": "repo/lane-1"},
                )
                self.assertEqual(customer_reply_queue.decided_answers_in("DEMO-1 の返信案を確認してください。"), {})
                second_path.write_text(json.dumps(renewed, ensure_ascii=False), encoding="utf-8")
                self.assertEqual(customer_reply_queue.decided_answers_in("DEMO-1 の対応はこれでよいですか？"), {})

    def test_question_uses_last_completed_reply_queue_while_current_read_is_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            current = root / "current"
            previous = root / "20261222T000200Z-completed"
            pending = root / "20261222T010200Z-pending"
            previous.mkdir()
            pending.mkdir()
            current.symlink_to(pending, target_is_directory=True)
            answer = {"text": "この内容で返信してください。", "answered_at": "2026-12-22T09:30:00+09:00"}
            (previous / "customer-reply-candidates.json").write_text(json.dumps({
                "backlog_ok": True, "queue": [{"key": "DEMO-1", "miura_answer": answer}],
            }), encoding="utf-8")
            queue_path = current / "customer-reply-candidates.json"
            with patch.object(customer_reply_queue, "default_queue_file", return_value=queue_path):
                self.assertEqual(customer_reply_queue.decided_answers_in("DEMO-1 の確認"), {"DEMO-1": answer})
                queue_path.write_text(json.dumps({"backlog_ok": False}), encoding="utf-8")
                self.assertEqual(customer_reply_queue.decided_answers_in("DEMO-1 の確認"), {"DEMO-1": answer})
                queue_path.write_text(json.dumps({"backlog_ok": True, "queue": []}), encoding="utf-8")
                self.assertEqual(customer_reply_queue.decided_answers_in("DEMO-1 の確認"), {})

    def test_a_wait_on_the_lead_needs_an_ask_in_the_inbox_or_an_existing_lane(self) -> None:
        now = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            decisions_log = root / "lead-decisions.jsonl"
            decisions_log.write_text("", encoding="utf-8")
            inbox = root / "triage-inbox.jsonl"
            inbox.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in (
                {"id": "aaaaaaaa-1111", "kind": "ask", "text": "確認の担当を立ててください"},
                {"id": "cccccccc-3333", "kind": "ask", "waits_on": "三浦さん", "text": "返信してよいですか"},
            )), encoding="utf-8")
            orca = fake_worktree_orca(root, [{"repo": "repo", "path": "/w/repo/lane-9"}])
            queue_path = root / "customer-reply-candidates.json"
            queue_path.write_text(json.dumps(customer_reply_queue.build_document(
                pane="p1", rows=[reply_row("DEMO-1", "comment-1")], now=now, run_dir="20261222T000200Z-lead",
                run_started=now), ensure_ascii=False), encoding="utf-8")
            record = ("record", "--file", str(queue_path), "--decisions", str(decisions_log), "--orca", orca,
                      "--key", "DEMO-1", "--waiting-reason", "事実の確認が未着手",
                      "--next-owner", "指揮（確認の担当を立てる）", "--interim-report", "確認を進めております。",
                      "--present-channel", "ask_user_question")
            check = ("check", "--file", str(queue_path), "--decisions", str(decisions_log), "--orca", orca)

            with patch.dict(os.environ, {"TRIAGE_INBOX": str(inbox)}):
                code, refusal = run_cli(*record)
                self.assertEqual(code, 1)
                self.assertIn("--lead-ask", refusal)
                self.assertIn("--lane", refusal)

                outcomes = {}
                for handoff in (("--lead-ask", "aaaaaaaa"), ("--lead-ask", "bbbbbbbb"), ("--lead-ask", "cccccccc"),
                                ("--lane", "repo/lane-9"), ("--lane", "repo/lane-0")):
                    self.assertEqual(run_cli(*record, *handoff)[0], 0)
                    outcomes[handoff] = run_cli(*check)[0]

            self.assertEqual(outcomes, {("--lead-ask", "aaaaaaaa"): 0, ("--lead-ask", "bbbbbbbb"): 1,
                                        ("--lead-ask", "cccccccc"): 1,
                                        ("--lane", "repo/lane-9"): 0, ("--lane", "repo/lane-0"): 1})

    def test_the_stop_hook_rechecks_a_new_answer_and_a_hand_off_to_a_missing_lane(self) -> None:
        started = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        recorded_at = datetime(2026, 12, 22, 0, 10, 0, tzinfo=timezone.utc)
        pane = "hourly-handoff-pane"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            orca = fake_orca(root, pane, started, ({"repo": "repo", "path": "/w/repo/lane-9"},))
            reads = root / "reads"
            folder = reads / "20261222T000244Z-hand"
            folder.mkdir(parents=True)
            queue_path = folder / "customer-reply-candidates.json"
            document = customer_reply_queue.build_document(
                pane=pane, rows=[reply_row("DEMO-1", "comment-1"), reply_row("DEMO-2", "comment-2")], now=started,
                run_dir=folder.name, run_started=started)
            document["queue"][1]["generation"] = {"status": "deferred", "reason": "生成の上限のため次の回に繰り越します。"}
            queue_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            decisions_log = root / "lead-decisions.jsonl"
            decisions_log.write_text("", encoding="utf-8")
            shown = {"channel": "ask_user_question"}
            customer_reply_queue.record_artifact(
                queue_path, "DEMO-1",
                {"kind": "waiting", "reason": "検証の結果待ちです。", "next_owner": "repo/lane-2",
                 "interim_report": "確認を進めております。"},
                presentation=shown, now=recorded_at,
            )

            def stop_reason() -> str:
                report = run_cli("render", "--file", str(queue_path), "--decisions", str(decisions_log))[1]
                hook = {"session_id": "s-hand", "cwd": "/w/triage", "last_assistant_message": report}
                return stop_check.customer_reply_reason(hook, orca, root / "s-hand") or ""

            with (patch.dict(os.environ, {"ORCA_PANE_KEY": pane, "ORCA_WORKTREE_ID": "repo1::/w/triage"}),
                  patch.object(hourly_state, "DEFAULT_READS", reads),
                  patch.object(stop_check.lead_decisions, "DEFAULT_LOG", decisions_log)):
                self.assertEqual(stop_reason(), "")

                customer_reply_queue.record_answer(queue_path, "DEMO-1", {"text": "この内容で返信してください。"},
                                                   now=recorded_at)
                self.assertIn("--lead-ask", stop_reason())

                customer_reply_queue.record_presentation(queue_path, ["DEMO-1"], shown, now=recorded_at,
                                                         handoff={"worktree": "repo/lane-0"})
                self.assertIn("Orca で確認できません", stop_reason())

                customer_reply_queue.record_presentation(queue_path, ["DEMO-1"], shown, now=recorded_at,
                                                         handoff={"worktree": "repo/lane-9"})
                self.assertEqual(stop_reason(), "")

                customer_reply_queue.record_answer(queue_path, "DEMO-2", {"text": "繰り越さず返信してください。"},
                                                   now=recorded_at)
                self.assertIn("DEMO-2（不足", stop_reason())

    def test_recovered_orca_run_started_matches_between_cli_and_stop_hook(self) -> None:
        orca_started = datetime(2026, 12, 22, 0, 0, 0, tzinfo=timezone.utc)   # 09:00 JST
        excluded_at = datetime(2026, 12, 22, 0, 5, 0, tzinfo=timezone.utc)    # 09:05 JST
        generated_at = datetime(2026, 12, 22, 0, 10, 0, tzinfo=timezone.utc)  # 09:10 JST
        pane = "hourly-recover-pane"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            orca = fake_orca(root, pane, orca_started)
            reads = root / "reads"
            folder = reads / "20261222T001000Z-rec"
            folder.mkdir(parents=True)
            queue_path = folder / "customer-reply-candidates.json"
            decisions_log = root / "lead-decisions.jsonl"
            decisions_log.write_text(
                json.dumps({"id": "d-rec", "decision": "customer-reply-exclude:backlog:DEMO-1",
                            "answer": "除外: 確認済み", "decided_at": excluded_at.isoformat()}) + "\n",
                encoding="utf-8",
            )
            # Queue generated while Orca lookup failed -> fallback run_started_at = 09:10 JST.
            doc = customer_reply_queue.build_document(
                pane=pane,
                rows=[{"key": "DEMO-1", "kind": "返信", "request": "-", "request_id": "", "request_at": "",
                       "owner": "担当なし", "answer": "-"}],
                now=generated_at,
                run_dir=folder.name,
                decisions=customer_reply_queue.load_decisions(decisions_log),
                run_started=None,
            )
            self.assertEqual(doc["run_started_source"], "fallback")
            queue_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

            # Once Orca recovers, both CLI `check` and Stop hook resolve 09:00 JST and agree (excluded).
            with (patch.dict(os.environ, {"ORCA_PANE_KEY": pane, "ORCA_WORKTREE_ID": "repo1::/w/triage"}),
                  patch.object(hourly_state, "DEFAULT_READS", reads),
                  patch.object(stop_check.lead_decisions, "DEFAULT_LOG", decisions_log)):
                with redirect_stdout(io.StringIO()) as out:
                    cli_code = customer_reply_queue.main([
                        "check", "--file", str(queue_path), "--decisions", str(decisions_log), "--orca", orca, "--json",
                    ])
                self.assertEqual(cli_code, 0)
                self.assertEqual(json.loads(out.getvalue())["summary"]["excluded"], 1)
                report = run_cli("render", "--file", str(queue_path), "--decisions", str(decisions_log), "--orca", orca)[1]
                self.assertIsNone(stop_check.customer_reply_reason(
                    {"session_id": "s-rec", "cwd": "/w/triage", "last_assistant_message": report},
                    orca, root / "s-rec",
                ))
            synced = json.loads(queue_path.read_text(encoding="utf-8"))
            self.assertEqual(synced["run_started_source"], "orca")
            self.assertEqual(synced["run_started_at"], orca_started.isoformat())

    def test_rejection_names_the_render_command_whose_output_passes_the_stop_hook(self) -> None:
        started = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        recorded_at = datetime(2026, 12, 22, 0, 10, 0, tzinfo=timezone.utc)
        pane = "hourly-render-pane"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            orca = fake_orca(root, pane, started)
            reads = root / "reads"
            folder = reads / "20261222T000244Z-render"
            folder.mkdir(parents=True)
            queue_path = folder / "customer-reply-candidates.json"
            decisions_log = root / "lead-decisions.jsonl"
            decisions_log.write_text(
                json.dumps({"id": "d-render", "decision": "customer-reply-exclude:backlog:DEMO-3",
                            "answer": "除外: こちらで返信する", "decided_at": "2026-12-21T09:00:00+00:00"},
                           ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            decisions = customer_reply_queue.load_decisions(decisions_log)
            doc = customer_reply_queue.build_document(
                pane=pane,
                rows=[
                    *({"key": f"DEMO-{number}", "kind": "返信", "request": "2026/12/21 16:24（16時間）",
                       "request_id": f"comment-{number}", "request_at": "2026-12-21T16:24:00+09:00",
                       "request_at_precision": "minute", "owner": "repo/lane-2", "answer": "-"}
                      for number in range(1, 6)),
                    {"key": "DEMO-6", "kind": "担当確認", "request": "2026/12/21 17:42（15時間20分）",
                     "owner": "担当なし", "answer": "-"},
                    {"key": "DEMO-7", "kind": "担当なし（起票から 16 時間）",
                     "request": "起票 2026/12/21 16:53（16時間）", "owner": "担当なし", "answer": "-"},
                ],
                now=started,
                run_dir=folder.name,
                decisions=decisions,
                run_started=started,
            )
            delays = {
                "DEMO-4": {"status": "failed", "reason": "Codex の生成または返信案の検査がタイムアウトしました。"},
                "DEMO-5": {"status": "deferred", "reason": "この回の Codex 起動件数の上限に達しました。"},
            }
            for item in doc["queue"]:
                if item["key"] in delays:
                    item["generation"] = delays[item["key"]]
            queue_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            customer_reply_queue.record_artifact(
                queue_path,
                "DEMO-1",
                {"kind": "reply_draft",
                 "draft": "ご担当者様\n\nDEMO-2 の件と合わせてご連絡します。\n## 添付資料\n"
                          "- 仕様書を 1 件添付しました。\n**ご確認をお願いします。**"},
                decisions=decisions,
                presentation={"channel": "board_ask", "ref": "ask-1"},
                now=recorded_at,
            )
            customer_reply_queue.record_artifact(
                queue_path,
                "DEMO-2",
                {"kind": "waiting", "reason": "ステージング検証の結果待ちです。", "next_owner": "repo/lane-2",
                 "interim_report": "現在ステージング環境で確認を進めております。\n結果が出次第ご連絡いたします。"},
                decisions=decisions,
                presentation={"channel": "report"},
                now=recorded_at,
            )
            paraphrased = (
                "## 顧客への未返信\n"
                "- DEMO-1: 仕様書を添付した旨の回答案を作成済み\n"
                "- DEMO-2: ステージングの結果待ち。次は lane-2\n"
                "- DEMO-3: 除外済み\n"
                "- DEMO-4・DEMO-5: 返信案の生成を次回に繰越\n"
                "- DEMO-6: 担当確認\n"
                "- DEMO-7: 担当なし\n"
            )

            with (patch.dict(os.environ, {"ORCA_PANE_KEY": pane, "ORCA_WORKTREE_ID": "repo1::/w/triage"}),
                  patch.object(hourly_state, "DEFAULT_READS", reads),
                  patch.object(stop_check.lead_decisions, "DEFAULT_LOG", decisions_log)):
                blocked = stop_check.customer_reply_reason(
                    {"session_id": "s-render", "cwd": "/w/triage", "last_assistant_message": paraphrased},
                    orca, root / "s-render",
                )
                command = re.search(r"\S*customer_reply_queue\.py render --file \S+", blocked or "")
                if command is None:
                    self.fail(blocked)
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(customer_reply_queue.main([
                        *shlex.split(command[0])[1:], "--decisions", str(decisions_log),
                    ]), 0)
                report = f"{out.getvalue()}\n## GitHub\n- 異常なし\n"
                self.assertIn("除外済み 1 件・担当の整理 2 件", report)
                without_delay_reasons = "\n".join(line for line in report.splitlines() if "生成の" not in line)
                self.assertIn("render --file", stop_check.customer_reply_reason(
                    {"session_id": "s-render", "cwd": "/w/triage", "last_assistant_message": without_delay_reasons},
                    orca, root / "s-render",
                ) or "")
                self.assertIsNone(stop_check.customer_reply_reason(
                    {"session_id": "s-render", "cwd": "/w/triage", "last_assistant_message": report},
                    orca, root / "s-render",
                ), report)

                document = json.loads(queue_path.read_text(encoding="utf-8"))
                next(item for item in document["queue"] if item["key"] == "DEMO-2")["presentation"] = None
                queue_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
                unpresented = stop_check.customer_reply_reason(
                    {"session_id": "s-render", "cwd": "/w/triage", "last_assistant_message": report},
                    orca, root / "s-render",
                )
                self.assertIn("DEMO-2（不足: 三浦さんへの提示記録）", unpresented or "")
                self.assertNotIn("render --file", unpresented or "")


if __name__ == "__main__":
    unittest.main()
