"""Offline tests for orca-session-triage's stall_watch.py: which stopped lanes wake the lead, and once."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timedelta
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import ModuleType
from typing import Any
import unittest
from unittest.mock import Mock, patch

NO_BOARD_COMPONENT = tempfile.TemporaryDirectory(prefix="triage-tests-bin-")
os.environ["ORCA_BRIEFS_BIN"] = NO_BOARD_COMPONENT.name


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "orca-session-triage" / "scripts"
sys.path.insert(0, str(SCRIPTS))


def load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + ".py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


stall = load_script("stall_watch")
from transcript_cache import SummaryCache  # noqa: E402
NOW = datetime.fromisoformat("2026-11-16T10:45:00+09:00")
MAC_ZONE = patch.dict(os.environ, {"TZ": "Asia/Tokyo"})


def setUpModule() -> None:
    MAC_ZONE.start()
    time.tzset()


def tearDownModule() -> None:
    MAC_ZONE.stop()
    time.tzset()


def at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def report(entry_id: str, kind: str, when: str, text: str = "経過です。", handle: str = "") -> object:
    return stall.Report(entry_id, kind, at(when), text, handle)


def row(name: str, **fields: object) -> dict:
    return {"path": f"/w/app/{name}", "repo": "app", "terminals": [], "agents": [], "processes": [],
            "claude": None, "codex": [], "stop": None, **fields}


def claude(final_at: str, final_text: str = "経過を送りました。", **fields: object) -> dict:
    return {"transcript": None, "final_at": final_at, "final_text": final_text, **fields}


def codex(last_at: str, said: str = "経過を送りました。") -> list[dict]:
    return [{"last_assistant_at": last_at, "last_assistant": said, "last_role": "assistant"}]


class FakeProbe:
    def __init__(self, pr_states: dict[str, str] | None = None, origins: dict[str, str] | None = None,
                 reachable: bool = False) -> None:
        self.pr_states, self.origins, self.reachable = pr_states or {}, origins or {}, reachable

    def command(self, pid: int, saved: str) -> str:
        return saved

    def origin(self, path: str) -> str | None:
        return self.origins.get(path)

    def pr_state(self, slug: str, number: int) -> str | None:
        return self.pr_states.get(f"{slug}#{number}")

    def forge_reachable(self, path: str) -> bool | None:
        return self.reachable


class AntigravityLimitTests(unittest.TestCase):
    def test_antigravity_limit_replaces_an_idle_report(self) -> None:
        lane = row("agy", last_output_at=NOW.isoformat(),
                   stop={"kind": "usage_limit", "agent": "antigravity", "error": "Quota limit reached",
                         "tab": "term_a", "stopped_at": "2026-11-16T10:00:00+09:00"})
        records = stall.Records(reports_by_worktree={"agy": (report("abc", "info", "2026-11-16T08:00:00+09:00"),)})
        [signal] = stall.judge(lane, None, records, NOW, FakeProbe(), live=False)
        self.assertEqual(signal.signal, "api_error_turn")
        self.assertIn("利用上限", signal.reason)


def antigravity_conversation(home: Path, conversation: str, workspace: str, last_entry_at: str) -> None:
    root = home / ".gemini/antigravity-cli"
    logs = root / "brain" / conversation / ".system_generated/logs"
    logs.mkdir(parents=True)
    (logs / "transcript_full.jsonl").write_text(json.dumps(
        {"step_index": 0, "source": "MODEL", "type": "GENERIC", "status": "RUNNING", "created_at": last_entry_at}) + "\n")
    with closing(sqlite3.connect(root / "conversation_summaries.db")) as db, db:
        db.execute("create table if not exists conversation_summaries (conversation_id text, workspace_uris text,"
                   " parent_conversation_id text, nesting_depth integer, killed numeric)")
        db.execute("insert into conversation_summaries values (?, ?, '', 0, 0)",
                   (conversation, json.dumps([f"file://{workspace}"])))


class AntigravityActivityTests(unittest.TestCase):
    def test_a_working_antigravity_lane_gets_no_signal(self) -> None:
        lanes = [row(name, terminals=[{"handle": f"term_{name}", "agent": "antigravity"}])
                 for name in ("agy-recorded", "agy-on-screen", "agy-queued", "agy-stopped")]
        lanes.append(row("agy-unnamed-remote", environment="other-mac",
                         terminals=[{"handle": "term_agy-unnamed-remote", "agent": None}]))
        box = "─" * 40
        working = ["⣷  Running command... 9s", box, ">", box, "esc to cancel   auto · Gemini 4 Neon · high"]
        queued = ["⣷  Running command... 10s", "▸ 先に入っている待ち列 (alt+m to send immediately)", box, ">", box,
                  "  Press up to edit queued messages   auto · Gemini 4 Neon · high"]
        stopped = ["● 適用を終えました。中断するときは esc to cancel と表示されます。", box, ">", box, "? for shortcuts"]
        screens = {(None, "term_agy-on-screen"): {"source": "screen", "tail": ["● Bash(terraform apply)", *working]},
                   (None, "term_agy-queued"): {"source": "screen", "tail": queued},
                   (None, "term_agy-stopped"): {"source": "screen", "tail": stopped},
                   ("other-mac", "term_agy-unnamed-remote"): {"source": "screen", "tail": working}}
        records = stall.Records(reports_by_worktree={
            Path(lane["path"]).name: (report("r1", "info", "2026-11-16T07:00:00+09:00"),) for lane in lanes})
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            antigravity_conversation(home, "conversation-1", "/w/app/agy-recorded", "2026-11-16T01:30:00Z")
            stopped_worktree = home / "agy-stopped"
            stopped_worktree.mkdir()
            lanes[3]["path"] = str(stopped_worktree)

            def judged() -> dict[str, list[str]]:
                return {Path(lane["path"]).name: [item.signal for item in stall.judge(
                    lane, None, records, NOW, FakeProbe(), live=False)] for lane in stall.refreshed(lanes, NOW)}

            with patch.object(stall, "HOME", home), patch.multiple(
                stall.scan, running_claude_transcripts=lambda *args, **options: {}, claude_session_dirs=lambda: [],
                process_table=lambda: {}, expand_roots=lambda roots: [], worktree_processes=lambda *args: {},
                read_screens=lambda orca, tabs: {key: screens[key] for tab in tabs
                                                 if (key := (tab["_environment"], tab["handle"])) in screens},
            ):
                signals = judged()
                stopped_worktree.rmdir()
                self.assertEqual(judged()["agy-stopped"], [])

        self.assertEqual(signals, {"agy-recorded": [], "agy-on-screen": [], "agy-queued": [],
                                   "agy-stopped": ["idle_after_report"],
                                   "agy-unnamed-remote": []})


class TimedWaitTests(unittest.TestCase):
    def test_a_wait_on_a_time_of_day_is_left_alone_until_that_time(self) -> None:
        lane = row("deploy-slot", claude=claude("2026-12-21T22:00:00+09:00"))
        verdict = {"class": "blocked", "waits_on": "本番配備の承認枠（2026-12-22 18:30〜19:00 JST）"}
        records = stall.Records(reports_by_worktree={
            "deploy-slot": (report("r1", "info", "2026-12-21T21:59:00+09:00"),)})

        def signals(now: str) -> list[str]:
            return [item.signal for item in stall.judge(lane, verdict, records, at(now), FakeProbe(), live=False)]

        self.assertEqual(signals("2026-12-22T07:08:00+09:00"), [])
        self.assertEqual(signals("2026-12-22T18:31:00+09:00"), ["wait_resolved", "idle_after_report"])


class CompletedCodexWorkTests(unittest.TestCase):
    def test_missing_report_shows_merged_pr_and_answered_ask_when_tab_is_absent(self) -> None:
        started, ended = "2026-11-16T10:04:00+09:00", "2026-11-16T10:19:00+09:00"
        lane = row("lane", codex=[{"interactive_tui": True, "turn_started_at": started,
                                  "completed_turn": {"turn_id": "fix", "started_at": started, "completed_at": ended}}],
                   linked_pr={"url": "https://github.com/example/app/pull/7", "state": "MERGED", "merged_at": started},
                   git={"branch": "fix", "github": "example/app", "tracked_dirty": 1})
        ask = stall.Report("abcdefgh-1234", "ask", at(started), "確認をお願いします", "", questions=1, repo="app")
        answer = stall.Answer(at("2026-11-16T10:10:00+09:00"), "send", "確認済み")
        records = stall.Records(reports_by_worktree={"lane": (ask,)}, answers_by_ask={f"{ask.id}:1": (answer,)})
        [signal] = stall.judge(lane, None, records, NOW, FakeProbe(), live=False)
        self.assertEqual(signal.signal, "work_report_missing")
        for fragment in ("MERGED 11/16 10:04", "abcdefgh", "回答済み 11/16 10:10", "確認済み", "エージェントのタブなし"):
            self.assertIn(fragment, signal.reason)
        withdrawn = stall.Answer(at("2026-11-16T10:12:00+09:00"), stall.WITHDRAWN)
        for ask, answers, label in (
            (ask, {ask.id: (withdrawn,)}, "取り下げ済み"),
            (ask, {ask.id: (withdrawn, replace(answer, at=at("2026-11-16T10:14:00+09:00")))}, "取り下げ済み"),
            (replace(ask, questions=2), {f"{ask.id}:1": (answer,), f"{ask.id}:2": (withdrawn,)}, "回答1件・取り下げ1件"),
        ):
            changed = replace(records, reports_by_worktree={"lane": (ask,)}, answers_by_ask=answers)
            [signal] = stall.judge(lane, None, changed, NOW, FakeProbe(), live=False)
            self.assertIn(label, signal.reason)

    def test_latest_ordinary_turn_requires_a_same_lane_completion_receipt(self) -> None:
        started, ended = "2026-11-16T10:04:00+09:00", "2026-11-16T10:19:00+09:00"
        with tempfile.TemporaryDirectory() as tmp:
            rollout = Path(tmp) / "rollout.jsonl"
            events = [
                {"type": "session_meta", "payload": {"cwd": "/w/app/lane", "source": "cli", "originator": "codex-tui"}},
                {"type": "event_msg", "timestamp": started,
                 "payload": {"type": "task_started", "turn_id": "implementation"}},
                {"type": "event_msg", "timestamp": ended,
                 "payload": {"type": "task_complete", "turn_id": "implementation", "last_agent_message": "Tested."}},
            ]
            rollout.write_text("".join(json.dumps(event) + "\n" for event in events))
            _, summary = stall.scan.summarize_rollout(rollout)
            lane = row("lane", codex=[summary], agents=[{"type": "codex", "state": "done"}],
                       terminals=[{"handle": "term_lane"}],
                       git={"branch": "fix", "github": "org/app", "tracked_dirty": 2})
            previous = report("spec", "done", "2026-11-16T09:25:00+09:00")
            info_only = report("info", "info", "2026-11-16T10:18:30+09:00")
            other_repo = stall.Report("other", "done", at(ended), "完了", "", repo="other")
            records = stall.Records(reports_by_worktree={"lane": (previous, info_only, other_repo)})
            [signal] = stall.judge(lane, None, records, NOW, FakeProbe(), live=False)
            self.assertEqual(signal.signal, "work_report_missing")
            self.assertIn("implementation", signal.fingerprint)
            self.assertIn("PR", signal.reason)
            on_hold = replace(records, held_handles=frozenset({"term_lane"}))
            self.assertEqual(stall.judge(lane, None, on_hold, NOW, FakeProbe(), live=False), [])
            done = stall.Report("implementation", "done", at(ended), "実装と確認が完了", "", repo="app")
            recorded = replace(records, reports_by_worktree={"lane": (previous, info_only, done)})
            self.assertEqual(stall.judge(lane, None, recorded, NOW, FakeProbe(), live=False), [])

            events.append({"type": "event_msg", "timestamp": "2026-11-16T10:35:00+09:00",
                           "payload": {"type": "task_started", "turn_id": "followup"}})
            rollout.write_text("".join(json.dumps(event) + "\n" for event in events))
            _, resumed = stall.scan.summarize_rollout(rollout)
            self.assertEqual(stall.judge({**lane, "codex": [resumed]}, None, records, NOW, FakeProbe(), live=False), [])

    def test_done_without_pr_is_valid_only_when_pr_is_not_requested(self) -> None:
        started, ended = "2026-11-16T10:04:00+09:00", "2026-11-16T10:19:00+09:00"
        session = {"interactive_tui": True, "turn_started_at": started,
                   "completed_turn": {"turn_id": "fix", "started_at": started, "completed_at": ended},
                   "last_user": "現在のブランチへのコミットまで実施し、証跡を報告してください。"}
        lane = row("lane", codex=[session],
                   git={"branch": "fix", "github": "org/app", "tracked_dirty": 0, "head_at": ended})
        text = "コミットを作成しました。\n- 継続 org/app#71（PR 作成と統合）"
        done = stall.Report("commit", "done", at(ended), text, "", repo="app")
        records = stall.Records(reports_by_worktree={"lane": (done,)})
        self.assertEqual(stall.judge(lane, None, records, NOW, FakeProbe(), live=False), [])

        session["last_user"] = "修正し、PRを作成してください。"
        [signal] = stall.judge(lane, None, records, NOW, FakeProbe(), live=False)
        self.assertIn("依頼された PR", signal.reason)
        pr_report = replace(done, text="PR を作成しました。 https://github.com/org/app/pull/2")
        reported = replace(records, reports_by_worktree={"lane": (pr_report,)})
        self.assertEqual(stall.judge(lane, None, reported, NOW, FakeProbe(), live=False), [])


LOOP = ("/bin/zsh -c until s=$(gh pr checks 3690 --json name,bucket | grep -v '^\\[') && [ -z \"$s\" ]; "
        "do sleep 30; done")


def morning() -> tuple[list[tuple[dict, dict | None]], Any]:
    """The shapes of the lanes found stopped on the morning of 2026-11-16, renamed."""
    lanes: list[tuple[dict, dict | None]] = [
        (row("watch-loop", claude=claude("2026-11-11T03:29:38Z"), processes=[
            {"pid": 2779, "parent": 1, "command": LOOP, "elapsed": 425227.0, "cpu": 8.3, "still_since": None,
             "closed": []},
            {"pid": 54607, "parent": 2779, "command": "sleep 30", "elapsed": 12.0, "cpu": 0.0, "still_since": None,
             "closed": []}]), None),
        (row("answer-left", claude=claude("2026-11-15T19:22:23+09:00")), None),
        (row("answer-elsewhere", claude=claude("2026-11-14T16:34:16+09:00")),
         {"class": "in_progress", "next_step": "再発防止の issue を起こす"}),
        (row("mac-wait", claude=claude("2026-11-13T08:47:04+09:00")),
         {"class": "blocked", "waits_on": "MBP16 への SSH 到達(ネットワーク)"}),
        (row("morning-info", codex=codex("2026-11-15T09:26:10Z")), {"class": "blocked", "waits_on": "今夜の full run"}),
        (row("morning-screen", claude=claude("2026-11-15T19:11:51+09:00",
                                             "明朝の確かめは、手順書のとおりに進めます。")), None),
        (row("named-in-readme", claude=claude("2026-11-14T23:50:25+09:00")),
         {"class": "blocked", "waits_on": "取り込みの担当"}),
        (row("done-promise", codex=codex("2026-11-15T07:51:43Z")), None),
        (row("dated-wait", claude=claude("2026-11-10T18:50:26+09:00")),
         {"class": "blocked", "waits_on": "起票者の確認、11/16 の本番移行"}),
        (row("forge-wait", claude=claude("2026-11-10T21:38:32+09:00")),
         {"class": "blocked", "waits_on": "git.example.org の復旧(push 先)"}),
        (row("person-answer", claude=claude("2026-11-05T17:50:33+09:00"),
             stop={"kind": "usage_limit", "action": "wait", "agent": "claude", "error": "weekly limit",
                   "resets": "Nov 7"}), {"class": "blocked", "waits_on": "三浦さん（直接の問い合わせ）"}),
        (row("own-question", agents=[{"state": "done"}], comment="要判断: Q4 の取り込み方"),
         {"class": "waiting", "question": "Q4"}),
        (row("automation", codex=codex("2026-11-15T07:17:07Z"), automation_workspaces=["接続確認"]),
         {"class": "blocked", "waits_on": "Forgejo の復旧"}),
        (row("held", terminals=[{"handle": "term_held"}], claude=claude("2026-11-15T19:15:56+09:00")),
         {"class": "blocked", "waits_on": "指揮の解除"}),
        (row("watching", claude=claude("2026-11-16T00:04:58+09:00"), processes=[
            {"pid": 900, "parent": 1, "command": "python3 watch_prs.py 306 767", "elapsed": 38000.0, "cpu": 4.0,
             "still_since": None, "closed": []}]), {"class": "blocked", "waits_on": "reviewer の review"}),
        (row("reviewer-wait", agents=[{"state": "done"}]), {"class": "blocked", "waits_on": "相手の回答"}),
        (row("monitor", claude=claude("2026-11-16T10:00:36+09:00")), {"class": "blocked", "waits_on": "review"}),
        (row("api-error", claude=claude("2026-11-15T20:43:27+09:00"),
             stop={"kind": "connection", "action": "wake", "agent": "claude",
                   "error": "API Error: getaddrinfo ENOTFOUND api.anthropic.com", "resets": None}),
         {"class": "blocked", "waits_on": "reviewer の PR #52 の review"}),
    ]
    records = stall.Records(
        reports_by_worktree={
            "watch-loop": (report("r1", "done", "2026-11-13T13:13:06+09:00", "投稿と起票を終えました。"),),
            "answer-left": (report("ask-left-0001", "ask", "2026-11-15T19:22:08+09:00", "台帳に記録してください。",
                                   "term_left"),),
            "answer-elsewhere": (report("r3", "info", "2026-11-14T16:19:41+09:00", "記録を直しました。"),),
            "mac-wait": (report("r4", "info", "2026-11-13T08:46:59+09:00", "MBP16 は今回も届かず、未反映です。"),),
            "morning-info": (report("r5", "info", "2026-11-15T18:26:01+09:00",
                                    "今夜の待機を終え、再照合と 2 件の補正を11/16の朝に行います。"),),
            "morning-screen": (report("r6", "info", "2026-11-15T18:01:27+09:00", "写しを消しました。"),),
            "named-in-readme": (report("r7", "info", "2026-11-14T19:14:59+09:00", "確かめを用意しました。"),),
            "done-promise": (report("r8", "done", "2026-11-15T16:51:43+09:00",
                                    "追加の変更は、明日午前の結果に再び当たった場合に行います。"),),
            "dated-wait": (report("r9", "done", "2026-11-10T18:41:43+09:00", "返信を投稿しました。"),),
            "forge-wait": (report("r10", "done", "2026-11-10T21:38:26+09:00", "deploy しました。"),),
            "person-answer": (report("r11", "done", "2026-10-29T14:55:40+09:00", "下書きを直しました。"),),
            "own-question": (report("r12", "info", "2026-11-13T15:32:44+09:00", "Q4 の回答待ちです。"),),
            "automation": (report("r13", "info", "2026-11-15T16:16:58+09:00",
                                  "18:00以降もつながらなければ、info を一度送ります。"),),
            "held": (report("r14", "done", "2026-11-14T23:50:07+09:00", "結びました。"),),
            "watching": (report("r15", "info", "2026-11-16T00:04:55+09:00", "まだ review がありません。"),),
            "reviewer-wait": (report("r16", "done", "2026-11-13T15:13:06+09:00", "控えを取り直しました。"),),
            "monitor": (report("r17", "info", "2026-11-13T13:13:08+09:00", "タスクを作りました。"),),
            "api-error": (report("r18", "info", "2026-11-12T13:44:32+09:00", "review がまだ付いていません。"),),
        },
        answers_by_ask={"ask-left-0001": (stall.Answer(at("2026-11-15T19:22:52+09:00"), "inbox_read.py answered"),)},
        sends_by_handle={"term_left": (at("2026-11-15T18:58:59+09:00"),)},
        held_handles=frozenset({"term_held"}),
        done_at_by_worktree={"own-question": at("2026-11-13T15:33:41+09:00"),
                    "reviewer-wait": at("2026-11-13T15:15:00+09:00")},
        reached_environments=frozenset({"macbook-pro-16"}), environment_by_alias={"mbp16": "macbook-pro-16"})
    return lanes, records


class MorningLanesTests(unittest.TestCase):
    def test_a_workers_own_answer_or_later_report_suppresses_the_delivery_signal(self) -> None:
        lanes, records = morning()
        lane, verdict = next((lane, verdict) for lane, verdict in lanes if lane["path"].endswith("/answer-left"))
        ask = records.reports_by_worktree["answer-left"][0]
        original = records.answers_by_ask[ask.id][0]
        own_answer = replace(original, how="triage-notify --answered", sender_worktree=lane["path"])
        own = replace(records, answers_by_ask={ask.id: (own_answer,)})
        progress = report("progress", "ask", (original.at + timedelta(minutes=1)).isoformat(),
                          "別の質問", ask.handle)
        moved = replace(records, reports_by_worktree={"answer-left": (ask, progress)})
        for seen in (own, moved):
            signals = [item.signal for item in stall.judge(lane, verdict, seen, NOW, FakeProbe(), live=False)]
            self.assertNotIn("answer_undelivered", signals)

    def signals(self, probe: FakeProbe) -> dict[str, set[str]]:
        lanes, records = morning()
        found: dict[str, set[str]] = {}
        for lane, verdict in lanes:
            for item in stall.judge(lane, verdict, records, NOW, probe, live=False):
                found.setdefault(Path(lane["path"]).name, set()).add(item.signal)
        return found

    def test_each_lane_that_needs_a_hand_gets_its_signal_and_the_waiting_ones_none(self) -> None:
        probe = FakeProbe({"acme/app#3690": "MERGED"},
                          {"/w/app/watch-loop": "https://github.com/acme/app.git",
                           "/w/app/forge-wait": "https://git.example.org/me/app.git"})

        self.assertEqual(self.signals(probe), {
            "watch-loop": {"watcher_outlived"},
            "answer-left": {"answer_undelivered", "idle_after_report"},
            "answer-elsewhere": {"idle_after_report"},
            "mac-wait": {"wait_resolved", "idle_after_report"},
            "morning-info": {"promise_unscheduled", "idle_after_report"},
            "morning-screen": {"promise_unscheduled", "idle_after_report"},
            "named-in-readme": {"idle_after_report"},
            "done-promise": {"promise_unscheduled"},
            "dated-wait": {"wait_resolved"},
            "api-error": {"api_error_turn", "idle_after_report"},
        })

    def test_an_open_handoff_naming_the_lane_by_its_worktree_name_keeps_its_promise(self) -> None:
        lanes, records = morning()
        lane, verdict = next((lane, verdict) for lane, verdict in lanes if lane["path"].endswith("/morning-info"))
        kept = replace(records, open_handoff_names=frozenset({"morning-info"}))

        self.assertEqual(stall.judge(lane, verdict, kept, NOW, FakeProbe(), live=False), [])

    def test_a_codex_request_answered_later_in_chat_does_not_explain_the_quiet(self) -> None:
        lanes, records = morning()
        lane, _ = next((lane, verdict) for lane, verdict in lanes if lane["path"].endswith("/answer-elsewhere"))
        lane = {**lane, "claude": None,
                "codex": [{**codex("2026-11-14T07:34:16Z")[0],
                           "pending_requests": [{"answered_in_chat_later": True}]}]}

        self.assertEqual([item.signal for item in stall.judge(lane, None, records, NOW, FakeProbe(), live=False)],
                         ["idle_after_report"])

    def test_an_hourly_handoff_the_lead_answered_is_read_by_the_next_run_not_sent(self) -> None:
        _, records = morning()
        hourly = row("triage-hourly", repo="orca", terminals=[{"handle": "term_hourly"}],
                     automation_workspaces=["session triage"], claude=claude("2026-11-16T09:50:00+09:00"))
        handoff = report("handoff-0001", "ask", "2026-11-16T09:42:41+09:00",
                         "09:00 の定時のタブからです。\n\n## 指揮の番\n\n1. 再レビューを回してください。\n\n"
                         "—— 送る直前に道具が足した事実 ——\n走査の開始後に届いた報告: 0 件（なし）", "term_hourly")
        answered = replace(
            records, reports_by_worktree={**records.reports_by_worktree, "triage-hourly": (handoff,)},
            answers_by_ask={**records.answers_by_ask,
                            "handoff-0001": (stall.Answer(at("2026-11-16T10:13:00+09:00"), "inbox_read.py answered"),)})

        self.assertEqual(stall.judge(hourly, None, answered, NOW, FakeProbe(), live=False), [])

    def test_an_ask_the_hourly_workspace_relayed_has_no_answer_to_deliver(self) -> None:
        _, records = morning()
        hourly = row("triage-hourly", repo="orca", terminals=[{"handle": "term_hourly"}],
                     automation_workspaces=["session triage"], claude=claude("2026-11-16T09:50:00+09:00"))
        handoff = report("handoff-0001", "ask", "2026-11-16T08:42:41+09:00",
                         "08:00 の定時のタブからです。\n\n—— 送る直前に道具が足した事実 ——", "term_hourly")
        relay = report("relay-0001", "ask", "2026-11-16T09:42:41+09:00",
                       "09:00 の定時のタブから、担当への伝達の依頼です。", "term_hourly")
        answered = replace(
            records, reports_by_worktree={**records.reports_by_worktree, "triage-hourly": (handoff, relay)},
            answers_by_ask={**records.answers_by_ask,
                            "relay-0001": (stall.Answer(at("2026-11-16T10:13:00+09:00"), "inbox_read.py answered"),)})

        self.assertEqual(stall.judge(hourly, None, answered, NOW, FakeProbe(), live=False), [])
        for lane, reports in (({**hourly, "automation_workspaces": []}, (handoff, relay)), (hourly, (relay,))):
            with self.subTest(automations=lane["automation_workspaces"]):
                other = replace(answered, reports_by_worktree={"triage-hourly": reports})
                self.assertEqual(["answer_undelivered"],
                                 [item.signal for item in stall.judge(lane, None, other, NOW, FakeProbe(), live=False)])

    def test_an_ask_with_a_question_still_unanswered_is_still_waiting(self) -> None:
        lanes, records = morning()
        lane, _ = next((lane, verdict) for lane, verdict in lanes if lane["path"].endswith("/answer-left"))
        two_questions = replace(records, reports_by_worktree={
            "answer-left": (replace(records.reports_by_worktree["answer-left"][0], questions=2),)},
            answers_by_ask={"ask-left-0001:1": records.answers_by_ask["ask-left-0001"]})

        self.assertEqual(stall.judge(lane, None, two_questions, NOW, FakeProbe(), live=False), [])

    def test_a_lane_whose_earlier_ask_is_still_open_is_waiting_not_idle(self) -> None:
        lanes, records = morning()
        lane, verdict = next((lane, verdict) for lane, verdict in lanes if lane["path"].endswith("/answer-elsewhere"))
        asked_first = replace(records, reports_by_worktree={**records.reports_by_worktree, "answer-elsewhere": (
            report("ask-open-0001", "ask", "2026-11-14T16:10:00+09:00", "どちらで進めますか。"),
            *records.reports_by_worktree["answer-elsewhere"])})

        self.assertEqual(stall.judge(lane, verdict, asked_first, NOW, FakeProbe(), live=False), [])

    def test_news_after_a_done_is_not_abandoned_work_unless_the_lane_was_told_more(self) -> None:
        done, told, news = (f"2026-11-16T0{hour}:00:00+09:00" for hour in (5, 6, 7))
        records = stall.Records(reports_by_worktree={"lane": (
            report("done-0001", "done", done, handle="term"), report("info-0001", "info", news, handle="term"))})
        lane = row("lane", claude=claude(news), terminals=[{"handle": "term"}])

        def signals(lane: dict, records: object) -> list[str]:
            return [item.signal for item in stall.judge(lane, None, records, NOW, FakeProbe(), live=False)]

        self.assertEqual(signals(lane, records), [])
        self.assertEqual(signals(lane, replace(records, sends_by_handle={"term": (at(told),)})), ["idle_after_report"])
        self.assertEqual(signals({**lane, "claude": claude(news, last_user_at=told)}, records), ["idle_after_report"])
        only_news = replace(records, reports_by_worktree={"lane": records.reports_by_worktree["lane"][1:]})
        self.assertEqual(signals(lane, only_news), ["idle_after_report"])
        self.assertEqual(signals({**lane, "removed": True}, only_news), [])
        self.assertEqual(signals({**lane, "queued_input": [{"text": "続けてください"}]}, records), ["idle_after_report"])
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "session.jsonl"
            transcript.write_text(json.dumps({"type": "queue-operation", "operation": "enqueue", "timestamp": news,
                                              "content": "続けてください"}))
            self.assertEqual(signals({**lane, "queued_input": [], "claude": claude(news, transcript=str(transcript))},
                                     records), ["idle_after_report"])
        other = replace(records, reports_by_worktree={"lane": (
            replace(records.reports_by_worktree["lane"][0], repo="other"), records.reports_by_worktree["lane"][1])})
        self.assertEqual(signals({**lane, "repo": "app"}, other), ["idle_after_report"])
        namesake = replace(records, reports_by_worktree={"lane": (
            records.reports_by_worktree["lane"][1],
            replace(records.reports_by_worktree["lane"][0], at=at("2026-11-16T07:05:00+09:00"), repo="other"))})
        self.assertEqual(signals(lane, namesake), ["idle_after_report"])
        away = replace(records, reports_by_worktree={"lane": (
            replace(records.reports_by_worktree["lane"][0], host="other-mac", handle="closed"),
            replace(records.reports_by_worktree["lane"][1], host="other-mac"))})
        self.assertEqual(signals({**lane, "environment": "other-mac"}, away), [])

    def test_the_same_lane_name_on_another_mac_is_a_different_work(self) -> None:
        lanes, records = morning()
        lane, verdict = next((lane, verdict) for lane, verdict in lanes if lane["path"].endswith("/dated-wait"))
        here = stall.judge(lane, verdict, records, NOW, FakeProbe(), live=False)
        there = stall.judge({**lane, "environment": "mac-two"}, verdict, records, NOW, FakeProbe(), live=False)

        self.assertNotEqual({stall.key_of(asdict(item)) for item in here}, {stall.key_of(asdict(item)) for item in there})

    def test_a_forge_wait_signals_once_the_forge_answers(self) -> None:
        probe = FakeProbe(origins={"/w/app/forge-wait": "https://git.example.org/me/app.git"}, reachable=True)

        self.assertEqual(self.signals(probe)["forge-wait"], {"wait_resolved"})


class PromiseTests(unittest.TestCase):
    def test_deadlines_references_and_times_already_past_are_not_promises(self) -> None:
        said = at("2026-11-15T15:09:00+09:00")
        for sentence in ("書き込みは 14:48 に終え、これから merge します。",
                         "11/16 までに作り、検証環境で確かめます。",
                         "直す変更を 11/16 より前に入れ、検証環境で確かめます。",
                         "11/14 と同じ流し方で確かめを進めます。",
                         "取込は、手順 3/4 の入れ替えの前に流します。"):
            with self.subTest(sentence):
                self.assertIsNone(stall.promise_due(sentence, said))

    def test_a_promised_time_falls_due_in_the_mac_zone(self) -> None:
        said = at("2026-11-15T18:26:00+09:00")

        self.assertEqual(stall.promise_due("再照合と 2 件の補正を11/16の朝に行います。", said),
                         at("2026-11-16T09:00:00+09:00"))
        self.assertEqual(stall.promise_due("差が小さいので、18:30 に登録します。", said),
                         at("2026-11-15T18:30:00+09:00"))
        self.assertEqual(stall.promise_due("明日 18:30 に確認します。", said), at("2026-11-16T18:30:00+09:00"))
        self.assertEqual(stall.promise_due("11/16 7:30 から流します。", said), at("2026-11-16T07:30:00+09:00"))


def utc(minutes_before_now: int) -> str:
    return (NOW - timedelta(minutes=minutes_before_now)).astimezone(stall.timezone.utc).isoformat().replace("+00:00", "Z")


def claude_call(minutes_before_now: int, command: str = "sed -n 1,80p app/view.py", failed: bool = False) -> list[dict]:
    use = f"toolu_{minutes_before_now}_{abs(hash(command)) % 1000}"
    return [{"type": "assistant", "timestamp": utc(minutes_before_now), "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": use, "name": "Bash", "input": {"command": command}}]}},
            {"type": "user", "timestamp": utc(minutes_before_now), "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": use, "content": "…", "is_error": failed}]}}]


def codex_call(minutes_before_now: int, command: str = "sed -n 1,80p app/view.py", exit_code: int = 0) -> list[dict]:
    call = f"call_{minutes_before_now}_{abs(hash(command)) % 1000}"
    return [{"timestamp": utc(minutes_before_now), "type": "response_item", "payload": {
                "type": "custom_tool_call", "call_id": call, "name": "exec",
                "input": f"text(await tools.exec_command({{cmd:{json.dumps(command)}}}));"}},
            {"timestamp": utc(minutes_before_now), "type": "response_item", "payload": {
                "type": "custom_tool_call_output", "call_id": call,
                "output": f'[{{"type":"input_text","text":"{{\\"exit_code\\":{exit_code},\\"output\\":\\"…\\"}}"}}]'}}]


class BusyWithoutProgressTests(unittest.TestCase):
    """A lane that keeps calling tools with no report, commit, push, PR, or word from anyone (pstack's orchestrate)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def lane(self, agent: str, entries: list[dict]) -> dict:
        path = self.dir / f"{agent}.jsonl"
        in_order = sorted(entries, key=lambda entry: entry["timestamp"])
        path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in in_order), encoding="utf-8")
        if agent == "claude":
            return row("busy", claude=claude(utc(1), "", transcript=str(path)))
        return row("busy", codex=[{"rollout": str(path), "last_assistant_at": utc(1), "last_assistant": "",
                                   "last_role": "assistant"}])

    def signals(self, lane: dict, records: object = None, now: datetime = NOW) -> list[tuple[str, str]]:
        return [(item.signal, item.fingerprint)
                for item in stall.judge(lane, None, records or stall.Records(), now, FakeProbe(), live=False)]

    def test_a_lane_calling_tools_for_ninety_minutes_with_nothing_to_show_wakes_the_lead_once(self) -> None:
        for agent, call in (("claude", claude_call), ("codex", codex_call)):
            with self.subTest(agent):
                busy = [entry for minutes in range(104, 0, -1) for entry in call(minutes)]
                first = self.signals(self.lane(agent, busy))
                later = self.signals(self.lane(agent, busy + [e for m in range(-1, -15, -1) for e in call(m)]),
                                     now=NOW + timedelta(minutes=15))

                self.assertEqual([signal for signal, _ in first], ["busy_without_progress"])
                self.assertEqual(later, first)

    def test_a_commit_push_report_or_typed_word_within_the_ninety_minutes_is_progress(self) -> None:
        busy = [entry for minutes in range(104, 0, -1) for entry in claude_call(minutes)]
        codex_busy = [entry for minutes in range(104, 0, -1) for entry in codex_call(minutes)]
        typed = {"type": "user", "timestamp": utc(45), "message": {"role": "user", "content": "その方針で進めてください"}}
        reported = stall.Records(reports_by_worktree={
            "busy": (report("r1", "info", (NOW - timedelta(minutes=45)).isoformat()),)})
        for name, agent, entries, records in (
                ("commit in another repo", "claude", busy + claude_call(45, "git -C ../tools commit -m 'fix: retry'"), None),
                ("codex push", "codex", codex_busy + codex_call(45, "git push"), None),
                ("report", "claude", busy, reported),
                ("typed word", "claude", busy + [typed], None)):
            with self.subTest(name):
                self.assertEqual(self.signals(self.lane(agent, entries), records), [])
        for name, agent, entries in (("failed push", "claude", busy + claude_call(45, "git push", failed=True)),
                                     ("failed codex push", "codex", codex_busy + codex_call(45, "git push", 1))):
            with self.subTest(name):
                self.assertEqual([signal for signal, _ in self.signals(self.lane(agent, entries))],
                                 ["busy_without_progress"])

    def test_a_codex_lane_calling_tools_without_a_word_for_forty_minutes_is_judged_in_a_live_run(self) -> None:
        lane = self.lane("codex", [entry for minutes in range(104, 0, -1) for entry in codex_call(minutes)])
        silent = {**lane, "codex": [{**lane["codex"][0], "last_assistant_at": utc(40)}]}

        self.assertEqual([item.signal for item in stall.judge(silent, None, stall.Records(), NOW, FakeProbe())],
                         ["busy_without_progress"])

    def test_a_lane_whose_tool_calls_mostly_fail_is_moved_to_the_other_agent(self) -> None:
        for agent, call, other in (("claude", lambda m: claude_call(m, failed=m % 3 > 0), "Codex"),
                                   ("codex", lambda m: codex_call(m, exit_code=int(m % 3 > 0)), "Claude")):
            with self.subTest(agent):
                found = stall.judge(self.lane(agent, [e for m in range(104, 0, -1) for e in call(m)]), None,
                                    stall.Records(), NOW, FakeProbe(), live=False)

                self.assertEqual([item.signal for item in found], ["busy_without_progress"])
                self.assertIn(f"立て直し（1 回目）: 道具のエラー。画面で同じ道具の失敗が続いていれば {other} の担当に移す",
                              found[0].reason)

    def test_a_lane_waking_every_twenty_minutes_to_check_its_pr_is_waiting_not_busy(self) -> None:
        polling = [entry for minutes in range(185, 0, -20) for entry in claude_call(minutes, "watch_prs.py --once 52")]

        self.assertEqual(self.signals(self.lane("claude", polling)), [])


