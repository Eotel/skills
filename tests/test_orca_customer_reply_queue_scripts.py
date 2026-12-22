from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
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


def fake_orca(root: Path, pane: str, started: datetime) -> str:
    script = root / "fake-orca"
    automations = [{"id": "a1", "prompt": "/orca-session-triage hourly", "workspaceId": "repo1::/w/triage"}]
    runs = {"a1": [{"status": "dispatched", "trigger": "scheduled", "terminalPaneKey": pane,
                    "workspaceId": "repo1::/w/triage", "startedAt": int(started.timestamp() * 1000)}]}
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"automations = {automations!r}\n"
        f"runs = {runs!r}\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['automations', 'list']:\n"
        "    print(json.dumps({'result': {'automations': automations}}))\n"
        "else:\n"
        "    print(json.dumps({'result': {'runs': runs.get(args[args.index('--id') + 1], [])}}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script)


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
    def test_listing_0937_unreplied_keys_without_artifacts_is_rejected_and_passes_when_complete(self) -> None:
        started = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        recorded_at = datetime(2026, 12, 22, 0, 48, 0, tzinfo=timezone.utc)
        pane = "hourly-0937-pane"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            orca = fake_orca(root, pane, started)
            reads = root / "reads"
            folder = reads / "20261222T000244Z-hourly"
            folder.mkdir(parents=True)
            queue_path = folder / "customer-reply-candidates.json"
            queue_path.write_text(json.dumps(sample_0937_candidates(pane), ensure_ascii=False), encoding="utf-8")
            decisions_log = root / "lead-decisions.jsonl"
            write_0937_exclusions(decisions_log)
            decisions = customer_reply_queue.load_decisions(decisions_log)
            hook = {"session_id": "s-0937", "cwd": "/w/triage", "last_assistant_message": REPORT_0937_LIST_ONLY}

            with (patch.dict(os.environ, {"ORCA_PANE_KEY": pane, "ORCA_WORKTREE_ID": "repo1::/w/triage"}),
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
                for key, owner in (
                    ("DEMO-2", "指揮"),
                    ("DEMO-7", "指揮（仕様調査担当の割り当て）"),
                    ("DEMO-9", "repo/lane-9"),
                    ("DEMO-6", "repo/lane-6"),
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
                    )

                # Artifacts alone without presentation records still count as pending.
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

    def test_incomplete_artifacts_stale_presentation_and_new_request_stay_pending(self) -> None:
        started = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        stale_time = datetime(2026, 12, 21, 23, 0, 0, tzinfo=timezone.utc)
        fresh_time = datetime(2026, 12, 22, 0, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            queue_path = root / "customer-reply-candidates.json"
            doc = customer_reply_queue.build_document(
                pane="p1",
                rows=[
                    {"key": "DEMO-1", "kind": "返信", "request": "2026/12/21 16:24（16時間）",
                     "request_id": "comment-100", "request_at": "2026-12-21T16:24:00+09:00",
                     "owner": "担当なし", "answer": "-"},
                    {"key": "DEMO-2", "kind": "返信", "request": "2026/12/22 09:00（1時間）",
                     "request_id": "comment-200", "request_at": "2026-12-22T09:00:00+09:00",
                     "owner": "担当なし", "answer": "-"},
                ],
                now=started,
                run_dir="20261222T000200Z-r1",
            )
            queue_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

            with self.assertRaises(ValueError):
                customer_reply_queue.record_artifact(
                    queue_path, "DEMO-1", {"kind": "reply_draft", "draft": "未作成"}, now=fresh_time,
                )
            with self.assertRaises(ValueError):
                customer_reply_queue.record_artifact(
                    queue_path,
                    "DEMO-1",
                    {"kind": "waiting", "reason": "確認待ち", "next_owner": "担当なし", "interim_report": "確認中です"},
                    now=fresh_time,
                )
            with self.assertRaises(ValueError):
                customer_reply_queue.record_artifact(
                    queue_path,
                    "DEMO-1",
                    {"kind": "waiting", "reason": "確認待ち", "next_owner": "指揮", "interim_report": "-"},
                    now=fresh_time,
                )
            with self.assertRaises(ValueError):
                customer_reply_queue.record_presentation(
                    queue_path, ["DEMO-1"], {"channel": "board_ask", "ref": ""}, now=fresh_time,
                )

            customer_reply_queue.record_artifact(
                queue_path,
                "DEMO-1",
                {"kind": "reply_draft", "draft": "ご連絡ありがとうございます。対応いたしました。"},
                now=fresh_time,
            )
            customer_reply_queue.record_presentation(
                queue_path, ["DEMO-1"], {"channel": "report"}, now=stale_time,
            )
            saved = json.loads(queue_path.read_text(encoding="utf-8"))
            ev = customer_reply_queue.evaluate_document(saved, run_started=started)
            by_key = {item.key: item for item in ev.items}
            self.assertEqual(by_key["DEMO-1"].status, "pending")
            self.assertIn("この回の三浦さんへの提示記録", by_key["DEMO-1"].missing)

            # An older exclusion before DEMO-2's newer customer comment must NOT exclude DEMO-2.
            decisions_log = root / "lead-decisions.jsonl"
            decisions_log.write_text(
                json.dumps({"id": "d-old", "decision": "customer-reply-exclude:backlog:DEMO-2",
                            "answer": "除外: 旧依頼は返信不要", "decided_at": "2026-12-21T12:00:00+00:00"}) + "\n",
                encoding="utf-8",
            )
            ev_with_old_excl = customer_reply_queue.evaluate_document(
                saved, decisions=customer_reply_queue.load_decisions(decisions_log), run_started=started,
            )
            self.assertEqual({item.key: item.status for item in ev_with_old_excl.items}["DEMO-2"], "pending")

    def test_persistent_queue_carries_over_same_request_and_resets_on_new_comment(self) -> None:
        t1 = datetime(2026, 12, 22, 0, 2, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 22, 1, 2, 0, tzinfo=timezone.utc)
        t3 = datetime(2026, 12, 22, 2, 2, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            decisions_log = root / "lead-decisions.jsonl"
            decisions_log.write_text("", encoding="utf-8")

            def run_hourly(run_name: str, backlog_line: str, now: datetime) -> Path:
                folder = root / run_name
                folder.mkdir()
                backlog = folder / "backlog-watch.stdout"
                tracker = folder / "tracker-gaps.json"
                backlog.write_text(backlog_line, encoding="utf-8")
                tracker.write_text(json.dumps({"gaps": [], "backlog_deadlines": []}), encoding="utf-8")
                reads = {"backlog-watch": {"exit_code": 0, "stdout": str(backlog)},
                         "tracker-gaps": {"exit_code": 0, "result": str(tracker)}}
                prev = customer_reply_queue.latest_previous_document(root, exclude=folder)
                with patch.dict(os.environ, {"ORCA_PANE_KEY": "p1"}):
                    hourly_read.report_customer_replies(
                        reads, folder, now, lambda _: None, previous_queue=prev, decisions_log=decisions_log,
                    )
                return folder / "customer-reply-candidates.json"

            q1 = run_hourly(
                "20261222T000200Z-r1",
                "返信 DEMO-7 タイトル | 2026/12/21 16:24 顧客A comment-881922920「質問」 | 16時間38分 | 担当なし\n",
                t1,
            )
            customer_reply_queue.record_artifact(
                q1,
                "DEMO-7",
                {"kind": "reply_draft", "draft": "ご担当者様\n確認いたしました。"},
                presentation={"channel": "board_ask", "ref": "ask-12345678"},
                now=t1,
            )

            # Next hourly run sees the same comment_id with updated elapsed time.
            q2 = run_hourly(
                "20261222T010200Z-r2",
                "返信 DEMO-7 タイトル | 2026/12/21 16:24 顧客A comment-881922920「質問」 | 17時間38分 | 担当なし\n",
                t2,
            )
            d2 = json.loads(q2.read_text(encoding="utf-8"))
            item2 = d2["queue"][0]
            self.assertEqual(item2["request_id"], "comment-881922920")
            self.assertEqual(item2["first_seen_at"], t1.isoformat())
            self.assertEqual(item2["artifact"]["kind"], "reply_draft")
            self.assertEqual(item2["artifact"]["carried_from"], "20261222T000200Z-r1")
            self.assertIsNone(item2["presentation"])
            self.assertEqual(len(item2["previous_presentations"]), 1)
            self.assertEqual(item2["status"], "pending")

            # Third hourly run sees a new comment from the customer -> artifact and history reset.
            q3 = run_hourly(
                "20261222T020200Z-r3",
                "返信 DEMO-7 タイトル | 2026/12/22 10:30 顧客A comment-882000001「追加質問」 | 32分 | 担当なし\n",
                t3,
            )
            d3 = json.loads(q3.read_text(encoding="utf-8"))
            item3 = d3["queue"][0]
            self.assertEqual(item3["request_id"], "comment-882000001")
            self.assertEqual(item3["first_seen_at"], t3.isoformat())
            self.assertIsNone(item3["artifact"])
            self.assertEqual(item3["previous_presentations"], [])
            self.assertEqual(item3["status"], "pending")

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
                    "--present-channel", "report",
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
            self.assertEqual(payload["summary"], {"total": 2, "pending": 0, "processed": 2, "excluded": 0})


if __name__ == "__main__":
    unittest.main()
