from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"
sys.path.insert(0, str(SCRIPTS))
import customer_reply_draft
import customer_reply_queue
import hourly_read


NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)
REQUEST_AT = "2026-01-01T00:00:00+00:00"


def snapshot(key: str, *, result: bool = False) -> dict:
    return {
        "key": key,
        "request_id": "comment-12",
        "request_at": REQUEST_AT,
        "request": "仕様書を添付してください。",
        "history": [],
        "owner": "担当 A",
        "pr": [],
        "recipient": {"id": 9, "name": "テスト花子", "role": "business", "office": "DEMO"},
        "evidence": ["この課題に資料を1件添付しました。"] if result else [],
    }


def draft(data: dict) -> dict:
    return {**{key: data[key] for key in ("key", "request_id", "request_at")},
            "opening": "ご依頼の件についてご連絡します。", "facts": data["evidence"],
            "closing": "添付資料をご確認ください。"}


def queue(directory: Path, previous: dict | None = None, *, request_id: str = "comment-12") -> dict:
    return customer_reply_queue.build_document(
        pane=None, now=NOW, run_dir=directory.name, previous=previous,
        rows=[{"key": f"DEMO-{n}", "kind": "返信", "request_id": request_id, "request_at": REQUEST_AT}
              for n in range(1, 4)],
    )


