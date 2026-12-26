from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"
sys.path.insert(0, str(SCRIPTS))
import customer_reply_draft
import customer_reply_queue
import implementation_evidence

NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)
REQUEST_AT = "2026-01-01T00:00:00+00:00"
LANDING = {
    "ref": "example/server#8",
    "at": "2026-01-01T12:00:00+00:00",
    "source": "pull_request",
    "text": "請求予定の一括照会",
}
WAITING = {
    "kind": "waiting",
    "reason": "先方の資料の到着待ちです。",
    "next_owner": "repo/lane-1",
    "interim_report": "資料の到着後にご連絡します。",
}


def snapshot(key: str, landings: tuple[dict, ...] = ()) -> dict:
    return {
        "key": key,
        "request_id": "comment-12",
        "request_at": REQUEST_AT,
        "request": "対応をお願いします。",
        "history": [],
        "owner": "指揮",
        "pr": [],
        "evidence": [],
        "recipient": {
            "id": 9,
            "name": "テスト花子",
            "role": "business",
            "office": "DEMO",
        },
        "implementation": {"items": [], "landings": list(landings)},
    }


def queue(
    directory: Path, previous: dict | None = None, rows: tuple[dict, ...] = ()
) -> dict:
    return customer_reply_queue.build_document(
        pane=None,
        now=NOW,
        run_dir=directory.name,
        previous=previous,
        run_started=NOW,
        rows=[
            {
                "key": "DEMO-1",
                "kind": "返信",
                "request_id": "comment-12",
                "request_at": REQUEST_AT,
            },
            *rows,
        ],
    )


def prepared(
    directory: Path,
    *landings: dict,
    previous: dict | None = None,
    rows: tuple[dict, ...] = (),
) -> Path:
    document = queue(directory, previous, rows)
    customer_reply_draft.prepare(
        document,
        directory,
        lambda item, _: snapshot(item["key"], landings),
        Mock(),
        Mock(),
    )
    directory.mkdir(exist_ok=True)
    path = directory / "customer-reply-candidates.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return path


def run_cli(path: Path, command: str, *args: str) -> tuple[int, str]:
    decisions = path.parent / "decisions.jsonl"
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(out):
        code = customer_reply_queue.main(
            [command, "--file", str(path), "--decisions", str(decisions), *args]
        )
    return code, out.getvalue()


class SameRunReplyTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        environment = patch.dict(
            os.environ,
            {
                "TRIAGE_INBOX": str(self.root / "inbox.jsonl"),
                "TRIAGE_ASK_ANSWERS": str(self.root / "answers.jsonl"),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    def test_a_generated_wait_stays_pending_until_the_run_reads_the_request(
        self,
    ) -> None:
        path = prepared(self.root / "first")
        self.assertEqual(
            run_cli(
                path,
                "present",
                "--key",
                "DEMO-1",
                "--channel",
                "report",
                "--lead-ask",
                "ask-1",
            )[0],
            1,
        )
        waiting = (
            "--key",
            "DEMO-1",
            "--waiting-reason",
            WAITING["reason"],
            "--next-owner",
            WAITING["next_owner"],
            "--interim-report",
            WAITING["interim_report"],
            "--present-channel",
            "report",
        )
        self.assertEqual(run_cli(path, "record", *waiting)[0], 0)

        unchanged = json.loads(
            prepared(
                self.root / "second", previous=json.loads(path.read_text())
            ).read_text()
        )
        self.assertEqual(unchanged["queue"][0]["artifact"]["reason"], WAITING["reason"])

        landed = prepared(self.root / "third", LANDING, previous=unchanged)
        self.assertNotEqual(
            json.loads(landed.read_text())["queue"][0]["artifact"]["reason"],
            WAITING["reason"],
        )

    def test_a_landed_change_needs_a_draft_put_to_miura_in_the_same_run(self) -> None:
        path = prepared(self.root / "run", LANDING)
        waiting = (
            "--key",
            "DEMO-1",
            "--waiting-reason",
            "本番の反映待ちです。",
            "--next-owner",
            "repo/lane-1",
            "--interim-report",
            "反映後にご連絡します。",
        )
        code, refusal = run_cli(path, "record", *waiting)
        self.assertEqual(code, 1)
        self.assertIn("example/server#8", refusal)
        self.assertEqual(
            run_cli(
                path,
                "record",
                *waiting,
                "--devel-status",
                "一部反映: 画面の対応が残っています",
            )[0],
            0,
        )

        for claim in (
            "本番環境に反映しました。",
            "本番への反映は完了しました。",
            "本番反映しました。",
            "本番環境に反映済です。",
            "本番への反映は完了しています。",
            "本番への反映が済んでいます。",
        ):
            code, refusal = run_cli(
                path, "record", "--key", "DEMO-1", "--draft", f"テスト花子様\n\n{claim}"
            )
            self.assertEqual(code, 1, claim)
            self.assertIn("開発環境に反映しました", refusal)

        draft = (
            "record",
            "--key",
            "DEMO-1",
            "--draft",
            "テスト花子様\n\n開発環境に反映しました。本番への反映が完了しましたらご連絡します。",
        )
        self.assertEqual(run_cli(path, *draft, "--present-channel", "report")[0], 1)
        self.assertEqual(
            run_cli(
                path, *draft, "--present-channel", "board_ask", "--present-ref", "ask-1"
            )[0],
            0,
        )
        self.assertEqual(run_cli(path, "check")[0], 0)

    def test_an_answer_to_reply_still_needs_the_draft_and_only_a_hold_after_the_landing_defers_it(
        self,
    ) -> None:
        def answer(path: Path, text: str, at: str) -> None:
            saved = {"text": text, "answered_at": at, "executor": "repo/lane-1"}
            customer_reply_queue.record_answer(path, "DEMO-1", saved, now=NOW)

        held = (
            "record", "--key", "DEMO-1", "--waiting-reason", "三浦さんが返信を保留しました。",
            "--next-owner", "repo/lane-1", "--interim-report", "後日ご連絡します。",
            "--devel-status", "返信保留: 今週は返信しません", "--present-channel", "report",
        )
        path = prepared(self.root / "first")
        answer(path, "今週は返信しません。", "2026-01-01T06:00:00+00:00")
        landed = prepared(
            self.root / "second", LANDING, previous=json.loads(path.read_text())
        )
        self.assertEqual(run_cli(landed, *held)[0], 1)

        answer(landed, "devel に反映した時点で返信してください。", "2026-01-01T18:00:00+00:00")
        present = ("present", "--key", "DEMO-1", "--channel", "report")
        self.assertEqual(run_cli(landed, *present)[0], 1)
        self.assertIn("example/server#8", run_cli(landed, "check")[1])
        draft = ("record", "--key", "DEMO-1", "--draft", "テスト花子様\n\n開発環境に反映しました。")
        self.assertEqual(run_cli(landed, *draft, "--present-channel", "report")[0], 1)
        self.assertEqual(run_cli(landed, *held)[0], 0)

    def test_a_dismissed_report_stays_out_of_later_runs_of_the_same_request(self) -> None:
        report = {"ref": "lane-9", "at": "2026-01-01T12:00:00+00:00", "source": "report",
                  "id": "6bdb0f06-0000", "text": "devel へ反映しました"}
        path = prepared(self.root / "first", report)
        waiting = ("--key", "DEMO-1", "--waiting-reason", WAITING["reason"], "--next-owner", WAITING["next_owner"],
                   "--interim-report", WAITING["interim_report"])
        code, shown = run_cli(path, "record", *waiting)
        self.assertEqual(code, 1)
        self.assertIn("--dismiss-landing", shown)
        self.assertIn("報告 6bdb0f06", shown)
        self.assertEqual(run_cli(path, "record", *waiting, "--dismiss-landing", "ffffffff", "定時の報告")[0], 1)
        self.assertEqual(run_cli(path, "record", *waiting, "--dismiss-landing", "6bdb0f06", " ")[0], 1)
        code, shown = run_cli(path, "record", *waiting, "--dismiss-landing", "6bdb0f06", "定時の仕分けの報告")
        self.assertEqual(code, 0, shown)

        newer = {**report, "id": "7cdb0f06-0000", "ref": "lane-10"}
        later = json.loads(prepared(self.root / "second", report, newer,
                                    previous=json.loads(path.read_text())).read_text())
        [item] = later["queue"]
        self.assertEqual([row["ref"] for row in customer_reply_queue.landings_of(item)], ["lane-10"])

    def test_a_wait_recorded_with_a_dismissed_report_is_kept_and_the_report_takes_no_slot(self) -> None:
        said = [{"id": f"{index}bdb0f06-0000", "kind": "done", "worktree": f"lane-{index}",
                 "ts": f"2026-01-01T1{index}:00:00+00:00", "text": "DEMO-1 を devel へ反映しました。"} for index in range(6)]

        def run(name: str, reports: list[dict], previous: dict | None = None) -> Path:
            (self.root / "inbox.jsonl").write_text("".join(json.dumps(report) + "\n" for report in reports))
            customer_reply_draft.lane_reports.cache_clear()
            directory = self.root / name
            document = queue(directory, previous)
            customer_reply_draft.prepare(document, directory, lambda item, deadline: {
                **snapshot(item["key"]), "implementation": customer_reply_draft.read_implementation(
                    item, "", datetime.fromisoformat(REQUEST_AT), deadline)}, Mock(), Mock())
            directory.mkdir(exist_ok=True)
            path = directory / "customer-reply-candidates.json"
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            return path

        path = run("first", said[5:])
        code, shown = run_cli(path, "record", "--key", "DEMO-1", "--waiting-reason", WAITING["reason"],
                              "--next-owner", WAITING["next_owner"], "--interim-report", WAITING["interim_report"],
                              "--dismiss-landing", "5bdb0f06", "別の画面の報告")
        self.assertEqual(code, 0, shown)
        for name in ("second", "third"):
            path = run(name, said[5:], json.loads(path.read_text()))
            self.assertEqual(json.loads(path.read_text())["queue"][0]["artifact"]["reason"], WAITING["reason"])

        [item] = json.loads(run("fourth", said, json.loads(path.read_text())).read_text())["queue"]
        self.assertEqual([row["ref"] for row in customer_reply_queue.landings_of(item)],
                         [f"lane-{index}" for index in range(5)])

    def test_an_approved_interim_reply_does_not_cover_a_later_landing(self) -> None:
        path = prepared(self.root / "first")
        draft = {
            "kind": "reply_draft",
            "draft": "テスト花子様\n\n確認しています。",
            "recorded_at": "2026-01-01T03:00:00+00:00",
        }
        customer_reply_queue.record_artifact(path, "DEMO-1", draft, now=NOW)
        answer = {
            "text": "投稿してください。",
            "answered_at": "2026-01-01T06:00:00+00:00",
            "executor": "repo/lane-1",
        }
        customer_reply_queue.record_answer(path, "DEMO-1", answer, now=NOW)
        report = {**LANDING, "ref": "lane-1", "source": "report"}
        for name, landing in (("merged", LANDING), ("reported", report)):
            with self.subTest(name):
                landed = prepared(self.root / name, landing, previous=json.loads(path.read_text()))
                self.assertIn("実装より前", run_cli(landed, "check")[1])
                listed = run_cli(landed, "list", "--status", "asking")
                self.assertEqual(listed[0], 0)

    def test_the_report_opens_with_what_miura_decides_and_keeps_handed_over_items_open(
        self,
    ) -> None:
        rows = (
            {
                "key": "DEMO-2",
                "kind": "返信",
                "request_id": "comment-12",
                "request_at": REQUEST_AT,
            },
            {
                "key": "DEMO-3",
                "kind": "担当確認",
                "request": "-",
                "owner": "担当なし",
                "answer": "-",
            },
            {
                "key": "DEMO-4",
                "kind": "担当なし",
                "request": "-",
                "owner": "担当なし",
                "answer": "-",
            },
            {
                "key": "DEMO-5",
                "kind": "返信",
                "request_id": "comment-12",
                "request_at": REQUEST_AT,
            },
        )
        asks = [
            {
                "id": f"{name}-1111",
                "kind": "ask",
                "worktree": "lane-3",
                "repo": "repo",
                "waits_on": owner,
                "ts": "2026-01-02T00:00:00+00:00",
                "text": "質問 1 件:",
                "questions": [{"question": text}],
            }
            for name, owner, text in (
                ("aaaaaaaa", "三浦さん", "資料の公開を許可しますか？"),
                ("bbbbbbbb", "指揮", "担当を立ててください。"),
            )
        ]
        (self.root / "inbox.jsonl").write_text(
            "".join(json.dumps(ask, ensure_ascii=False) + "\n" for ask in asks),
            encoding="utf-8",
        )
        decisions = self.root / "run/decisions.jsonl"
        decisions.parent.mkdir()
        decisions.write_text(
            json.dumps(
                {
                    "id": "d",
                    "decision": "customer-reply-exclude:backlog:DEMO-5",
                    "answer": "除外: 返信不要",
                    "decided_at": NOW.isoformat(),
                }
            ),
            encoding="utf-8",
        )
        path = prepared(self.root / "run", rows=rows)
        run_cli(
            path,
            "record",
            "--key",
            "DEMO-1",
            "--draft",
            "テスト花子様\n\n確認しました。",
            "--present-channel",
            "board_ask",
            "--present-ref",
            "ask-1",
        )
        run_cli(
            path,
            "record",
            "--key",
            "DEMO-2",
            "--waiting-reason",
            "実装の担当が未定です。",
            "--next-owner",
            "指揮",
            "--interim-report",
            "担当の決定後にご連絡します。",
            "--present-channel",
            "report",
            "--lead-ask",
            "bbbbbbbb",
        )

        report = run_cli(path, "render")[1]
        opening, _, rest = report.partition("## 顧客への未返信")
        self.assertTrue(opening.startswith("## 三浦さんの伺いが要る件"), report)
        self.assertIn("確認しました。", opening)
        self.assertIn("資料の公開を許可しますか？", opening)
        self.assertNotIn("担当を立ててください", report)
        self.assertIn("未対応 1 件", rest)
        self.assertIn("**DEMO-2**", rest)
        self.assertIn("除外済み 1 件・担当の整理 2 件", rest)
        for key in ("DEMO-3", "DEMO-4", "DEMO-5"):
            self.assertNotIn(key, report)

        saved = self.root / "report.md"
        outcomes = {}
        for name, text in (
            ("rendered", report),
            ("preface", "## 走査の結果\n異常なし\n\n" + report),
            ("open item in opening", opening + rest.partition("\n")[2].partition("## ")[0]
             + "## 顧客への未返信" + rest),
            ("without draft", report.replace("確認しました。", "回答案あり")),
        ):
            saved.write_text(text, encoding="utf-8")
            outcomes[name] = run_cli(path, "check", "--report-file", str(saved))[0]
        self.assertEqual(outcomes, {
                "rendered": 0,
                "preface": 1,
                "open item in opening": 1,
                "without draft": 1,
            })


class ImplementationEvidenceTests(unittest.TestCase):
    def test_landings_are_merges_and_lane_reports_after_the_request(self) -> None:
        def merged(
            number: int, at: str, *, repo: str = "example/server", base: str = "main",
            permission: str = "WRITE", closes: bool = False,
        ) -> dict:
            return {
                "willCloseTarget": closes,
                "source": {
                    "number": number,
                    "title": f"変更 {number}",
                    "state": "MERGED",
                    "mergedAt": at,
                    "baseRefName": base,
                    "repository": {
                        "nameWithOwner": repo,
                        "viewerPermission": permission,
                        "defaultBranchRef": {"name": "main"},
                    },
                },
            }

        issue = {
            "state": "OPEN",
            "title": "請求予定",
            "timelineItems": {
                "nodes": [
                    merged(5, "2025-12-31T00:00:00Z"),
                    merged(8, "2026-01-01T12:00:00Z"),
                    merged(9, "2026-01-01T12:00:00Z", base="topic"),
                    merged(3, "2026-01-01T12:00:00Z", repo="example/docs"),
                    merged(4, "2026-01-01T12:00:00Z", repo="outside/app", permission="READ", closes=True),
                    {"willCloseTarget": False, "source": {}},
                ]
            },
        }
        reports = [
            {"kind": "done", "worktree": worktree, "ts": at, "text": text}
            for worktree, at, text in (
                (
                    "lane-1",
                    "2026-01-01T13:00:00+00:00",
                    "example/server#7 の結果です。\n13:00 に devel へ反映しました。",
                ),
                (
                    "lane-1",
                    "2026-01-01T14:00:00+00:00",
                    "example/server#7 は devel に未反映です。",
                ),
                (
                    "lane-1",
                    "2026-01-01T15:00:00+00:00",
                    "example/server#70 を devel に反映しました。",
                ),
                (
                    "lane-2",
                    "2026-01-01T15:10:00+00:00",
                    "example/server#7 を明日 devel に反映します。",
                ),
                *(
                    ("lane-4", "2026-01-01T15:15:00+00:00", f"example/server#7 は{text}")
                    for text in (
                        "devel への反映が完了していません。",
                        "devel への反映は完了しておりません。",
                        "devel に反映完了予定です。",
                        "devel に反映しましたらご連絡します。",
                    )
                ),
                (
                    "lane-3",
                    "2026-01-01T15:20:00+00:00",
                    "example/server#7 は未着手です。\nDEMO-9 を devel へ反映しました。",
                ),
                (
                    "lane-5",
                    "2026-01-01T15:30:00+00:00",
                    "定時の報告を照合しました。\n\n| 項目 | 修正後 |\n| --- | --- |\n| 未返信 | DEMO-1 |\n\n"
                    "09:00 の回には、devel に反映済みで未返信の課題がありませんでした。",
                ),
                (
                    "lane-6",
                    "2026-01-01T15:40:00+00:00",
                    "2 件の結果です。\n\n## DEMO-1\n調査中です。\n\n## 帳票\ndevel へ反映しました。",
                ),
                (
                    "lane-7",
                    "2026-01-01T15:50:00+00:00",
                    "2 件の結果です。\n\n## DEMO-1\n原因を直しました。\n\ndevel へ反映しました。",
                ),
                (
                    "lane-8",
                    "2026-01-01T15:52:00+00:00",
                    "3 件の結果です。\n\n## DEMO-1\n### 原因\n設定です。\n### 結果\ndevel へ反映しました。",
                ),
                (
                    "lane-9",
                    "2026-01-01T15:54:00+00:00",
                    "DEMO-1 は devel に反映済みで、未対応の課題はありません。",
                ),
                (
                    "lane-10",
                    "2026-01-01T15:56:00+00:00",
                    "## DEMO-1\n調査中です。\n## DEMO-2\ndevel へ反映しました。",
                ),
                (
                    "triage-hourly",
                    "2026-01-01T16:00:00+00:00",
                    "example/server#7 を devel に反映しました。",
                ),
            )
        ]
        reply = subprocess.CompletedProcess(
            [], 0, json.dumps({"data": {
                "i0": {"viewerPermission": "WRITE", "issueOrPullRequest": issue},
                "i1": {"viewerPermission": "READ", "issueOrPullRequest": merged(
                    2, "2026-01-01T12:00:00Z", repo="outside/app", permission="READ")["source"]},
            }}), ""
        )
        with patch.object(
            implementation_evidence.subprocess, "run", return_value=reply
        ):
            found = implementation_evidence.collect(
                "DEMO-1",
                "https://github.com/example/server/issues/7 と outside/app#2 をお願いします。",
                [],
                datetime.fromisoformat(REQUEST_AT),
                reports,
                5,
            )
        self.assertEqual(
            [(row["source"], row["ref"]) for row in found["landings"]],
            [("pull_request", "example/server#8"), ("report", "lane-1"), ("report", "lane-7"),
             ("report", "lane-8"), ("report", "lane-9")],
        )
        self.assertEqual(
            found["items"],
            [{"ref": "example/server#7", "state": "OPEN", "title": "請求予定"}],
        )


if __name__ == "__main__":
    unittest.main()