class RecoveryTests(unittest.TestCase):
    def test_refresh_reads_only_rollouts_for_the_worktrees_under_watch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("active", "unrelated"):
                rollout = root / f"rollout-{name}.jsonl"
                rollout.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": row(name)["path"]}}) + "\n")
                with rollout.open("ab") as handle:
                    if name == "active":
                        message = {"type": "message", "role": "assistant", "content": [{"text": "Done."}]}
                        handle.write((json.dumps({"payload": message}) + "\n").encode())
                    else:
                        handle.write(b" " * 16384 + b"\xff\n")
                os.utime(rollout, (NOW.timestamp(), NOW.timestamp()))

            with patch.object(stall, "HOME", root), patch.multiple(
                stall.scan, running_claude_transcripts=lambda *args, **options: {}, claude_session_dirs=lambda: [],
                process_table=lambda: {}, expand_roots=lambda roots: [str(root)], worktree_processes=lambda *args: {},
            ):
                [fresh] = stall.refreshed([row("active")], NOW)

        self.assertEqual([session["last_assistant"] for session in fresh["codex"]], ["Done."])

    def test_a_later_run_reads_only_the_transcripts_that_changed_even_after_a_killed_one(self) -> None:
        def said(text: str) -> str:
            return json.dumps({"type": "assistant", "timestamp": NOW.isoformat(),
                               "message": {"content": [{"type": "text", "text": text}]}}) + "\n"

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transcripts = {}
            for name in ("quiet", "talking"):
                folder = stall.scan.claude_project_dir(root / ".claude/projects", row(name)["path"])
                folder.mkdir(parents=True)
                transcripts[name] = folder / "session.jsonl"
                transcripts[name].write_text(said("first"))
            rollout = root / "rollout-quiet.jsonl"
            rollout.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": row("quiet")["path"]}}) + "\n")
            os.utime(rollout, (NOW.timestamp(), NOW.timestamp()))
            parsed: list[str] = []
            parse_lines = stall.scan.iter_jsonl

            def counted(path: str | Path) -> Iterator[dict]:
                parsed.append(str(path))
                return parse_lines(path)

            def run() -> list[str]:
                parsed.clear()
                killed_before_close = SummaryCache(root / "summaries.sqlite3")
                self.addCleanup(killed_before_close.close)
                fresh = stall.refreshed([row("quiet"), row("talking")], NOW, killed_before_close)
                return [lane["claude"]["final_text"] for lane in fresh]

            with patch.object(stall, "HOME", root), patch.multiple(
                stall.scan, running_claude_transcripts=lambda *args, **options: {}, claude_session_dirs=lambda: [],
                claude_project_roots=lambda: [], process_table=lambda: {}, expand_roots=lambda roots: [str(root)],
                worktree_processes=lambda *args: {}, iter_jsonl=counted,
            ):
                self.assertEqual(run(), ["first", "first"])
                self.assertEqual(len(parsed), 3)
                with transcripts["talking"].open("a") as handle:
                    handle.write(said("second"))
                self.assertEqual(run(), ["first", "second"])
                self.assertEqual(parsed, [str(transcripts["talking"])])

    def test_a_refresh_finds_claude_by_its_tab(self) -> None:
        found = Mock(return_value={})
        lane = row("lane", terminals=[{"handle": "term"}])
        with patch.multiple(
            stall.scan, running_claude_transcripts=found, claude_session_dirs=lambda: [], read_claude=lambda *args: None,
            process_table=lambda: {}, expand_roots=lambda roots: [], worktree_processes=lambda *args: {},
        ):
            stall.refreshed([lane], NOW)
        self.assertEqual(found.call_args.kwargs["tabs"], {"term": lane["path"]})

    def test_antigravity_limit_is_cleared_if_work_resumes_before_notification(self) -> None:
        lane = row("agy", environment="remote", stop={"kind": "usage_limit", "agent": "antigravity", "tab": "term_a"},
                   pane_errors=[("Quota limit reached", "antigravity", "term_a", None)])
        screens = {("remote", "term_a"): {"source": "screen", "tail": [
            "Quota limit reached", "Thinking… (3s · esc to cancel)"]}}
        with patch.multiple(
            stall.scan, running_claude_transcripts=lambda *args, **options: {}, claude_session_dirs=lambda: [],
            process_table=lambda: {}, expand_roots=lambda roots: [],
            worktree_processes=lambda *args: {}, read_screens=lambda *args: screens,
        ):
            [fresh] = stall.refreshed([lane], NOW)
        self.assertIsNone(fresh["stop"])

    def test_antigravity_limit_survives_missing_screen_until_codex_takes_over(self) -> None:
        lane = row("agy", pane_errors=[("Quota limit reached", "antigravity", "term_a",
                                       "2026-11-16T10:00:00+09:00")])
        rollouts = {}
        with patch.multiple(
            stall.scan, running_claude_transcripts=lambda *args, **options: {}, claude_session_dirs=lambda: [],
            process_table=lambda: {}, expand_roots=lambda roots: [], read_codex=lambda *args, **kw: rollouts,
            worktree_processes=lambda *args: {}, read_screens=lambda *args: {},
        ):
            [fresh] = stall.refreshed([lane], NOW)
            self.assertEqual(fresh["stop"]["kind"], "usage_limit")
            rollouts[lane["path"]] = codex("2026-11-16T10:05:00+09:00")
            [resumed] = stall.refreshed([lane], NOW)
            self.assertIsNone(resumed["stop"])

    def test_refresh_checks_the_remote_screen_before_signaling_an_interruption(self) -> None:
        lane = row("cut", environment="remote", stop={"kind": "interrupted", "tab": "term_cut"})
        screens = {("remote", "term_cut"): {"source": "screen", "tail": [
            "■ Conversation interrupted", "› Continue work", "› ",
        ]}}
        with patch.multiple(
            stall.scan, running_claude_transcripts=lambda *args, **options: {}, claude_session_dirs=lambda: [],
            process_table=lambda: {}, expand_roots=lambda roots: [],
            worktree_processes=lambda *args: {}, read_screens=lambda *args: screens,
        ):
            [fresh] = stall.refreshed([lane], NOW)
        self.assertIsNone(fresh["stop"])

    def test_interrupted_codex_uses_screen_stop_time_and_ignores_a_later_turn(self) -> None:
        stopped_at = NOW - timedelta(minutes=20)
        lane = row("cut", codex=[], stop={"kind": "interrupted", "action": "wake", "agent": "codex",
                                         "error": "■ Conversation interrupted", "resets": None,
                                         "stopped_at": stopped_at.isoformat(), "tab": "term_cut", "stopped_by": "rollout",
                                         "rollout": "bound.jsonl"})
        signals = stall.judge(lane, None, stall.Records(), NOW, FakeProbe(), live=False)
        self.assertEqual([item.stopped_at for item in signals], [stopped_at.isoformat()])
        self.assertEqual(signals[0].stopped_by, "rollout")
        self.assertIn("中断。元の指示で再開してよいか確認", signals[0].reason)
        sent = stall.Records(sends_by_handle={"term_cut": (stopped_at + timedelta(minutes=1),)})
        self.assertEqual(stall.judge(lane, None, sent, NOW, FakeProbe(), live=False), [])
        lane["codex"] = [{"rollout": "another.jsonl", "last_user_at": NOW.isoformat()}]
        done = stall.Records(done_at_by_worktree={"cut": NOW})
        self.assertEqual(len(stall.judge(lane, None, done, NOW, FakeProbe(), live=False)), 1)
        lane["codex"] = [{"rollout": "bound.jsonl", "last_user_at": (stopped_at + timedelta(minutes=1)).isoformat()}]
        self.assertEqual(stall.judge(lane, None, stall.Records(), NOW, FakeProbe(), live=False), [])

    def test_send_to_one_interrupted_tab_leaves_the_other_tab_for_recovery(self) -> None:
        first_at, second_at = NOW - timedelta(minutes=40), NOW - timedelta(minutes=20)
        first = {"kind": "interrupted", "tab": "term_a", "stopped_at": first_at.isoformat(), "error": "interrupted"}
        second = {**first, "tab": "term_b", "stopped_at": second_at.isoformat()}
        lane = row("cut", codex=[], stop=second, codex_interruptions=[first, second])
        records = stall.Records(sends_by_handle={"term_b": (second_at + timedelta(minutes=1),)})
        signals = stall.judge(lane, None, records, NOW, FakeProbe(), live=False)
        self.assertEqual([item.stopped_at for item in signals], [first_at.isoformat()])

    def test_a_new_rollout_error_is_not_hidden_by_the_previous_approval_screen(self) -> None:
        earlier = NOW - timedelta(minutes=1)
        row = {"path": "/w/lane", "claude": None,
               "codex_approvals": [{"tab": "term_a"}], "approval_observed_at": earlier.isoformat(),
               "codex": [], "terminals": [{"handle": "term_a", "agent": "codex"}]}
        for at, stopped in ((earlier - timedelta(seconds=1), None), (NOW, "wake")):
            rollout = {"api_error": "stream disconnected before completion", "api_error_at": at.isoformat()}
            with self.subTest(at=at), patch.multiple(
                stall.scan, running_claude_transcripts=lambda *args, **options: {}, read_claude=lambda *args: None,
                claude_session_dirs=lambda: [], process_table=lambda: {}, expand_roots=lambda roots: [],
                read_codex=lambda *args, **kwargs: {"/w/lane": [rollout]}, worktree_processes=lambda *args: {},
            ):
                fresh, = stall.refreshed([row], NOW)
                self.assertEqual((fresh["stop"] or {}).get("action"), stopped)

    """A stopped lane is recovered by its cause, and a work recovered twice is replanned (pstack's orchestrate)."""

    def stopped(self, kind: str) -> dict:
        return row("cut", terminals=[{"handle": "term_cut"}], claude=claude("2026-11-16T09:00:00+09:00"),
                   stop={"kind": kind, "action": "wake", "agent": "claude", "error": "API Error: …", "resets": None})

    def reason(self, lane: dict, records: object = None) -> str:
        found = stall.judge(lane, None, records or stall.Records(), NOW, FakeProbe(), live=False)
        return next(item.reason for item in found if item.signal == "api_error_turn")

    def test_each_cause_names_its_own_recovery(self) -> None:
        self.assertIn("立て直し（1 回目）: 通信断。同じ続きを送る", self.reason(self.stopped("connection")))
        self.assertIn("立て直し（1 回目）: 文脈の上限。範囲を小さくして新しい担当に渡す",
                      self.reason(self.stopped("context_limit")))

    def test_a_work_recovered_twice_is_replanned_instead_of_recovered_a_third_time(self) -> None:
        stops = tuple(stall.EarlierStop(at(when), ask) for when, ask in (
            ("2026-11-15T10:00:00+09:00", "ask-1"), ("2026-11-15T15:00:00+09:00", "ask-2"),
            ("2026-11-16T08:00:00+09:00", "ask-3")))
        sends = {"term_cut": tuple(at(f"2026-11-{when}+09:00") for when in ("15T10:05:00", "15T15:40:00", "16T08:30:00"))}
        # The second ask's send woke another lane, and the third stop was closed as waiting: the sends this lane got
        # afterwards relayed answers.
        once = stall.Records(stops_by_work={"app/cut": stops}, sends_by_handle=sends, answers_by_ask={
            "ask-1": (stall.Answer(at("2026-11-15T10:05:00+09:00"), "send"),),
            "ask-2": (stall.Answer(at("2026-11-15T15:05:00+09:00"), "send"),),
            "ask-3": (stall.Answer(at("2026-11-16T08:10:00+09:00"), "inbox_read.py answered"),)})
        twice = replace(once, answers_by_ask={**once.answers_by_ask,
                                              "ask-2": (stall.Answer(at("2026-11-15T15:40:00+09:00"), "send"),)})

        self.assertIn("立て直し（2 回目）: 通信断。同じ続きを送る", self.reason(self.stopped("connection"), once))
        replanned = self.reason(self.stopped("connection"), twice)
        self.assertIn("11/15 10:05・11/15 15:40 に立て直した。3 回目はせず、この作業を外して計画を立て直す", replanned)
        self.assertNotIn("同じ続きを送る", replanned)

    def test_a_work_handed_to_a_new_lane_keeps_its_recoveries_there(self) -> None:
        # One ask named two lanes, and only cut was handed to a new lane; the lead recorded it twice.
        handed = stall.Answer(at("2026-11-15T10:20:00+09:00"), "inbox_read.py answered",
                              "立て直し: cut → cut-2。other は待つ")
        again = replace(handed, at=at("2026-11-15T10:25:00+09:00"))
        records = stall.Records(
            stops_by_work={"app/cut": (stall.EarlierStop(at("2026-11-15T10:00:00+09:00"), "ask-1"),),
                           "app/other": (stall.EarlierStop(at("2026-11-15T10:00:00+09:00"), "ask-1"),),
                           "app/cut-2": (stall.EarlierStop(at("2026-11-15T20:00:00+09:00"), "ask-2"),)},
            answers_by_ask={"ask-1": (handed, again), "ask-2": (stall.Answer(at("2026-11-15T20:05:00+09:00"), "send"),)},
            sends_by_handle={"term_cut2": (at("2026-11-15T20:05:00+09:00"),)})
        lane = {**self.stopped("context_limit"), "path": "/w/app/cut-2", "terminals": [{"handle": "term_cut2"}]}

        self.assertIn("11/15 10:20・11/15 20:05 に立て直した。3 回目はせず", self.reason(lane, records))
        self.assertIn("立て直し（1 回目）", self.reason({**self.stopped("connection"), "path": "/w/app/other"}, records))
        # The old lane never reported, so only its signal remembers the tab its earlier wake reached.
        woken_first = replace(records, stops_by_work={**records.stops_by_work, "app/cut": (
            stall.EarlierStop(at("2026-11-15T08:00:00+09:00"), "ask-0", ("term_cut",)),
            *records.stops_by_work["app/cut"])}, answers_by_ask={
            **records.answers_by_ask, "ask-0": (stall.Answer(at("2026-11-15T08:05:00+09:00"), "send"),)},
            sends_by_handle={**records.sends_by_handle, "term_cut": (at("2026-11-15T08:05:00+09:00"),)})
        self.assertIn("11/15 08:05・11/15 10:20・11/15 20:05 に立て直した", self.reason(lane, woken_first))
        # A lane of the same name in another repository is another work.
        self.assertIn("立て直し（1 回目）", self.reason({**lane, "path": "/w/lib/cut-2", "repo": "lib"}, records))


