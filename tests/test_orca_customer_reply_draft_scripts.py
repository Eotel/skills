from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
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


def queue(directory: Path, previous: dict | None = None) -> dict:
    return customer_reply_queue.build_document(
        pane=None, now=NOW, run_dir=directory.name, previous=previous,
        rows=[{"key": f"DEMO-{n}", "kind": "返信", "request_id": "comment-12", "request_at": REQUEST_AT}
              for n in range(1, 4)],
    )


class CustomerReplyDraftTests(unittest.TestCase):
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

    def test_hourly_read_requires_each_failed_reason_in_the_correct_report_block(self) -> None:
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
            missing = customer_reply_queue.evaluate_document(document, report_text=f"- DEMO-2 {reason}\n- DEMO-1")
            reported = customer_reply_queue.evaluate_document(document, report_text=f"- DEMO-1 {reason}")
            self.assertEqual(len(missing.report_blockers), 1)
            self.assertEqual(reported.report_blockers, ())
            self.assertFalse(reported.is_done)

    def test_attachment_evidence_requires_same_issue_and_registered_business_office(self) -> None:
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"XDG_CONFIG_HOME": folder}):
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
                result = customer_reply_draft.read_snapshot(item, 1)
            self.assertEqual(result["evidence"], ["この課題に資料を1件添付しました。"])
            self.assertEqual(result["recipient"]["honorific"], "様")
            with patch.object(customer_reply_draft, "read_backlog", side_effect=[issue, [{**request, "issueId": 41}]]):
                with self.assertRaisesRegex(ValueError, "課題キー"):
                    customer_reply_draft.read_snapshot(item, 1)
