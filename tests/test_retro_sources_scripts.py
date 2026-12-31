from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
import io
import json
import os
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "orca-session-triage/scripts"
sys.path.insert(0, str(SCRIPTS))

import hourly_runs  # noqa: E402
import retro_evidence  # noqa: E402
import retro_sources  # noqa: E402
import scan_sessions  # noqa: E402

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 2)
HOURLY = "/tmp/triage-hourly"
UNREADABLE = "bbbbbbbb-0000-4000-8000-000000000004"
BROKEN_CODEX = "dddddddd-0000-4000-8000-000000000001"


def ms(hour: int, day: date = DAY) -> int:
    return int(datetime(day.year, day.month, day.day, hour, tzinfo=JST).timestamp() * 1000)


def utc(hour: int, day: date = DAY) -> str:
    return datetime(day.year, day.month, day.day, hour, tzinfo=JST).astimezone(timezone.utc).isoformat()


def executable(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)
    return str(path)


def claude_transcript(path: Path, first: str, last: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "user", "timestamp": first, "message": {"content": "Continue coordination"}},
            {"type": "assistant", "timestamp": last, "message": {"content": [{"type": "text", "text": "done"}]}}]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


class RetroSourcesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.home = root / "home"
        self.lead = root / "triage-lead"
        self.lead.mkdir()
        projects = self.home / ".claude/projects"
        hourly_dir = scan_sessions.claude_project_dir(projects, HOURLY)
        claude_transcript(hourly_dir / "aaaaaaaa-0000-4000-8000-000000000001.jsonl", utc(5), utc(5))
        claude_transcript(hourly_dir / "aaaaaaaa-0000-4000-8000-000000000002.jsonl", utc(22, date(2026, 12, 1)), utc(1))
        with (hourly_dir / "aaaaaaaa-0000-4000-8000-000000000002.jsonl").open("a") as stream:
            stream.write(json.dumps({"type": "assistant", "timestamp": utc(23, date(2026, 12, 1)),
                                     "message": {"content": [{"type": "text", "text": "late"}]}}) + "\n")
        rollouts = self.home / ".codex/sessions/2026/12/01"
        rollouts.mkdir(parents=True)
        (rollouts / f"rollout-2026-12-01T21-00-00-{BROKEN_CODEX}.jsonl").write_bytes(b'{"type": "session_meta", "payload": "\xff"}\n')
        claude_transcript(hourly_dir / "aaaaaaaa-0000-4000-8000-000000000003.jsonl", utc(20, date(2026, 12, 1)),
                          utc(21, date(2026, 12, 1)))
        lead_dir = scan_sessions.claude_project_dir(projects, str(self.lead))
        for name, first, last in (("bbbbbbbb-0000-4000-8000-000000000001", utc(9, date(2026, 11, 30)), utc(10)),
                                  ("bbbbbbbb-0000-4000-8000-000000000002", utc(9, date(2026, 11, 30)),
                                   utc(23, date(2026, 12, 1))),
                                  ("bbbbbbbb-0000-4000-8000-000000000003", utc(1, date(2026, 12, 3)),
                                   utc(2, date(2026, 12, 3)))):
            claude_transcript(lead_dir / f"{name}.jsonl", first, last)
        (lead_dir / f"{UNREADABLE}.jsonl").write_bytes(b'{"type": "user", "message": "\xff"}\n')
        written = ms(23, date(2026, 12, 3)) / 1000
        for path in lead_dir.iterdir():
            os.utime(path, (written, written))
        workspace = f"repo::{HOURLY}"
        runs = [
            *({"trigger": "scheduled", "status": status, "scheduledFor": ms(hour, date(2026, 12, 1)),
               "startedAt": ms(hour, date(2026, 12, 1)), "dispatchedAt": ms(hour, date(2026, 12, 1)),
               "workspaceId": workspace,
               "usage": {"provider": "claude", "providerSessionId": f"aaaaaaaa-0000-4000-8000-00000000000{n}"}}
              for hour, status, n in ((20, "completed", 3), (22, "dispatch_failed", 2))),
            {"trigger": "scheduled", "status": "completed", "scheduledFor": ms(21, date(2026, 12, 1)),
             "startedAt": ms(21, date(2026, 12, 1)), "workspaceId": workspace,
             "usage": {"provider": "codex", "providerSessionId": BROKEN_CODEX}},
            {"trigger": "scheduled", "status": "completed", "scheduledFor": ms(5), "startedAt": ms(5),
             "workspaceId": workspace,
             "usage": {"provider": "claude", "providerSessionId": "aaaaaaaa-0000-4000-8000-000000000001"}},
            {"trigger": "scheduled", "status": "completed", "scheduledFor": ms(6), "startedAt": ms(6),
             "workspaceId": workspace,
             "usage": {"provider": "claude", "providerSessionId": "cccccccc-0000-4000-8000-000000000001"}},
            {"trigger": "scheduled", "status": "dispatch_failed", "scheduledFor": ms(7), "startedAt": ms(7),
             "workspaceId": workspace},
            {"trigger": "scheduled", "status": "skipped_precheck", "scheduledFor": ms(8), "workspaceId": workspace},
            {"trigger": "manual", "status": "completed", "scheduledFor": ms(9), "workspaceId": workspace},
            {"trigger": "scheduled", "status": "dispatch_failed", "scheduledFor": ms(11), "startedAt": ms(11),
             "dispatchedAt": ms(11), "workspaceId": workspace},
            {"trigger": "scheduled", "status": "dispatched", "scheduledFor": ms(10), "startedAt": ms(10),
             "workspaceId": workspace,
             "usage": {"provider": "claude", "providerSessionId": "cccccccc-0000-4000-8000-000000000002"}},
            {"trigger": "scheduled", "status": "completed", "scheduledFor": ms(5, date(2026, 12, 3)),
             "workspaceId": workspace},
        ]
        other = f"repo::{HOURLY}-b"
        fixture = root / "orca.json"
        fixture.write_text(json.dumps({
            "automations": [{"id": "hourly", "prompt": "/orca-session-triage hourly", "workspaceId": workspace},
                            {"id": "hourly-b", "prompt": "/orca-session-triage hourly", "workspaceId": other},
                            {"id": "other", "prompt": "daily work log", "workspaceId": workspace}],
            "runs": {"hourly": [runs[::-1]],
                     "hourly-b": [[{"trigger": "scheduled", "status": "completed", "scheduledFor": ms(23, date(2026, 12, 1)),
                                    "createdAt": ms(6), "workspaceId": other}],
                                  [{"trigger": "scheduled", "status": "completed", "scheduledFor": ms(5),
                                    "createdAt": ms(5), "workspaceId": other}]]}}))
        self.orca = executable(root / "orca", f"""
import json, sys
data = json.load(open({str(fixture)!r}))
args = sys.argv[1:]
if args[:2] == ["automations", "list"]:
    print(json.dumps({{"ok": True, "result": {{"automations": data["automations"]}}}}))
elif args[:2] == ["automations", "runs"] and args[3] in data["runs"]:
    pages = data["runs"][args[3]]
    page = int(args[args.index("--cursor") + 1]) if "--cursor" in args else 0
    following = str(page + 1) if page + 1 < len(pages) else None
    print(json.dumps({{"ok": True, "result": {{"runs": pages[page], "nextCursor": following}}}}))
else:
    sys.exit(1)
""")
        self.reviews = root / "reviews.json"
        self.reviews.write_text("{}")
        self.adoption_submit = executable(root / "adoption-submit", f"""
import json, sys
review = json.load(open({str(self.reviews)!r})).get(sys.argv[2], {{}})
print(json.dumps({{"date": sys.argv[2], "sources": review.get("sources", []), "missing": review.get("missing", [])}}))
""")
        excluded = {"CODEX_HOME", "ADOPTION_TRIAGE_SCRIPT", "ADOPTION_TRIAGE_EVENTS", "ADOPTION_TRIAGE_IMPORTS"}
        environment = {key: value for key, value in os.environ.items() if key not in excluded}
        environment["HOME"] = str(self.home)
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_delayed_hourly_prompt_belongs_to_the_previous_run_only(self) -> None:
        workspace = str(Path(HOURLY).resolve())
        project = scan_sessions.claude_project_dir(self.home / ".claude/projects", workspace)
        project.mkdir(parents=True, exist_ok=True)
        for name, minute in (("reserved", 8), ("manual", 9), ("delayed", 10), ("later", 12)):
            (project / f"{name}.jsonl").write_text(json.dumps({
                "type": "user", "timestamp": f"{DAY}T08:{minute:02}:09+09:00",
                "message": {"content": "/orca-session-triage hourly"},
            }) + "\n")
        runs: list[dict] = [{"workspaceId": f"repo::{workspace}", "status": "completed", "startedAt": at}
                for at in (ms(9), ms(8) + 87000, ms(7))]
        runs.append({"workspaceId": f"repo::{workspace}", "status": "completed", "trigger": "manual",
                     "startedAt": ms(8) + 530000, "usage": {"providerSessionId": "manual"}})
        runs[2]["usage"] = {"providerSessionId": "reserved", "provider": "claude"}
        runs.append({"workspaceId": f"repo::{workspace}", "status": "skipped_precheck",
                     "startedAt": ms(8) + 540000})
        manual = runs[3]
        session = {"worktreeId": manual["workspaceId"], "providerSession": {
            "id": "manual", "transcriptPath": str(project / "manual.jsonl"),
        }}
        for source in ("run", "pane", "unknown"):
            if source == "pane":
                manual.pop("usage")
                manual["terminalPaneKey"] = "manual-pane"
            panes = {"manual-pane": session} if source == "pane" else {}
            with patch.object(retro_sources, "automation_history", return_value=runs), \
                    patch("orca_agent_status.pane_entries", return_value=panes):
                day = retro_sources.collect(DAY, orca=self.orca, adoption_submit=self.adoption_submit,
                                            lead=None, home=self.home, today=DAY)
            expected = "" if source == "unknown" else "delayed"
            self.assertEqual([row.session for row in day.sources], ["reserved", expected, ""], source)

    def test_matching_excludes_manual_runs_midnight_and_hidden_owners(self) -> None:
        workspace = str(Path(HOURLY).resolve())
        project = scan_sessions.claude_project_dir(self.home / ".claude/projects", workspace)
        project.mkdir(parents=True, exist_ok=True)
        midnight = ms(0, DAY + timedelta(days=1))
        runs: list[dict] = [{"workspaceId": f"repo::{workspace}", "status": "completed", "startedAt": at}
                            for at in (midnight + 4000, ms(23), ms(10), ms(9), ms(8))]
        runs[2]["trigger"] = "manual"
        runs[4]["usage"] = {"providerSessionId": "older"}
        for name, at in (("next", midnight + 1000), ("manual", ms(10) + 1000), ("older", ms(9) + 600000)):
            stamp = datetime.fromtimestamp(at / 1000, JST).isoformat()
            (project / f"{name}.jsonl").write_text(json.dumps({
                "type": "user", "timestamp": stamp, "message": {"content": "/orca-session-triage hourly"},
            }) + "\n")
        with patch.object(retro_sources, "automation_history", return_value=runs):
            day = retro_sources.collect(DAY, orca=self.orca, adoption_submit=self.adoption_submit,
                                        lead=None, home=self.home, today=DAY)
        self.assertEqual([row.session for row in day.sources], ["older", "", ""])
        with patch.object(hourly_runs.hourly_runtime, "scheduled_runs", return_value=runs[2:]), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(hourly_runs.main(["--workspace", workspace, "--limit", "1", "--json"]), 0)
        self.assertEqual([row["transcript"] for row in json.loads(out.getvalue())], [""])

    def test_failed_dispatch_does_not_own_a_prompt_before_an_identified_successor(self) -> None:
        workspace = str(Path(HOURLY).resolve())
        project = scan_sessions.claude_project_dir(self.home / ".claude/projects", workspace)
        project.mkdir(parents=True, exist_ok=True)
        (project / "late.jsonl").write_text(json.dumps({
            "type": "user", "timestamp": f"{DAY}T09:59:58+09:00",
            "message": {"content": "/orca-session-triage hourly"},
        }))
        base = {"workspaceId": f"repo::{workspace}", "status": "completed"}
        runs = [{**base, "startedAt": ms(10), "usage": {"providerSessionId": "next"}},
                {**base, "startedAt": ms(9), "status": "dispatch_failed"},
                {**base, "startedAt": ms(8)}]
        with patch.object(retro_sources, "automation_history", return_value=runs):
            day = retro_sources.collect(DAY, orca=self.orca, adoption_submit=self.adoption_submit,
                                        lead=None, home=self.home, today=DAY)
        self.assertEqual([row.session for row in day.sources], ["late", "next"])

    def run_cli(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = retro_sources.main(["--orca", self.orca, "--adoption-submit", self.adoption_submit,
                                       "--lead-workspace", str(self.lead), *args])
        return code, out.getvalue()

    def test_sources_lists_the_days_runs_and_lead_sessions_with_their_review_state(self) -> None:
        self.reviews.write_text(json.dumps({DAY.isoformat(): {
            "sources": ["hourly triage-hourly 2026-12-02 05:00"],
            "missing": ["hourly triage-hourly 2026-12-02 06:00: transcript removed"]}}))
        code, out = self.run_cli("sources", DAY.isoformat())
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual([(source["label"], bool(source["path"])) for source in report["sources"]], [
            ("hourly triage-hourly 2026-12-01 21:00", False),
            ("hourly triage-hourly 2026-12-01 22:00", True),
            ("hourly triage-hourly 2026-12-02 05:00", True),
            ("hourly triage-hourly 2026-12-02 06:00", False),
            ("hourly triage-hourly 2026-12-02 10:00", False),
            ("hourly triage-hourly 2026-12-02 11:00", False),
            ("hourly triage-hourly-b 2026-12-02 05:00", False),
            ("lead claude:bbbbbbbb-0000-4000-8000-000000000001", True),
            (f"lead claude:{UNREADABLE}", False),
        ])
        self.assertEqual(report["absent"],
                         {"hourly triage-hourly 2026-12-02 07:00": "dispatch_failed: no session started"})
        self.assertEqual(report["running"], [])
        self.assertEqual(json.loads(self.run_cli("--today", DAY.isoformat(), "sources", DAY.isoformat())[1])["running"],
                         ["hourly triage-hourly 2026-12-02 10:00"])
        self.assertEqual(report["unreviewed"], ["hourly triage-hourly 2026-12-01 21:00",
                                                "hourly triage-hourly 2026-12-01 22:00",
                                                "hourly triage-hourly 2026-12-02 10:00",
                                                "hourly triage-hourly 2026-12-02 11:00",
                                                "hourly triage-hourly-b 2026-12-02 05:00",
                                                "lead claude:bbbbbbbb-0000-4000-8000-000000000001",
                                                f"lead claude:{UNREADABLE}"])

    def test_due_names_dates_with_unreviewed_sources_from_since_and_exits_1_when_none(self) -> None:
        code, out = self.run_cli("--today", "2026-12-04", "due")
        self.assertEqual((code, out.splitlines()), (0, [
            "2026-12-02: 9 of 9 sources unreviewed", "2026-12-03: 4 of 4 sources unreviewed"]))
        unreadable = [f"lead claude:{UNREADABLE}: not UTF-8", "hourly triage-hourly 2026-12-01 21:00: not UTF-8"]
        self.reviews.write_text(json.dumps({
            "2026-12-02": {"sources": ["hourly triage-hourly 2026-12-01 22:00",
                                       "hourly triage-hourly 2026-12-02 05:00",
                                       "hourly triage-hourly 2026-12-02 06:00",
                                       "hourly triage-hourly 2026-12-02 10:00",
                                       "hourly triage-hourly 2026-12-02 11:00",
                                       "hourly triage-hourly-b 2026-12-02 05:00",
                                       "lead claude:bbbbbbbb-0000-4000-8000-000000000001"],
                           "missing": unreadable},
            "2026-12-03": {"sources": ["hourly triage-hourly 2026-12-03 05:00",
                                       "lead claude:bbbbbbbb-0000-4000-8000-000000000003"],
                           "missing": unreadable}}))
        code, out = self.run_cli("--today", "2026-12-04", "due")
        self.assertEqual(code, 1)
        self.assertEqual(self.run_cli("--today", "2026-12-04", "due", "--since", "2026-12-04")[0], 1)

    def test_due_lets_the_review_start_when_sources_cannot_be_read(self) -> None:
        locked = sqlite3.OperationalError("database is locked")
        with patch.object(retro_sources.hourly_state, "read", side_effect=locked), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(retro_sources.main(["--orca", self.orca, "--adoption-submit", self.adoption_submit,
                                                 "--today", "2026-12-04", "due"]), 0)
        self.orca = executable(Path(self.tmp.name) / "broken-orca", "import sys\nsys.exit(3)\n")
        self.assertEqual(self.run_cli("--today", "2026-12-04", "due")[0], 0)
        self.assertEqual(self.run_cli("sources", DAY.isoformat())[0], 2)

    def test_due_starts_review_for_effects_without_unreviewed_transcripts(self) -> None:
        ledger = self.home / ".agents/skills/adoption-triage/scripts/ledger.py"
        ledger.parent.mkdir(parents=True)
        executable(ledger, "import sys\n"
                   "assert sys.argv[1:] == ['effect-due', '--as-of', '2026-12-04']\n"
                   "print('{\"items\":[{}]}')\n")
        code, out = self.run_cli("--today", "2026-12-04", "due", "--since", "2026-12-04")
        self.assertEqual((code, out.strip()), (0, "effect reviews due: 1"))

    def test_due_uses_the_configured_ledger_and_storage_paths(self) -> None:
        ledger = self.home / "custom-ledger.py"
        events = self.home / "custom.jsonl"
        imports = self.home / "custom-imports"
        expected = ["--events", str(events), "--imports", str(imports), "effect-due", "--as-of", "2026-12-04"]
        executable(ledger, f"import sys\nassert sys.argv[1:] == {expected!r}\n"
                   "print('{\"items\":[{}]}')\n")
        with patch.dict(os.environ, {"ADOPTION_TRIAGE_SCRIPT": str(ledger), "ADOPTION_TRIAGE_EVENTS": str(events),
                                     "ADOPTION_TRIAGE_IMPORTS": str(imports)}):
            code, out = self.run_cli("--today", "2026-12-04", "due", "--since", "2026-12-04")
        self.assertEqual((code, out.strip()), (0, "effect reviews due: 1"))


class EvidenceDateTests(unittest.TestCase):
    def test_human_evidence_includes_queued_input_but_not_automated_entries(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            rows = [
                {"type": "user", "message": {"content": [{"type": "text", "text": "確認しました"}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "content": "tool output"}]}},
                {"type": "user", "isMeta": True, "message": {"content": "meta input"}},
                {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "human"},
                                                        "prompt": "先にこっちを見て"}},
                {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "automation"},
                                                        "prompt": "scheduled input"}},
                {"type": "queue-operation", "operation": "enqueue", "content": "未送信の入力"},
                {"type": "user", "message": {"content": "<local-command-stdout>Compacted</local-command-stdout>"}},
            ]
            path.write_text("".join(json.dumps({**row, "timestamp": f"2026-12-02T00:00:0{i}Z"}) + "\n"
                                    for i, row in enumerate(rows)))
            output = io.StringIO()
            with redirect_stdout(output):
                code = retro_evidence.main([str(path), "--provider", "claude", "--human", "--date", DAY.isoformat()])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["rows"], [
                {"line": 1, "at": "2026-12-02T09:00:00+09:00", "excerpt": "確認しました"},
                {"line": 4, "at": "2026-12-02T09:00:03+09:00", "excerpt": "先にこっちを見て"},
                {"line": 6, "at": "2026-12-02T09:00:05+09:00", "excerpt": "未送信の入力", "origin": "unconfirmed"},
            ])

    def test_codex_user_event_and_native_input_are_one_hit_across_pages(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "rollout.jsonl"
            message = "事実 " * 230 + "DEMO-22 を確認"
            event = {"type": "event_msg", "payload": {"type": "user_message", "message": message}}
            native = {"type": "response_item", "payload": {"type": "message", "role": "user",
                "content": [{"type": "input_text", "text": message}],
                "internal_chat_message_metadata_passthrough": {"content_item_metadata": [{"provenance": {"type": "user"}}]}}}
            path.write_text("".join(json.dumps({**row, "timestamp": f"2026-12-02T00:00:{second:02}Z"}) + "\n"
                                    for second, row in [(0, event), (1, native), (15, event)]))
            first = retro_evidence.evidence_page(path, "codex", terms=("DEMO-22",), limit=1, human=True)
            self.assertEqual([row["line"] for row in first["rows"]], [1])
            self.assertIn("DEMO-22", first["rows"][0]["excerpt"])
            second = retro_evidence.evidence_page(path, "codex", first["next"], terms=("DEMO-22",), human=True)
            self.assertEqual([row["line"] for row in second["rows"]], [3])

    def test_claude_shows_delivered_inputs_once_and_preserves_pending_occurrences(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            queued = {"type": "queue-operation", "operation": "enqueue", "content": "最初の指示"}
            user = {"type": "user", "message": {"content": "最初の指示"}}
            rows = [queued, queued, {"type": "queue-operation", "operation": "dequeue"}, user,
                    {**queued, "content": "二番目の指示"},
                    {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "human"},
                                                            "prompt": "二番目の指示"}}]
            path.write_text("".join(json.dumps({**row, "timestamp": f"2026-12-02T00:0{i}:00Z"}) + "\n"
                                    for i, row in enumerate(rows)))
            first = retro_evidence.evidence_page(path, "claude", human=True, limit=1)
            self.assertEqual([row["line"] for row in first["rows"]], [2])
            next_page = retro_evidence.evidence_page(path, "claude", first["next"], human=True)
            self.assertEqual([row["line"] for row in next_page["rows"]], [4, 6])

    def test_claude_shows_a_mid_turn_input_with_an_image_once(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            said = "[Image #1]\n公開を取り下げてください"
            queued = {"type": "queue-operation", "operation": "enqueue", "content": said}
            image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
            rows = [queued, {**queued, "operation": "remove", "reason": "absorbed_mid_turn"},
                    {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "human"},
                                                            "prompt": [{"type": "text", "text": said}, image]}},
                    queued, {"type": "user", "message": {"content": said}}]
            path.write_text("".join(json.dumps({**row, "timestamp": f"2026-12-02T00:0{i}:00Z"}) + "\n"
                                    for i, row in enumerate(rows)))
            page = retro_evidence.evidence_page(path, "claude", human=True)
            self.assertEqual([(row["line"], row["excerpt"]) for row in page["rows"]], [
                (3, "[Image #1] 公開を取り下げてください [画像 1 件]"), (5, "[Image #1] 公開を取り下げてください")])

    def test_date_keeps_only_records_written_on_that_jst_date(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.jsonl"
            rows = [(utc(23, date(2026, 12, 1)), "before failed"), (utc(0), "first failed"),
                    (utc(23), "last failed"), (utc(0, date(2026, 12, 3)), "after failed")]
            path.write_text("".join(json.dumps({"type": "assistant", "timestamp": at,
                                                "message": {"content": [{"type": "text", "text": text}]}}) + "\n"
                                    for at, text in rows))
            page = retro_evidence.evidence_page(path, "claude", day=DAY)
            self.assertEqual([row["excerpt"] for row in page["rows"]], ["first failed", "last failed"])


if __name__ == "__main__":
    unittest.main()
