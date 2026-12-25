import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"
sys.path.insert(0, str(SCRIPTS))
import hourly_delivery


def write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def record(path: Path, value: dict) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(value) + "\n")


class HourlyDeliveryTests(unittest.TestCase):
    def test_read_ack_and_report_prose_are_not_receipts_and_tracker_diff_carries_forward(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            logs = hourly_delivery.Logs(root / "inbox", root / "board", root / "answers")
            first = root / "first"
            second = root / "second"
            write(first / "open-asks.json", [{"id": "ask-one", "source": "demo", "open_questions": []}])
            write(first / "tracker-gaps.json", {"new": [{"key": "backlog:DEMO-1", "text": "未着手", "workspace": "demo"}]})
            write(first / "scan.json", [{"path": "/workspace/demo", "terminals": [{"handle": "term_demo"}]}])
            original = hourly_delivery.prepare(first, previous=None, sender="triage-hourly", logs=logs)
            self.assertEqual(hourly_delivery.counts(original), {"ask": {"pending": 1}, "tracker": {"pending": 1}})
            tracker_id = next(item["ref"] for item in original["items"] if item["kind"] == "tracker")
            record(logs.inbox, {"id": "report", "kind": "info", "worktree": "triage-hourly",
                                "text": "ask-one と DEMO-1 は送達済み"})
            record(logs.answers, {"id": "ask-one", "how": "hourly-state answered"})
            write(second / "open-asks.json", [{"id": "ask-one", "source": "demo", "open_questions": []}])
            write(second / "tracker-gaps.json", {"new": [], "gone": []})
            revised = hourly_delivery.prepare(second, previous=first, sender="triage-hourly", logs=logs)
            self.assertEqual(hourly_delivery.counts(revised), hourly_delivery.counts(original))
            self.assertIn(tracker_id, [item["ref"] for item in revised["items"]])

    def test_handoff_and_direct_send_require_matching_receipts(self) -> None:
        with tempfile.TemporaryDirectory() as scratch, patch.dict("os.environ", {"TRIAGE_HOST": "local-mac"}):
            root = Path(scratch)
            logs = hourly_delivery.Logs(root / "inbox", root / "board", root / "answers")
            write(root / "open-asks.json", [{"id": "ask-one", "source": "demo", "open_questions": []}])
            write(root / "tracker-gaps.json", {"new": [{"key": "backlog:DEMO-1", "text": "未着手", "workspace": "repo/demo"}]})
            write(root / "scan.json", [{"path": "/w/repo/demo", "repo": "repo", "terminals": [{"handle": "term_demo"}]},
                                       {"path": "/w/other/demo", "repo": "other", "terminals": [{"handle": "term_other"}]}])
            original = hourly_delivery.prepare(root, previous=None, sender="triage-hourly", logs=logs)
            ask, tracker = original["items"]
            notice = {"id": "handoff", "kind": "info", "text": hourly_delivery.message(ask)}
            record(logs.inbox, {**notice, "worktree": "other", "host": "local-mac"})
            record(logs.inbox, {**notice, "worktree": "triage-hourly", "host": "remote-mac"})
            direct = {"id": "notification", "type": "send", "source": "send", "text": hourly_delivery.message(tracker)}
            record(logs.board, {**direct, "to": "term_other", "delivery": ["input_accepted", "turn_started"]})
            record(logs.board, {**direct, "to": "term_demo", "delivery": ["input_accepted"]})
            still_pending = hourly_delivery.check(root, logs=logs)
            self.assertEqual(hourly_delivery.counts(still_pending), {"ask": {"pending": 1}, "tracker": {"queued": 1}})
            record(logs.inbox, {**notice, "worktree": "triage-hourly", "host": "local-mac"})
            record(logs.board, {**direct, "to": "term_demo", "delivery": ["input_accepted", "turn_started"]})
            verified = hourly_delivery.check(root, logs=logs)
            self.assertEqual(hourly_delivery.counts(verified), {"ask": {"delivered": 1}, "tracker": {"delivered": 1}})

    def test_stop_report_counts_only_deliveries_proved_by_records(self) -> None:
        with tempfile.TemporaryDirectory() as scratch, patch.dict("os.environ", {"ORCA_PANE_KEY": "pane"}):
            root = Path(scratch)
            run = root / "run"
            logs = hourly_delivery.Logs(root / "inbox", root / "board", root / "answers")
            write(run / "open-asks.json", [{"id": "ask-one", "source": "demo", "open_questions": []}])
            snapshot = hourly_delivery.prepare(run, previous=None, sender="triage-hourly", logs=logs)
            (root / "current").symlink_to(run, target_is_directory=True)
            summary = hourly_delivery.summary_lines(snapshot)
            tracker = "- **tracker の送達記録**: 送達済み 0 件・受理のみ 0 件・未確認 0 件（今回取得できず）"
            missing = hourly_delivery.report_reason(root, root / "session", "ask は送達済み 1 件", logs=logs)
            wrong = hourly_delivery.report_reason(
                root, root / "session", f"- **ask の送達記録**: 送達済み 1 件・受理のみ 0 件・未確認 0 件\n{tracker}", logs=logs)
            assert missing is not None and wrong is not None
            self.assertIn(summary[0], missing)
            self.assertIn("送達済み 1 件・受理のみ 0 件・未確認 0 件", wrong)
            self.assertIn(summary[0], wrong)
            self.assertNotIn(summary[1], wrong)
            right = "- **ask の送達記録**: 送達済み 0 件・受理のみ 0 件・未確認 1 件"
            for contradicting in (right.replace("未確認 1", "未確認 -1"), f"{right}\n{right.replace('済み 0', '済み 2')}"):
                self.assertIsNotNone(hourly_delivery.report_reason(
                    root, root / "session", f"{contradicting}\n{tracker}", logs=logs))
            self.assertIsNone(hourly_delivery.report_reason(
                root, root / "session", f"- **ask の送達記録**: 送達済み 0 件・受理のみ 0 件・未確認 1 件\n{tracker}", logs=logs))
            receipt = json.loads((root / "session/hourly-delivery-passed.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["items"], [{"ref": "ask:ask-one", "state": "pending", "receipt": None}])

    def test_empty_queue_reports_failed_reads(self) -> None:
        with tempfile.TemporaryDirectory() as scratch, patch.dict("os.environ", {"ORCA_PANE_KEY": "pane"}):
            root = Path(scratch)
            run = root / "run"
            logs = hourly_delivery.Logs(root / "inbox", root / "board", root / "answers")
            snapshot = hourly_delivery.prepare(run, previous=None, sender="triage-hourly", logs=logs)
            (root / "current").symlink_to(run, target_is_directory=True)
            summary = hourly_delivery.summary_lines(snapshot)
            blocked = hourly_delivery.report_reason(root, root / "session", "読み取りを終えました。", logs=logs)
            assert blocked is not None
            self.assertEqual(blocked.count("（今回取得できず）"), 2)
            self.assertIsNone(hourly_delivery.report_reason(root, root / "session", "\n".join(summary), logs=logs))