class CustomerReplyDraftTests(unittest.TestCase):
    waiting = {"kind": "waiting", "reason": "添付資料の検査結果を待っています。",
               "next_owner": "repo/lane-1", "interim_report": "検査の結果を確認してから連絡します。"}

    def decided_wait(self, path: Path) -> dict:
        path.write_text(json.dumps(queue(path.parent)), encoding="utf-8")
        customer_reply_queue.record_artifact(path, "DEMO-1", self.waiting, now=NOW)
        return customer_reply_queue.record_answer(
            path, "DEMO-1", {"text": "結果を待ってから返信してください。", "executor": "repo/lane-1"}, now=NOW)

    def test_regeneration_keeps_the_decided_wait_in_the_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            previous = self.decided_wait(directory / "queue.json")
            current = queue(directory / "current", previous)
            customer_reply_draft.prepare(current, directory / "current", lambda item, _: snapshot(item["key"]))
            artifact = current["queue"][0]["artifact"]
            self.assertEqual({field: artifact[field] for field in self.waiting}, self.waiting)
            self.assertIsNone(current["queue"][0]["presentation"])

    def test_a_new_request_or_changed_answer_rechecks_the_wait(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            path = directory / "queue.json"
            previous = self.decided_wait(path)
            changed = customer_reply_queue.record_answer(
                path, "DEMO-1", {"text": "別の資料を確認してください。", "executor": "repo/lane-1"}, now=NOW)
            self.assertIsNone(changed["queue"][0]["artifact"])
            for suffix, document in (("request", queue(directory / "request", previous, request_id="comment-13")),
                                     ("answer", queue(directory / "answer", changed))):
                with self.subTest(changed=suffix):
                    def read(item: dict, _deadline: float) -> dict:
                        return {**snapshot(item["key"]), "request_id": item["request_id"]}

                    customer_reply_draft.prepare(document, directory / suffix, read)
                    item = document["queue"][0]
                    self.assertEqual(item["generation"]["status"], "waiting")
                    self.assertNotEqual(item["artifact"]["reason"], self.waiting["reason"])
                    self.assertIsNone(item["presentation"])

    def test_fixed_inputs_reuse_success_and_retry_only_failures(self) -> None:
        def generate(data: dict, _path: Path, _timeout: float) -> dict:
            if data["key"] == "DEMO-2" and not generated_once:
                raise TimeoutError
            return draft(data)

        generated_once = False
        generator = Mock(side_effect=generate)
        lint = Mock()
        gather = Mock(side_effect=lambda item, _: snapshot(item["key"], result=item["key"] != "DEMO-3"))
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            first = queue(directory / "first")
            status = customer_reply_draft.prepare(first, directory / "first", gather, generator, lint)
            self.assertEqual(status["counts"], {"generated": 1, "failed": 1, "waiting": 1})
            self.assertEqual(first["queue"][2]["artifact"]["kind"], "waiting")
            self.assertIsNone(first["queue"][1]["artifact"])
            self.assertIn("タイムアウト", status["items"][1]["reason"])
            self.assertTrue((directory / "first/customer-reply-inputs/DEMO-1.json").is_file())

            generated_once = True
            second = queue(directory / "second", first)
            status = customer_reply_draft.prepare(second, directory / "second", gather, generator, lint)
            self.assertEqual(status["counts"], {"reused": 2, "generated": 1})
            self.assertEqual([call.args[0]["key"] for call in generator.call_args_list],
                             ["DEMO-1", "DEMO-2", "DEMO-2"])
            self.assertIsNone(second["queue"][0]["presentation"])
            self.assertEqual(lint.call_count, 2)

    def test_rejects_stale_identity_and_invented_fact(self) -> None:
        data = snapshot("DEMO-1", result=True)
        cases = [{"key": "DEMO-2"}, {"request_at": NOW.isoformat()},
                 {"facts": ["2026年1月2日に本番へ反映しました。"]},
                 {"closing": "全件修正済みです。"}]
        for changed in cases:
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                customer_reply_draft.validated_draft(data, {**draft(data), **changed})

    def test_generation_budget_leaves_a_retry_for_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            document = queue(directory)
            generate = Mock(side_effect=lambda data, *_: draft(data))
            outcome = customer_reply_draft.prepare(
                document, directory, lambda item, _: snapshot(item["key"], result=True), generate, Mock(),
            )
            self.assertEqual(generate.call_count, 2)
            self.assertEqual(outcome["counts"], {"generated": 2, "deferred": 1})
            report = json.loads((directory / "customer-reply-generation.json").read_text())
            self.assertEqual(report["items"][2]["status"], "deferred")
            self.assertIsNone(document["queue"][2]["artifact"])

    def test_keeps_manually_recorded_drafts_when_no_draft_is_generated(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            previous = queue(directory / "previous")
            path = directory / "customer-reply-candidates.json"
            path.write_text(json.dumps(previous), encoding="utf-8")
            draft_artifact = {"kind": "reply_draft", "draft": "確認した手順を添付しました。"}
            customer_reply_queue.record_artifact(path, "DEMO-1", draft_artifact, now=NOW)
            previous = customer_reply_queue.record_artifact(path, "DEMO-2", draft_artifact, now=NOW)
            current = queue(directory / "current", previous)
            customer_reply_draft.prepare(
                current, directory / "current",
                lambda item, _: snapshot(item["key"], result=item["key"] == "DEMO-2"),
                Mock(side_effect=TimeoutError), Mock(),
            )
            for item in current["queue"][:2]:
                self.assertEqual(item["artifact"]["draft"], draft_artifact["draft"])
                self.assertIsNone(item["presentation"])
            self.assertEqual(current["queue"][1]["generation"]["status"], "failed")

    def test_automatic_waiting_record_names_the_executor_of_a_saved_answer(self) -> None:
        def gather(item: dict, _deadline: float) -> dict:
            return {**snapshot(item["key"]), "owner": "三浦さん"}

        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            first = queue(directory / "first")
            customer_reply_draft.prepare(first, directory / "first", gather, Mock(), Mock())
            path = directory / "customer-reply-candidates.json"
            path.write_text(json.dumps(first), encoding="utf-8")
            answered = customer_reply_queue.record_answer(
                path, "DEMO-1", {"text": "この内容で進めてください。", "executor": "repo/lane-1"}, now=NOW)
            second = queue(directory / "second", answered)
            customer_reply_draft.prepare(second, directory / "second", gather, Mock(), Mock())

            self.assertEqual([item["artifact"]["next_owner"] for item in second["queue"][:2]],
                             ["repo/lane-1", "三浦さん"])

    def test_generation_storage_errors_allow_the_hourly_report(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            backlog = directory / "backlog.stdout"
            backlog.write_text("返信 DEMO-1 資料 | 2026/01/01 09:00 名前 comment-12「資料」 | 5分 | 担当 A\n",
                               encoding="utf-8")
            (directory / "customer-reply-inputs").touch()
            (directory / "customer-reply-generation.json").mkdir()
            reads = {"backlog-watch": {"exit_code": 0, "stdout": str(backlog)}, "tracker-gaps": {"exit_code": 1}}
            emit = Mock()
            hourly_read.report_customer_replies(reads, directory, NOW, emit, prepare_replies=True)
            report = json.loads((directory / "customer-reply-candidates.json").read_text())
            self.assertIn("固定入力を保存できません", report["queue"][0]["generation"]["reason"])
            self.assertTrue(any("生成記録を保存できません" in call.args[0] for call in emit.call_args_list))

    def test_retained_automatic_draft_stays_pending_until_fresh_input_is_checked(self) -> None:
        item = {"key": "DEMO-1", "kind": "返信", "request_at": REQUEST_AT,
                "artifact": {"kind": "reply_draft", "draft": "資料を添付しました。",
                             "recorded_by": customer_reply_queue.GENERATED_DRAFT_AUTHOR},
                "generation": {"status": "failed", "reason": "Backlog の取得がタイムアウトしました。"}}
        item["presentation"] = {"channel": "report", "presented_at": NOW.isoformat(),
                                "artifact_digest": customer_reply_queue.artifact_digest(item["artifact"])}
        blocks = {"DEMO-1": item["artifact"]["draft"]}
        result = customer_reply_queue.evaluate_item(item, key_blocks=blocks, run_started=NOW)
        self.assertEqual(result.status, "pending")
        self.assertIn("最新の入力に対する生成・検査", result.missing)
        self.assertFalse(result.generation_delay_reported)

    def test_changed_automatic_draft_is_hidden_on_timeout_and_can_be_reused_if_input_returns(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def prepare_run(name: str, count: int, generate: Mock, previous: dict | None = None) -> dict:
                def read(item: dict, _deadline: float) -> dict:
                    return {**snapshot(item["key"], result=True), "evidence": [f"この課題に資料を{count}件添付しました。"]}

                document = queue(root / name, previous)
                document["queue"] = document["queue"][:1]
                customer_reply_draft.prepare(document, root / name, read, generate, Mock())
                return document

            generated = Mock(side_effect=lambda data, *_: draft(data))
            first = prepare_run("first", 1, generated)
            failed = Mock(side_effect=TimeoutError)
            second = prepare_run("second", 2, failed, first)
            self.assertIsNone(second["queue"][0]["artifact"])
            self.assertEqual(second["queue"][0]["generation"]["status"], "failed")
            with patch.object(customer_reply_draft, "MAX_CODEX_CALLS", 0):
                deferred = prepare_run("deferred", 2, failed, first)
            self.assertIsNone(deferred["queue"][0]["artifact"])
            self.assertEqual(deferred["queue"][0]["generation"]["status"], "deferred")
            restored = prepare_run("third", 1, failed, second)
            self.assertEqual(restored["queue"][0]["generation"]["status"], "reused")
            self.assertIn("1件", restored["queue"][0]["artifact"]["draft"])
            self.assertEqual(failed.call_count, 1)

    def test_a_failed_generation_with_saved_input_is_answered_in_the_same_run(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            backlog = directory / "backlog.stdout"
            backlog.write_text("返信 DEMO-1 資料 | 2026/01/01 09:00 名前 comment-12「資料」 | 5分 | 担当 A\n",
                               encoding="utf-8")
            reads = {"backlog-watch": {"exit_code": 0, "stdout": str(backlog)}, "tracker-gaps": {"exit_code": 1}}

            def prepare(document: dict, output: Path) -> dict:
                return original_prepare(document, output, lambda item, _: snapshot(item["key"], result=True),
                                        Mock(side_effect=TimeoutError), Mock())

            original_prepare = customer_reply_draft.prepare
            with patch.object(customer_reply_draft, "prepare", side_effect=prepare):
                hourly_read.report_customer_replies(reads, directory, NOW, Mock(), prepare_replies=True)
            document = json.loads((directory / "customer-reply-candidates.json").read_text())
            item = document["queue"][0]
            self.assertEqual(item["request_id"], "comment-12")
            reason = item["generation"]["reason"]
            reported = customer_reply_queue.evaluate_document(document, report_text=f"- DEMO-1 {reason}")
            self.assertEqual([blocker.key for blocker in reported.report_blockers], ["DEMO-1"])
            self.assertFalse(reported.is_done)

    def test_attachment_evidence_requires_same_issue_and_registered_business_office(self) -> None:
        with tempfile.TemporaryDirectory() as folder, patch.dict(
                "os.environ", {"XDG_CONFIG_HOME": folder, "TRIAGE_INBOX": f"{folder}/inbox.jsonl"}):
            config = Path(folder) / "backlog-post"
            config.mkdir()
            (config / "recipients.json").write_text(json.dumps({
                "users": [{"id": 9, "role": "business", "office": "1001"}], "offices": {"1001": {}},
            }), encoding="utf-8")
            (config / "insiders.json").write_text('{"insiders": [], "display_names": []}', encoding="utf-8")
            item = {"key": "DEMO-1", "request_id": "comment-12", "request_at": REQUEST_AT,
                    "request_at_precision": "minute", "owner": "担当なし"}
            request = {"id": 12, "issueId": 42, "created": "2026-01-01T00:00:37Z", "content": "資料を添付してください。",
                       "createdUser": {"id": 9, "name": "テスト花子"}}
            attachment = {"id": 4, "name": "demo.pdf", "created": "2026-01-01T01:00:00Z", "createdUser": {"id": 10}}
            issue = {"id": 42, "issueKey": "DEMO-1", "assignee": {"id": 10}, "attachments": [attachment]}
            with patch.object(customer_reply_draft, "read_backlog", side_effect=[issue, [request]]):
                result = customer_reply_draft.read_snapshot(item, time.monotonic() + 5)
            self.assertEqual(result["evidence"], ["この課題に資料を1件添付しました。"])
            self.assertEqual(result["recipient"]["honorific"], "様")
            with patch.object(customer_reply_draft, "read_backlog", side_effect=[issue, [{**request, "issueId": 41}]]):
                with self.assertRaisesRegex(ValueError, "課題キー"):
                    customer_reply_draft.read_snapshot(item, 1)