class LiveProbeTests(unittest.TestCase):
    def test_a_forge_that_does_not_answer_is_asked_once_per_run(self) -> None:
        probe = stall.LiveProbe({})
        calls: list[list[str]] = []

        def git(args: list[str], **_: object) -> object:
            calls.append(args)
            if "get-url" in args:
                return subprocess.CompletedProcess(args, 0, "https://git.example.org/me/app.git\n", "")
            raise subprocess.TimeoutExpired(args, stall.PROBE_TIMEOUT)

        with patch.object(stall.subprocess, "run", side_effect=git):
            self.assertEqual([probe.forge_reachable(path) for path in ("/w/app/one", "/w/app/two")], [False, False])
        self.assertEqual(sum("ls-remote" in args for args in calls), 1)


class RunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.inbox = self.dir / "triage-inbox.jsonl"
        self.inbox.write_text(json.dumps({"id": "ask-left-0001", "ts": "2026-11-15T19:22:08+09:00",
                                          "worktree": "answer-left", "kind": "ask",
                                          "text": "明朝の確かめの前に、台帳に記録してください。",
                                          "handle": "term_left"}) + "\n")
        (self.dir / "answers.jsonl").write_text(json.dumps({"id": "ask-left-0001", "ts": "2026-11-15T19:22:52+09:00",
                                                            "how": "inbox_read.py answered"}) + "\n")
        self.scan = self.dir / "scan.json"
        self.scan.write_text(json.dumps([row("answer-left", claude=claude("2026-11-15T19:22:23+09:00"))]))
        notify = self.dir / "triage-notify"
        notify.write_text("#!/usr/bin/env python3\nimport json, os, sys, uuid\n"
                          "if '明朝' in sys.argv[-1] and '--no-follow-up' not in sys.argv:\n"
                          "    sys.exit('triage-notify: 本文に時刻の約束「明朝」があります（送っていません）')\n"
                          "line = {'id': str(uuid.uuid4()), 'ts': '2026-11-16T10:45:00+09:00', 'kind': 'ask',\n"
                          "        'worktree': os.path.basename(os.getcwd()), 'text': sys.argv[-1],\n"
                          "        'env': os.environ.get('ORCA_WORKTREE_ID', '')}\n"
                          f"open({str(self.inbox)!r}, 'a').write(json.dumps(line, ensure_ascii=False) + '\\n')\n")
        notify.chmod(0o755)
        self.patches = [patch.object(stall, name, value) for name, value in (
            ("INBOX", self.inbox), ("ANSWERS", self.dir / "answers.jsonl"), ("HOLDS", self.dir / "none.sqlite"),
            ("BOARD", self.dir / "none.sqlite3"), ("HOURLY_STATE", self.dir / "none.json"),
            ("REMOTES", self.dir / "none.json"), ("VERDICTS", self.dir / "verdicts.json"),
            ("HOOK_FAILURES", self.dir / "hook-failures.json"),
            ("CHECKS", self.dir / "work-checks.json"), ("NOTIFY", notify), ("SENDER", self.dir / "stall-watch"),
            ("BIN", self.dir),
            ("BOARD_CHECK", self.dir / "missing"), ("refreshed", lambda rows, now, summaries: rows),
            ("SUMMARIES", self.dir / "summaries.sqlite3"))]
        for item in self.patches:
            item.start()

    def tearDown(self) -> None:
        for item in self.patches:
            item.stop()
        self.tmp.cleanup()

    def run_watch(self, now: datetime) -> int:
        with patch.dict(os.environ, {"ORCA_WORKTREE_ID": "repo::/w/orca/triage-lead"}), \
                patch.object(stall, "datetime", wraps=datetime) as clock, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            clock.now.return_value = now
            return stall.main(["run", "--scan", str(self.scan)])

    def test_idle_report_checks_both_linked_and_mentioned_issues_before_suggesting_closure(self) -> None:
        topic = self.dir / "topic"
        topic.write_text("#!/bin/sh\ncase \"$2\" in */offline) exit 1 ;; esac\necho '  TEST-2（backlog-post）'\n")
        topic.chmod(0o755)
        bee = self.dir / "bee"
        bee.write_text("""#!/bin/sh
case "$3" in
  TEST-1|TEST-2) echo '{"status":{"id":4,"name":"完了"},"updated":"2026-11-16T01:00:00Z"}' ;;
  TEST-4) echo '{"status":{"id":2,"name":"処理中"},"updated":"2026-11-16T01:00:00Z"}' ;;
  *) exit 1 ;;
esac
""")
        bee.chmod(0o755)
        reports = {"finished": "TEST-1 を UTF-8 で保存。ADR-12 GPT-5 指摘 M-2", "unknown": "TEST-3",
                   "offline": "TEST-1", "partial": "TEST-1・4", "range": "TEST-2〜5",
                   "summary": "TEST-1・4 完了", "branch": "fix/TEST-4-login を更新。TEST-1 完了",
                   "slash": "TEST-1/4 を修正", "pair": "TEST-1と4を修正", "large": "TEST-1〜999 完了"}
        self.inbox.write_text("".join(json.dumps({"id": name, "worktree": name, "kind": "info",
                              "ts": "2026-11-15T19:22:08+09:00", "text": "作業 " + key}) + "\n"
                              for name, key in reports.items()))
        self.scan.write_text(json.dumps([row(name) for name in reports]))
        with patch.dict(os.environ, {"PATH": f"{self.dir}:{os.environ['PATH']}"}):
            self.assertEqual(self.run_watch(NOW), 0)
        reasons = {r["work"]: r["reason"] for r in json.loads(stall.CHECKS.read_text())
                   if r["signal"] == "idle_after_report"}
        self.assertIn("TEST-1 完了", reasons["app/finished"])
        self.assertIn("TEST-2 完了", reasons["app/finished"])
        self.assertIn("11/16 10:00", reasons["app/finished"])
        self.assertIn("閉じる候補", reasons["app/finished"])
        for name in ("unknown", "offline", "large"):
            self.assertIn("状態は未確認", reasons[f"app/{name}"])
        for name in ("partial", "range", "summary", "branch", "slash", "pair"):
            self.assertIn("TEST-4 処理中", reasons[f"app/{name}"])
        self.assertEqual([key for key, reason in reasons.items() if "閉じる候補" in reason], ["app/finished"])

    def test_open_ask_choices_are_not_promises_but_the_same_text_in_another_lane_is(self) -> None:
        said = "2026-11-15T19:22:08+09:00"
        option = "明日の朝に確認します。"
        legacy = "どちらで進めますか？\n- 選択肢: " + option
        structured = {"options": [{"label": "確認する", "description": option}]}
        self.inbox.write_text("".join(json.dumps(item) + "\n" for item in (
            {"id": "plain-ask", "ts": said, "worktree": "plain", "kind": "ask", "text": legacy},
            {"id": "structured-ask", "ts": said, "worktree": "structured", "kind": "ask",
             "text": "どちらで進めますか？", "questions": [structured]},
        )))
        self.scan.write_text(json.dumps([
            row("plain", claude=claude(said, option)),
            row("structured", codex=codex(said, option)),
            row("promised", claude=claude(said, option)),
        ]))

        with redirect_stdout(io.StringIO()) as out:
            code = stall.main(["replay", "--scan", str(self.scan), "--now", NOW.isoformat()])
        self.assertEqual(code, 0)
        promises = [line for line in out.getvalue().splitlines() if "promise_unscheduled" in line]
        self.assertEqual(len(promises), 1, out.getvalue())
        self.assertIn("promised", promises[0])

    def test_new_signals_go_out_as_one_ask_from_stall_watch_and_are_not_sent_again(self) -> None:
        board, taken = self.dir / "board-check", self.dir / "board-records.jsonl"
        board.write_text("#!/usr/bin/env python3\nimport json, sys\nrecord = json.load(sys.stdin)\n"
                         "'tabs' in record and sys.exit('知らない列: tabs')\n"
                         f"open({str(taken)!r}, 'a').write(json.dumps(record) + '\\n')\n")
        board.chmod(0o755)
        with patch.object(stall, "BOARD_CHECK", board):
            self.assertEqual(self.run_watch(NOW), 0)
        self.assertEqual(len(taken.read_text().splitlines()), 2)
        self.assertEqual(self.run_watch(NOW + timedelta(minutes=15)), 0)

        asks = [json.loads(line) for line in self.inbox.read_text().splitlines()][1:]
        self.assertEqual([(item["worktree"], item["env"]) for item in asks], [("stall-watch", "")])
        self.assertIn("answer-left", asks[0]["text"])
        checks = json.loads((self.dir / "work-checks.json").read_text())
        self.assertEqual({(item["signal"], item["status"], item["inbox_id"], tuple(item["tabs"])) for item in checks},
                         {("answer_undelivered", "open", asks[0]["id"], ("term_left",)),
                          ("idle_after_report", "open", asks[0]["id"], ("term_left",))})

    def test_a_hook_that_keeps_failing_to_start_goes_out_once_for_all_its_workspaces_until_it_recovers(self) -> None:
        def attachment(kind: str, at: datetime, command: str, stderr: str) -> str:
            return json.dumps({"type": "attachment", "timestamp": at.isoformat(), "attachment": {
                "type": kind, "hookEvent": "PreToolUse", "exitCode": 1, "command": command, "stderr": stderr}}) + "\n"

        def failing(at: datetime, times: int) -> str:
            return attachment("hook_non_blocking_error", at, "check-post", "Traceback\nTypeError: unsupported") * times

        first, second = self.dir / "first.jsonl", self.dir / "second.jsonl"
        first.write_text(failing(NOW - timedelta(minutes=10), 2))
        second.write_text(failing(NOW - timedelta(minutes=5), 1)
                          + attachment("hook_blocking_error", NOW, "refuse-post", "投稿を拒否しました") * 5
                          + attachment("hook_non_blocking_error", NOW, "slow", "timeout") * 2)
        self.inbox.write_text("")
        self.scan.write_text(json.dumps([
            row(name, claude={**claude(NOW.isoformat()), "transcript": str(path)})
            for name, path in (("first", first), ("second", second))]))

        def hook_asks() -> list[str]:
            return [json.loads(line)["text"] for line in self.inbox.read_text().splitlines() if "check-post" in line]

        self.assertEqual(self.run_watch(NOW), 0)
        self.assertEqual(len(hook_asks()), 1)
        for expected in ("first", "second", "TypeError: unsupported", "3 回"):
            self.assertIn(expected, hook_asks()[0])
        self.assertNotIn("refuse-post", self.inbox.read_text())
        self.assertNotIn("slow", self.inbox.read_text())

        first.write_text(failing(NOW + timedelta(hours=2), 4))
        self.assertEqual(self.run_watch(NOW + timedelta(hours=2)), 0)
        self.assertEqual(len(hook_asks()), 1)
        recovered = NOW + timedelta(hours=26, minutes=30)
        self.assertEqual(self.run_watch(NOW + timedelta(hours=2, minutes=45)), 0)
        first.write_text(failing(recovered, 4))
        self.assertEqual(self.run_watch(recovered), 0)
        self.assertEqual(len(hook_asks()), 2)

    def test_hook_failures_count_every_live_session_of_a_workspace_once(self) -> None:
        failure = json.dumps({"type": "attachment", "timestamp": NOW.isoformat(), "attachment": {
            "type": "hook_non_blocking_error", "hookEvent": "PreToolUse", "command": "check-post", "stderr": "TypeError"}})
        older, newest, copy = self.dir / "older.jsonl", self.dir / "newest.jsonl", self.dir / "profile/older.jsonl"
        copy.parent.mkdir()
        for transcript in (older, copy):
            transcript.write_text(f"{failure}\n" * 3)
        newest.write_text("")
        lane = row("lane", claude={**claude(NOW.isoformat()), "transcript": str(newest)},
                   live_transcripts=[str(older), str(copy), str(newest)])
        found = stall.hook_failures([lane, {**lane, "path": "/w/app/same"}], NOW)
        self.assertEqual([failed.lanes.total() for failed in found.values()], [3])

    def run_with_board(self, now: datetime, fails: Mapping[str, str]) -> list[str]:
        """Run once against a board that fails for some signals; the signals the board was asked to take."""
        board, run_command, asked = self.dir / "board-check", Mock(wraps=subprocess.run), []
        board.touch()

        def run_board(command: list[str], *, timeout: float, input: str = "",
                      **kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[0] != str(board):
                return run_command(command, timeout=timeout, **kwargs)
            record = json.loads(input)
            asked.append(record["signal"])
            failure = fails.get(record["signal"])
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, timeout)
            unknown = {"tabs", "board_pending"} & record.keys()
            return subprocess.CompletedProcess(command, int(bool(failure or unknown)), "", f"{failure} {unknown}")

        with patch.object(stall, "BOARD_CHECK", board), patch.object(stall.subprocess, "run", run_board):
            self.assertEqual(self.run_watch(now), 0)
        return asked

    def test_a_signal_the_board_did_not_take_is_sent_to_it_again_without_another_ask(self) -> None:
        asked = [self.run_with_board(NOW, {"answer_undelivered": "timeout"})]
        with (self.dir / "answers.jsonl").open("a") as answers:
            answers.write(json.dumps({"id": json.loads(self.inbox.read_text().splitlines()[-1])["id"],
                                      "ts": "2026-11-16T10:50:00+09:00", "how": "send"}) + "\n")
        asked += [self.run_with_board(NOW + timedelta(minutes=15 * number), fails) for number, fails in enumerate((
            {"answer_undelivered": "refused"}, {}, {}), 1)]

        self.assertEqual(asked, [["answer_undelivered", "idle_after_report"], ["answer_undelivered"],
                                 ["answer_undelivered"], []])
        self.assertEqual(len(self.inbox.read_text().splitlines()), 2)

    def test_a_settled_signal_and_one_saved_before_retries_are_not_sent_to_the_board_again(self) -> None:
        refused = {"answer_undelivered": "refused", "idle_after_report": "refused"}
        self.assertEqual(len(self.run_with_board(NOW, refused)), 2)
        stopped = self.scan.read_text()

        self.scan.write_text("[]")
        self.assertEqual(self.run_with_board(NOW + timedelta(minutes=15), {}), [])

        self.scan.write_text(stopped)
        checks, answers = self.dir / "work-checks.json", self.dir / "answers.jsonl"
        saved, unanswered = json.loads(checks.read_text()), answers.read_text()
        answers.write_text(unanswered + json.dumps({"id": saved[0]["inbox_id"], "ts": "2026-11-16T11:05:00+09:00",
                                                    "how": "inbox_read.py answered", "note": "待つ"}) + "\n")
        self.assertEqual(self.run_with_board(NOW + timedelta(minutes=30), {}), [])

        answers.write_text(unanswered)
        checks.write_text(json.dumps([{key: value for key, value in item.items() if key != "board_pending"}
                                      for item in saved]))
        self.assertEqual(self.run_with_board(NOW + timedelta(minutes=45), {}), [])

    def test_external_reply_to_a_topic_worktree_signals_once_while_the_agent_is_stopped(self) -> None:
        before, comment_at, after = ("2026-11-16T07:39:00+09:00", "2026-11-16T09:14:00+09:00",
                                     "2026-11-16T09:20:00+09:00")
        rows = [row("waiting", claude=claude(before)), row("worked-again", claude=claude(after)),
                row("working", claude=claude(before)), row("unlinked", claude=claude(before))]
        self.scan.write_text(json.dumps(rows))
        (self.dir / "verdicts.json").write_text(json.dumps({
            stall.scan.row_identity(item): {"class": "in_progress" if item["path"].endswith("/working") else "blocked",
                                           "read": stall.scan.read_key(item)} for item in rows}))
        topic = self.dir / "topic"
        topic.write_text('#!/bin/sh\ncase "$2" in */unlinked) exit 0 ;; esac\n'
                         "printf '%s\\n' '  TEST-1080（backlog-post、2026-11-16T07:00:00+09:00）'\n")
        topic.chmod(0o755)
        watch = self.dir / "backlog-watch"
        url = "https://spindd.backlog.com/view/TEST-1080#comment-81"
        payload = json.dumps({"TEST-1080": {"at": comment_at, "url": url}})
        watch.write_text("#!/bin/sh\nprintf '%s\\n' '" + payload + "'\n")
        watch.chmod(0o755)
        self.inbox.write_text("")
        with patch.object(stall, "BIN", self.dir):
            self.assertEqual(self.run_watch(NOW), 0)
            self.assertEqual(self.run_watch(NOW + timedelta(minutes=15)), 0)
        ask, = [json.loads(line) for line in self.inbox.read_text().splitlines()]
        self.assertIn(comment_at, ask["text"])
        self.assertIn(url, ask["text"])
        self.assertIn("send ", ask["text"])
        signal, = json.loads((self.dir / "work-checks.json").read_text())
        self.assertEqual(signal["work"], stall.work_name(rows[0]))
        self.assertEqual(signal["signal"], "wait_resolved")

    def backlog_candidate(self) -> None:
        waiting = row("waiting", claude=claude("2026-11-16T07:39:00+09:00"))
        self.scan.write_text(json.dumps([*json.loads(self.scan.read_text()), waiting]))
        (self.dir / "verdicts.json").write_text(json.dumps({
            stall.scan.row_identity(waiting): {"class": "blocked", "read": stall.scan.read_key(waiting)},
        }))
        topic = self.dir / "topic"
        topic.write_text("#!/bin/sh\nprintf '%s\\n' '  TEST-1080（backlog-post）'\n")
        topic.chmod(0o755)
        (self.dir / "backlog-watch").touch()

    def test_backlog_timeout_preserves_core_signals(self) -> None:
        self.backlog_candidate()
        run_command = Mock(wraps=subprocess.run)
        judged = []
        timeouts = []

        def run_with_backlog_timeout(command: list[str], *, timeout: float,
                                     **kwargs: object) -> subprocess.CompletedProcess[str]:
            tool = Path(command[0]).name
            if tool in ("topic", "backlog-watch"):
                timeouts.append(timeout)
            if tool == "backlog-watch":
                judged.append(judge.call_count)
                raise subprocess.TimeoutExpired(command, timeout)
            return run_command(command, timeout=timeout, **kwargs)

        with patch.object(stall, "judge", wraps=stall.judge) as judge, \
                patch.object(stall, "monotonic", side_effect=[0, 80, 80, 80, 85, 90]), \
                patch.object(stall.subprocess, "run", side_effect=run_with_backlog_timeout):
            self.assertEqual(self.run_watch(NOW), 0)

        self.assertEqual(judged, [2])
        self.assertEqual(timeouts, [10, 5])
        checks = json.loads((self.dir / "work-checks.json").read_text())
        self.assertIn("answer_undelivered", {item["signal"] for item in checks})
        self.assertNotIn("wait_resolved", {item["signal"] for item in checks})

    def test_backlog_is_skipped_when_core_checks_used_its_budget(self) -> None:
        self.backlog_candidate()
        with patch.object(stall, "monotonic", side_effect=[0, 91, 91, 91]), \
                patch.object(stall.subprocess, "run", wraps=subprocess.run) as run_command:
            self.assertEqual(self.run_watch(NOW), 0)

        self.assertEqual([Path(call.args[0][0]).name for call in run_command.call_args_list], ["triage-notify"])
        checks = json.loads((self.dir / "work-checks.json").read_text())
        self.assertIn("answer_undelivered", {item["signal"] for item in checks})

    def test_tool_notifications_do_not_count_as_lane_reports(self) -> None:
        briefs = self.dir / ".cache" / "orca-briefs"
        reported_at = (NOW - timedelta(hours=3)).isoformat()
        self.scan.write_text(json.dumps([
            row("orca-briefs", path=str(briefs), repo="orca-briefs"),
            row("worker"),
        ]))
        self.inbox.write_text("".join(json.dumps(item) + "\n" for item in (
            {"id": "tool-info", "kind": "info", "ts": reported_at, "repo": ".cache",
             "worktree": "orca-briefs", "handle": "", "text": "指示書の受理は未確認"},
            {"id": "queue-info", "kind": "info", "ts": reported_at, "repo": ".cache",
             "worktree": "orca-briefs", "handle": "term_launcher", "text": "【順番待ちの起動結果】"},
            {"id": "tool-ask", "kind": "ask", "ts": reported_at, "repo": ".cache",
             "worktree": "orca-briefs", "handle": "", "text": "【指示書・選択が必要】"},
            {"id": "worker-info", "kind": "info", "ts": reported_at, "repo": "app",
             "worktree": "worker", "handle": "", "text": "確認中です。"},
        )))
        (self.dir / "answers.jsonl").write_text(json.dumps({
            "id": "tool-ask", "ts": (NOW - timedelta(hours=2)).isoformat(), "how": "inbox_read.py answered",
        }) + "\n")

        with patch.object(stall, "BRIEFS", briefs):
            self.assertEqual(self.run_watch(NOW), 0)

        checks = json.loads((self.dir / "work-checks.json").read_text())
        self.assertEqual([(item["work"], item["signal"]) for item in checks],
                         [("app/worker", "idle_after_report")])

    def test_a_lane_woken_after_two_earlier_signals_is_replanned_on_the_third(self) -> None:
        (self.dir / "work-checks.json").write_text(json.dumps([
            {"work": "app/answer-left", "signal": "idle_after_report", "fingerprint": f"earlier-{number}",
             "checked_at": checked_at, "status": "open", "inbox_id": f"stall-{number}"}
            for number, checked_at in enumerate(("2026-11-15T22:00:00+09:00", "2026-11-16T08:00:00+09:00"))]))
        with (self.dir / "answers.jsonl").open("a") as answers:
            answers.writelines(json.dumps({"id": f"stall-{number}", "ts": ts, "how": "send"}) + "\n"
                               for number, ts in enumerate(("2026-11-15T22:05:00+09:00", "2026-11-16T08:05:00+09:00")))
        with sqlite3.connect(self.dir / "board.sqlite3") as db:
            db.executescript("create table events(type, to_actor, ts); create table work_due(node_key);"
                             "create table agents(worktree, state, state_started_at);")
            db.executemany("insert into events values ('send', 'term_left', ?)",
                           [("2026-11-15T22:05:00+09:00",), ("2026-11-16T08:05:00+09:00",)])

        with patch.object(stall, "BOARD", self.dir / "board.sqlite3"):
            self.assertEqual(self.run_watch(NOW), 0)

        ask = json.loads(self.inbox.read_text().splitlines()[-1])
        self.assertIn("11/15 22:05・11/16 08:05 に立て直した。3 回目はせず、この作業を外して計画を立て直す", ask["text"])

    def test_a_verdict_read_before_the_lane_spoke_again_does_not_explain_its_quiet(self) -> None:
        saved = json.loads(self.scan.read_text())[0]
        (self.dir / "verdicts.json").write_text(json.dumps(
            {saved["path"]: {"class": "waiting", "read": stall.scan.read_key(saved)}}))
        spoke_again = [{**saved, "claude": claude("2026-11-15T20:10:00+09:00")}]

        with patch.object(stall, "refreshed", lambda rows, now, summaries: spoke_again):
            self.assertEqual(self.run_watch(NOW), 0)

        checks = json.loads((self.dir / "work-checks.json").read_text())
        self.assertIn("idle_after_report", {item["signal"] for item in checks})


if __name__ == "__main__":
    unittest.main()
